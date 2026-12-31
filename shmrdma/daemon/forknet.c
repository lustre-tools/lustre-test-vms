// SPDX-License-Identifier: GPL-2.0
/*
 * forknet: the network of one forked cluster, shmrdmad -f SOCKET.
 *
 * Each node's QEMU connects to SOCKET (-netdev stream) and is a port of
 * a learning switch, as a virtio-net NIC is one of shmnet.c's.  Both
 * ways a frame is its length, 4 bytes big-endian, and that many bytes,
 * the Ethernet header g_eth_offset bytes in: 0, or 12 behind a struct
 * vnet_hdr.
 *
 * A port that does not keep up loses frames, always whole ones, and
 * holds up nobody.
 *
 * The other half of its life is in ltvm_pkg/fork_net.py.  The lease is
 * a pipe whose write end the launcher holds.  The network ends once that
 * is closed and there has been no port for LINGER_NS, and with it all
 * that shmrdmad does for its nodes.  One process serves; the other only
 * waits for it, however it ends, then removes the network's directory.
 *
 * Included by shmrdmad.c, and runs on one thread, which shares nothing
 * with the others.
 */
#define _GNU_SOURCE
#include <errno.h>
#include <fcntl.h>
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

struct lanport {
	/* first: see lan_port().  No longer attached, it is freed once the
	 * events at hand are done. */
	struct ethport eth;
	int fd;
	bool blocked;		/* its socket is full */
	uint32_t in_len;
	/* the frames that wait for it: a ring in out[] */
	uint32_t out_head, out_len;
	uint8_t in[READ_SIZE];
	uint8_t out[BACKLOG];
};

/* No mac_hold_ns: unlike shmnet's, a port cannot keep a MAC from
 * another.  These are all nodes of one cluster, and a test may move an
 * address between two that run. */
static struct segment g_lan;
static int g_lan_poller;
static uint32_t g_eth_offset;
static struct sockaddr_un g_lan_addr = { .sun_family = AF_UNIX };
static char g_lan_dir[sizeof(g_lan_addr.sun_path)];
static int g_lan_dirfd;
static pid_t g_waiter;		/* who removes the directory */
static int g_lease;

/* the port that e is, or NULL for none */
static struct lanport *lan_port(struct ethport *e)
{
	return (struct lanport *)e;
}

static void lan_close(struct lanport *p)
{
	p->eth.attached = false;
	p->eth.mac = 0;
}

/* a frame, its length included, for p; dropped when p has no room */
static void lan_queue(struct lanport *p, const uint8_t *data, uint32_t len)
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
static void lan_flush(struct lanport *p)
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
			lan_close(p);
			return;
		}
		sent = 0;
	}
	p->out_len -= sent;
	/* an empty ring starts over, in memory it has touched already */
	p->out_head = p->out_len ? (p->out_head + sent) % BACKLOG : 0;
	if (p->blocked != !!p->out_len) {
		p->blocked = !p->blocked;
		if (plat_poller_want_write(g_lan_poller, p->fd, p, p->blocked))
			lan_close(p);
	}
}

/* a frame p sent, its length included */
static void lan_forward(struct lanport *p, const uint8_t *data, uint32_t len)
{
	const uint8_t *eth = data + LEN_SIZE + g_eth_offset;
	struct ethport *dp;

	if (len < LEN_SIZE + g_eth_offset + ETH_HLEN)
		return;
	if (!(eth[6] & 1))
		port_claim_mac(&g_lan, &p->eth, eth + 6);
	dp = eth[0] & 1 ? NULL : port_by_mac(&g_lan, eth);
	if (dp) {
		if (dp != &p->eth)
			lan_queue(lan_port(dp), data, len);
		return;
	}
	/* broadcast, multicast, or no port has it */
	for (struct ethport *o = g_lan.ports; o; o = o->next)
		if (o != &p->eth)
			lan_queue(lan_port(o), data, len);
}

static void lan_read(struct lanport *p)
{
	ssize_t n = recv(p->fd, p->in + p->in_len, READ_SIZE - p->in_len, 0);
	uint32_t at = 0;

	if (n <= 0) {
		if (!n || (errno != EAGAIN && errno != EINTR))
			lan_close(p);
		return;
	}
	p->in_len += n;
	while (p->in_len - at >= LEN_SIZE) {
		uint32_t len = get_be32(p->in + at);

		if (!len || len > MAX_FRAME) {
			lan_close(p);
			break;
		}
		len += LEN_SIZE;
		if (p->in_len - at < len)
			break;
		lan_forward(p, p->in + at, len);
		at += len;
	}
	p->in_len -= at;
	memmove(p->in, p->in + at, p->in_len);
	for (struct lanport *o = lan_port(g_lan.ports); o;
	     o = lan_port(o->eth.next))
		if (o->out_len && !o->blocked && o->eth.attached)
			lan_flush(o);
}

static int set_nonblocking(int fd)
{
	return fcntl(fd, F_SETFL, fcntl(fd, F_GETFL) | O_NONBLOCK);
}

static void lan_port_new(int lsock)
{
	int fd = plat_accept(lsock);
	int room = READ_SIZE;
	struct lanport *p;

	if (fd < 0)
		return;
	/* macOS gives a Unix socket 8 KB */
	setsockopt(fd, SOL_SOCKET, SO_SNDBUF, &room, sizeof(room));
	/* not calloc: most ports never use most of it */
	p = malloc(sizeof(*p));
	if (!p || set_nonblocking(fd) ||
	    plat_poller_add(g_lan_poller, fd, p, false)) {
		close(fd);
		free(p);
		return;
	}
	p->eth = (struct ethport){ .attached = true, .next = g_lan.ports };
	p->fd = fd;
	p->blocked = false;
	p->in_len = p->out_head = p->out_len = 0;
	g_lan.ports = &p->eth;
}

/* free the closed ports; whether there were any */
static bool lan_ports_free(void)
{
	bool any = false;

	for (struct ethport **pp = &g_lan.ports; *pp;) {
		struct lanport *p = lan_port(*pp);

		if (p->eth.attached) {
			pp = &p->eth.next;
			continue;
		}
		*pp = p->eth.next;
		close(p->fd);
		free(p);
		any = true;
	}
	return any;
}

/* remove the network's directory and what shmrdmad and shmrdma.py's
 * Daemon put there */
static void lan_remove(void)
{
	static const char *const names[] = {
		"rdma.sock", "rdma.sock.ctl", "net.sock", "net.sock.stats",
		"net.sock.stats.tmp", "shmrdmad.pid", "shmrdmad.log",
		"shmrdmad.lock",
	};

	/* not by path: there may be another network there by now */
	unlinkat(g_lan_dirfd, strrchr(g_lan_addr.sun_path, '/') + 1, 0);
	for (size_t i = 0; i < sizeof(names) / sizeof(*names); i++)
		unlinkat(g_lan_dirfd, names[i], 0);
	rmdir(g_lan_dir);
}

/*
 * Lock the directory of the socket path and fork.  Returns 0 as the
 * process that is to serve the network, and only then.
 */
int forknet_start(const char *path, int lease, uint32_t eth_offset)
{
	const char *slash = strrchr(path, '/');
	pid_t pid;

	if (!slash || strlen(path) >= sizeof(g_lan_dir)) {
		errno = EINVAL;
		return 1;
	}
	strcpy(g_lan_addr.sun_path, path);
	memcpy(g_lan_dir, path, slash - path);
	g_lease = lease;
	g_eth_offset = eth_offset;
	/* until all is cleaned up: fork_net.py's _wait_ended() */
	g_lan_dirfd = open(g_lan_dir, O_RDONLY | O_DIRECTORY | O_CLOEXEC);
	if (g_lan_dirfd < 0 || flock(g_lan_dirfd, LOCK_EX))
		return 1;
	g_waiter = getpid();
	pid = fork();
	if (pid < 0)
		return 1;
	if (!pid)
		return 0;
	close(lease);
	while (waitpid(pid, NULL, 0) < 0 && errno == EINTR)
		;
	lan_remove();
	exit(0);
}

/* switch frames until the lease is closed and the last port gone */
static int lan_run(void)
{
	int lsock = plat_unix_socket();
	uint64_t end = 0;

	plat_spin_init(&g_lan.mac_lock);
	g_lan_poller = plat_poller_new();
	if (lsock < 0 || g_lan_poller < 0 ||
	    bind(lsock, (struct sockaddr *)&g_lan_addr, sizeof(g_lan_addr)) ||
	    listen(lsock, 64) || set_nonblocking(lsock) ||
	    plat_poller_add(g_lan_poller, lsock, &lsock, false) ||
	    plat_poller_add(g_lan_poller, g_lease, &g_lease, false))
		return 1;
	for (;;) {
		struct plat_event evs[32];
		int n, timeout = -1;

		if (g_lease < 0 && !g_lan.ports) {
			uint64_t now = now_ns();

			timeout = now < end ? (end - now) / 1000000 + 1 : 0;
		}
		n = plat_poller_wait(g_lan_poller, evs, 32, timeout);
		/* time is up, and nobody waits to be accepted */
		if (!n && !timeout)
			return 0;
		for (int i = 0; i < n; i++) {
			struct lanport *p = evs[i].tag;

			if (evs[i].tag == &lsock) {
				lan_port_new(lsock);
			} else if (evs[i].tag == &g_lease) {
				close(g_lease);
				g_lease = -1;
				end = now_ns() + LINGER_NS;
			} else {
				if (evs[i].out && p->eth.attached)
					lan_flush(p);
				if ((evs[i].in || evs[i].hup) && p->eth.attached)
					lan_read(p);
			}
		}
		if (lan_ports_free())
			end = now_ns() + LINGER_NS;
	}
}

/* a pthread_create() function: serve the network, and exit with it */
void *forknet_run(void *arg)
{
	int rc = lan_run();

	(void)arg;
	if (getppid() != g_waiter)
		lan_remove();
	_exit(rc);
}
