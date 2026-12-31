/* SPDX-License-Identifier: GPL-2.0 */
/*
 * What the two switches, shmnet.c and forknet.c, share: what they read
 * of a frame, and which port of a segment has an address.  How a frame
 * gets to a port is each one's own.
 */
#ifndef SHMRDMA_ETHER_H
#define SHMRDMA_ETHER_H

#include <stdbool.h>
#include <stdint.h>

#include "plat.h"

/* struct virtio_net_hdr_v1, ahead of the Ethernet header */
struct vnet_hdr {
	uint8_t flags;
	uint8_t gso_type;
	uint16_t hdr_len;
	uint16_t gso_size;
	uint16_t csum_start;
	uint16_t csum_offset;
	uint16_t num_buffers;
} __attribute__((packed));

/* a MAC as one word, never 0 */
#define MAC_KNOWN	(1ull << 48)

static inline uint64_t mac_key(const uint8_t *m)
{
	uint64_t k = MAC_KNOWN;

	for (int i = 0; i < 6; i++)
		k |= (uint64_t)m[i] << (8 * i);
	return k;
}

static inline uint32_t get_be32(const uint8_t *p)
{
	return (uint32_t)p[0] << 24 | p[1] << 16 | p[2] << 8 | p[3];
}

/* what every port of a switch has */
struct ethport {
	/* mac_key() of the address it sends from, 0 until it sends; one
	 * word, read without mac_lock; and when it last sent from it */
	uint64_t mac;
	uint64_t mac_ns;
	bool attached;		/* on the switch */
	struct ethport *next;
};

struct segment {
	struct ethport *ports;
	plat_spinlock_t mac_lock;	/* claiming a source MAC */
	/* a port that has not sent from its MAC for this long may lose
	 * it; with 0, the last to send from it has it */
	int64_t mac_hold_ns;
};

static inline struct ethport *port_by_mac(const struct segment *s,
					  const uint8_t *mac)
{
	uint64_t k = mac_key(mac);

	for (struct ethport *p = s->ports; p; p = p->next)
		if (RLX(&p->mac) == k)
			return p;
	return NULL;
}

/*
 * p sends from mac: learn it, unless another port on the switch holds
 * it and has sent from it lately.  A port that went quiet loses it, as
 * a virtual MAC moves on failover.
 */
static inline bool port_claim_mac(struct segment *s, struct ethport *p,
				  const uint8_t *mac)
{
	uint64_t k = mac_key(mac), t = s->mac_hold_ns ? now_ns() : 0;
	bool ok = true;

	if (RLX(&p->mac) == k) {
		if ((int64_t)(t - RLX(&p->mac_ns)) > s->mac_hold_ns / 4)
			REL(&p->mac_ns, t);
		return true;
	}
	plat_spin_lock(&s->mac_lock);
	for (struct ethport *o = s->ports; o; o = o->next) {
		if (o == p || RLX(&o->mac) != k)
			continue;
		if (o->attached &&
		    (int64_t)(t - RLX(&o->mac_ns)) < s->mac_hold_ns)
			ok = false;
		else
			REL(&o->mac, 0);
	}
	if (ok) {
		REL(&p->mac_ns, t);
		REL(&p->mac, k);
	}
	plat_spin_unlock(&s->mac_lock);
	return ok;
}

#endif /* SHMRDMA_ETHER_H */
