// SPDX-License-Identifier: GPL-2.0
/*
 * forknet: the Ethernet segment between the nodes of one forked cluster.
 *
 *	forknet SOCKET LEASE_FD ETH_OFFSET CLEANUP...
 *
 * Each node's QEMU connects to SOCKET (-netdev stream) and is a port of
 * a learning switch, as a virtio-net NIC is one of shmnet.c's.  Both
 * ways a frame is its length, 4 bytes big-endian, and that many bytes,
 * the Ethernet header ETH_OFFSET bytes in: 0, or 12 behind a struct
 * vnet_hdr.
 *
 * A port that does not keep up loses frames, always whole ones, and
 * holds up nobody.
 *
 * The other half of its life is in ltvm_pkg/fork_net.py.  LEASE_FD is a
 * pipe whose write end the launcher holds.  The segment ends once that
 * is closed and there has been no port for LINGER_NS.  One process
 * switches; the other only waits for it, however it ends, then removes
 * the socket and its directory, or execs CLEANUP when the directory
 * holds more than the socket.
 */
#define _GNU_SOURCE
#include <errno.h>
#include <fcntl.h>
#include <signal.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>
#include <sys/file.h>
#include <sys/socket.h>
#include <sys/uio.h>
#include <sys/un.h>
#include <sys/wait.h>
#include <unistd.h>

#include "ether.h"
#include "plat.h"

#define LEN_SIZE	4	/* the length ahead of each frame */
#define ETH_HLEN	14
/* QEMU's NET_BUFSIZE: it closes its socket on a longer frame, so one sent
 * on would cut the receiver off, not the sender */
#define MAX_FRAME	(4096 + 65536)
/* read from a port at a time: about what its socket can hold */
#define READ_SIZE	(256 << 10)
/* What may wait for a port: what one TCP connection may have on its way.
 * With 1 MB, 4% of the frames of 8 connections were lost. */
#define BACKLOG		(4 << 20)
#define LINGER_NS	500000000ull

struct netport {
	int fd;
	bool closed;		/* freed once the events at hand are done */
	bool blocked;		/* its socket is full */
	/* mac_key() of the address it last sent from, or 0 */
	uint64_t mac;
	struct netport *next;
	uint32_t in_len;
	/* the frames that wait for it: a ring in out[] */
	uint32_t out_head, out_len;
	uint8_t in[READ_SIZE];
	uint8_t out[BACKLOG];
};

static struct netport *g_ports;
static int g_poller;
static uint32_t g_eth_offset;

static struct netport *port_by_mac(const uint8_t *mac)
{
	uint64_t k = mac_key(mac);

	for (struct netport *p = g_ports; p; p = p->next)
		if (p->mac == k)
			return p;
	return NULL;
}

/*
 * p sends from mac: it is there now, wherever it was.  Unlike shmnet's,
 * a port cannot keep a MAC from another: these are all nodes of one
 * cluster, and a test may move an address between two that run.
 */
static void net_claim_mac(struct netport *p, const uint8_t *mac)
{
	uint64_t k = mac_key(mac);

	if (p->mac == k || mac[0] & 1)
		return;
	for (struct netport *o = g_ports; o; o = o->next)
		if (o->mac == k)
			o->mac = 0;
	p->mac = k;
}

static void port_close(struct netport *p)
{
	p->closed = true;
	p->mac = 0;
}

/* a frame, its length included, for p; dropped when p has no room */
static void port_queue(struct netport *p, const uint8_t *data, uint32_t len)
{
	uint32_t tail = (p->out_head + p->out_len) % BACKLOG;
	uint32_t n = BACKLOG - tail;

	if (len > BACKLOG - p->out_len)
		return;
	if (n > len)
		n = len;
	memcpy(p->out + tail, data, n);
	memcpy(p->out, data + n, len - n);
	p->out_len += len;
}

/* send p what its socket takes of what waits for it */
static void port_flush(struct netport *p)
{
	uint32_t n = BACKLOG - p->out_head;

	if (n > p->out_len)
		n = p->out_len;

	struct iovec iov[2] = {
		{ .iov_base = p->out + p->out_head, .iov_len = n },
		{ .iov_base = p->out, .iov_len = p->out_len - n },
	};
	struct msghdr mh = { .msg_iov = iov, .msg_iovlen = 2 };
	ssize_t sent = sendmsg(p->fd, &mh, PLAT_MSG_NOSIGNAL);

	if (sent < 0) {
		if (errno != EAGAIN && errno != ENOBUFS && errno != EINTR) {
			port_close(p);
			return;
		}
		sent = 0;
	}
	p->out_len -= sent;
	/* an empty ring starts over, in memory it has touched already */
	p->out_head = p->out_len ? (p->out_head + sent) % BACKLOG : 0;
	if (p->blocked != !!p->out_len) {
		p->blocked = !p->blocked;
		if (plat_poller_want_write(g_poller, p->fd, p, p->blocked))
			port_close(p);
	}
}

/* a frame p sent, its length included */
static void net_forward(struct netport *p, const uint8_t *data, uint32_t len)
{
	const uint8_t *eth = data + LEN_SIZE + g_eth_offset;
	struct netport *dp;

	if (len < LEN_SIZE + g_eth_offset + ETH_HLEN)
		return;
	net_claim_mac(p, eth + 6);
	dp = eth[0] & 1 ? NULL : port_by_mac(eth);
	if (dp) {
		if (dp != p)
			port_queue(dp, data, len);
		return;
	}
	/* broadcast, multicast, or no port has it */
	for (struct netport *o = g_ports; o; o = o->next)
		if (o != p)
			port_queue(o, data, len);
}

static void port_read(struct netport *p)
{
	ssize_t n = recv(p->fd, p->in + p->in_len, READ_SIZE - p->in_len, 0);
	uint32_t at = 0;

	if (n <= 0) {
		if (!n || (errno != EAGAIN && errno != EINTR))
			port_close(p);
		return;
	}
	p->in_len += n;
	while (p->in_len - at >= LEN_SIZE) {
		uint32_t len = get_be32(p->in + at);

		if (!len || len > MAX_FRAME) {
			port_close(p);
			break;
		}
		len += LEN_SIZE;
		if (p->in_len - at < len)
			break;
		net_forward(p, p->in + at, len);
		at += len;
	}
	p->in_len -= at;
	memmove(p->in, p->in + at, p->in_len);
	for (struct netport *o = g_ports; o; o = o->next)
		if (o->out_len && !o->blocked && !o->closed)
			port_flush(o);
}

static int set_nonblocking(int fd)
{
	return fcntl(fd, F_SETFL, fcntl(fd, F_GETFL) | O_NONBLOCK);
}

static void net_port_new(int lsock)
{
	int fd = plat_accept(lsock);
	int room = READ_SIZE;
	struct netport *p;

	if (fd < 0)
		return;
	/* macOS gives a Unix socket 8 KB */
	setsockopt(fd, SOL_SOCKET, SO_SNDBUF, &room, sizeof(room));
	/* not calloc: most ports never use most of it */
	p = malloc(sizeof(*p));
	if (!p || set_nonblocking(fd) ||
	    plat_poller_add(g_poller, fd, p, false)) {
		close(fd);
		free(p);
		return;
	}
	p->fd = fd;
	p->closed = p->blocked = false;
	p->mac = 0;
	p->in_len = p->out_head = p->out_len = 0;
	p->next = g_ports;
	g_ports = p;
}

/* free the closed ports; whether there were any */
static bool net_ports_free(void)
{
	bool any = false;

	for (struct netport **pp = &g_ports; *pp;) {
		struct netport *p = *pp;

		if (!p->closed) {
			pp = &p->next;
			continue;
		}
		*pp = p->next;
		close(p->fd);
		free(p);
		any = true;
	}
	return any;
}

/* switch frames until the lease is closed and the last port gone */
static int net_run(int lsock, int lease)
{
	uint64_t end = 0;

	signal(SIGPIPE, SIG_IGN);
	g_poller = plat_poller_new();
	if (g_poller < 0 || plat_poller_add(g_poller, lsock, &lsock, false) ||
	    plat_poller_add(g_poller, lease, &lease, false))
		return 1;
	for (;;) {
		struct plat_event evs[32];
		int n, timeout = -1;

		if (lease < 0 && !g_ports) {
			uint64_t now = now_ns();

			timeout = now < end ? (end - now) / 1000000 + 1 : 0;
		}
		n = plat_poller_wait(g_poller, evs, 32, timeout);
		/* time is up, and nobody waits to be accepted */
		if (!n && !timeout)
			return 0;
		for (int i = 0; i < n; i++) {
			struct netport *p = evs[i].tag;

			if (evs[i].tag == &lsock) {
				net_port_new(lsock);
			} else if (evs[i].tag == &lease) {
				close(lease);
				lease = -1;
				end = now_ns() + LINGER_NS;
			} else {
				if (evs[i].out && !p->closed)
					port_flush(p);
				if ((evs[i].in || evs[i].hup) && !p->closed)
					port_read(p);
			}
		}
		if (net_ports_free())
			end = now_ns() + LINGER_NS;
	}
}

int main(int argc, char **argv)
{
	struct sockaddr_un sa = { .sun_family = AF_UNIX };
	char dir[sizeof(sa.sun_path)], *slash;
	int dirfd, lsock, lease;
	pid_t pid;

	if (argc < 5 || strlen(argv[1]) >= sizeof(sa.sun_path))
		return 2;
	strcpy(sa.sun_path, argv[1]);
	strcpy(dir, argv[1]);
	lease = atoi(argv[2]);
	g_eth_offset = atoi(argv[3]);
	slash = strrchr(dir, '/');
	if (!slash)
		return 2;
	*slash = 0;
	/* Locked until all is cleaned up, by CLEANUP too, so not closed on
	 * exec: fork_net.py's _wait_ended() waits for it. */
	dirfd = open(dir, O_RDONLY | O_DIRECTORY);
	if (dirfd < 0 || flock(dirfd, LOCK_EX))
		return 1;
	lsock = plat_unix_socket();
	if (lsock < 0 || bind(lsock, (struct sockaddr *)&sa, sizeof(sa)) ||
	    listen(lsock, 64) || set_nonblocking(lsock))
		return 1;

	pid = fork();
	if (!pid)
		return net_run(lsock, lease);
	close(lsock);
	close(lease);
	while (pid > 0 && waitpid(pid, NULL, 0) < 0 && errno == EINTR)
		;
	unlink(argv[1]);
	if (!rmdir(dir) || errno == ENOENT)
		return 0;
	execv(argv[4], argv + 4);
	return 1;
}
