// ltvm-taprelay: join a tap device to ltvm-vswitch as one of its ports.
// usage: ltvm-taprelay TAP PORT    (dials 127.0.0.1:PORT, redials when it drops)
// Frames on the TCP side are QEMU's: 4-byte big-endian length, then the frame.
#include <arpa/inet.h>
#include <errno.h>
#include <fcntl.h>
#include <linux/if.h>
#include <linux/if_tun.h>
#include <netinet/in.h>
#include <netinet/tcp.h>
#include <pthread.h>
#include <signal.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <sys/socket.h>
#include <sys/uio.h>
#include <unistd.h>

#define MAXFRAME 70000

static int tapfd, conn = -1;

static void *tap_to_sock(void *arg)
{
	static unsigned char buf[MAXFRAME];
	int fd = *(int *)arg;

	for (;;) {
		ssize_t n = read(tapfd, buf, sizeof(buf));
		uint32_t len;
		struct iovec iov[2];

		if (n < 0) {
			if (errno == EINTR)
				continue;
			break;
		}
		len = htonl(n);
		iov[0].iov_base = &len;
		iov[0].iov_len = 4;
		iov[1].iov_base = buf;
		iov[1].iov_len = n;
		if (writev(fd, iov, 2) != n + 4) {
			/* a short write only happens on error or shutdown */
			break;
		}
	}
	return NULL;
}

static void sock_to_tap(int fd)
{
	static unsigned char buf[4 * MAXFRAME];
	size_t have = 0;

	for (;;) {
		ssize_t n = read(fd, buf + have, sizeof(buf) - have);
		size_t off = 0;

		if (n <= 0) {
			if (n < 0 && errno == EINTR)
				continue;
			return;
		}
		have += n;
		while (have - off >= 4) {
			uint32_t len = ntohl(*(uint32_t *)(buf + off));

			if (len > MAXFRAME)
				return;
			if (have - off < 4 + len)
				break;
			/* the tap drops what it cannot take; do not stop for it */
			if (write(tapfd, buf + off + 4, len) < 0 && errno != EIO &&
			    errno != EINVAL && errno != ENOBUFS && errno != EAGAIN)
				return;
			off += 4 + len;
		}
		memmove(buf, buf + off, have - off);
		have -= off;
	}
}

int main(int argc, char **argv)
{
	struct ifreq ifr = { 0 };
	struct sockaddr_in sa = { .sin_family = AF_INET };
	int one = 1;

	if (argc != 3) {
		fprintf(stderr, "usage: %s TAP PORT\n", argv[0]);
		return 2;
	}
	signal(SIGPIPE, SIG_IGN);
	tapfd = open("/dev/net/tun", O_RDWR);
	if (tapfd < 0) {
		perror("/dev/net/tun");
		return 1;
	}
	ifr.ifr_flags = IFF_TAP | IFF_NO_PI;
	strncpy(ifr.ifr_name, argv[1], IFNAMSIZ - 1);
	if (ioctl(tapfd, TUNSETIFF, &ifr) < 0) {
		perror("TUNSETIFF");
		return 1;
	}
	sa.sin_addr.s_addr = htonl(INADDR_LOOPBACK);
	{
		/* retry until the switch listens, and again whenever it goes away */
		sa.sin_port = htons(atoi(argv[2]));
		for (;;) {
			pthread_t t;
			int fd = socket(AF_INET, SOCK_STREAM, 0);

			if (connect(fd, (struct sockaddr *)&sa, sizeof(sa)) < 0) {
				close(fd);
				usleep(200000);
				continue;
			}
			setsockopt(fd, IPPROTO_TCP, TCP_NODELAY, &one, sizeof(one));
			conn = fd;
			pthread_create(&t, NULL, tap_to_sock, &conn);
			sock_to_tap(fd);
			shutdown(fd, SHUT_RDWR);
			pthread_cancel(t);
			pthread_join(t, NULL);
			close(fd);
		}
	}
}
