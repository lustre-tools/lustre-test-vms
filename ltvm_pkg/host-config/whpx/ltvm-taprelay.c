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
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <sys/socket.h>
#include <sys/uio.h>
#include <unistd.h>

#define MAXFRAME 70000

static int tapfd;

static int write_frame(int fd, unsigned char *buf, size_t size)
{
	uint32_t len = htonl(size);
	struct iovec iov[] = {
		{ &len, sizeof(len) },
		{ buf, size },
	};
	int first = 0;

	while (first < 2) {
		ssize_t n = writev(fd, iov + first, 2 - first);

		if (n < 0 && errno == EINTR)
			continue;
		if (n <= 0)
			return -1;
		while (first < 2 && (size_t)n >= iov[first].iov_len) {
			n -= iov[first].iov_len;
			first++;
		}
		if (first < 2) {
			iov[first].iov_base = (char *)iov[first].iov_base + n;
			iov[first].iov_len -= n;
		}
	}
	return 0;
}

static void *tap_to_sock(void *arg)
{
	static unsigned char buf[MAXFRAME];
	int fd = *(int *)arg;

	for (;;) {
		ssize_t n = read(tapfd, buf, sizeof(buf));
		if (n < 0 && errno == EINTR)
			continue;
		if (n <= 0 || write_frame(fd, buf, n) < 0)
			break;
	}
	shutdown(fd, SHUT_RDWR);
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
			uint32_t len;
			ssize_t written;

			memcpy(&len, buf + off, sizeof(len));
			len = ntohl(len);
			if (len < 14 || len > MAXFRAME)
				return;
			if (have - off < 4 + len)
				break;
			do {
				written = write(tapfd, buf + off + 4, len);
			} while (written < 0 && errno == EINTR);
			if (written >= 0 && (size_t)written != len)
				return;
			if (written < 0 && errno != EINVAL &&
			    errno != ENOBUFS && errno != EAGAIN)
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
			int rc;

			if (fd < 0 || connect(fd, (struct sockaddr *)&sa, sizeof(sa)) < 0) {
				if (fd >= 0)
					close(fd);
				usleep(200000);
				continue;
			}
			setsockopt(fd, IPPROTO_TCP, TCP_NODELAY, &one, sizeof(one));
			rc = pthread_create(&t, NULL, tap_to_sock, &fd);
			if (rc != 0) {
				fprintf(stderr, "pthread_create: %s\n", strerror(rc));
				close(fd);
				usleep(200000);
				continue;
			}
			sock_to_tap(fd);
			shutdown(fd, SHUT_RDWR);
			pthread_cancel(t);
			pthread_join(t, NULL);
			close(fd);
		}
	}
}
