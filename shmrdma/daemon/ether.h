/* SPDX-License-Identifier: GPL-2.0 */
/* What the two switches, shmnet.c and forknet.c, read of a frame. */
#ifndef SHMRDMA_ETHER_H
#define SHMRDMA_ETHER_H

#include <stdint.h>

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

#endif /* SHMRDMA_ETHER_H */
