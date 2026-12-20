// ltvm-taprelay: join a tap device to ltvm-vswitch as one of its ports.
// usage: ltvm-taprelay TAP PORT KEY_FILE REVISION (redials on disconnect)
// Frames on the TCP side are QEMU's: 4-byte big-endian length, then the frame.
#include <arpa/inet.h>
#include <errno.h>
#include <fcntl.h>
#include <linux/if.h>
#include <linux/if_tun.h>
#include <netinet/in.h>
#include <netinet/tcp.h>
#include <openssl/crypto.h>
#include <openssl/hmac.h>
#include <openssl/rand.h>
#include <pthread.h>
#include <signal.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <sys/socket.h>
#include <sys/un.h>
#include <sys/uio.h>
#include <unistd.h>

#define MAXFRAME 70000
#define NONCE_SIZE 32
#define REVISION_SIZE 16

static int tapfd;

static int socket_writev(int fd, struct iovec *iov, int count)
{
	while (count) {
		ssize_t n = writev(fd, iov, count);

		if (n < 0 && errno == EINTR)
			continue;
		if (n <= 0)
			return -1;
		while (count && (size_t)n >= iov->iov_len) {
			n -= iov->iov_len;
			iov++;
			count--;
		}
		if (count) {
			iov->iov_base = (char *)iov->iov_base + n;
			iov->iov_len -= n;
		}
	}
	return 0;
}

static int recv_exact(int fd, void *buffer, size_t size)
{
	unsigned char *p = buffer;

	while (size) {
		ssize_t n = recv(fd, p, size, 0);

		if (n < 0 && errno == EINTR)
			continue;
		if (n <= 0)
			return -1;
		p += n;
		size -= n;
	}
	return 0;
}

static int relay_lock(unsigned int port, const char *revision)
{
	struct sockaddr_un local = { .sun_family = AF_UNIX };
	int len = snprintf(local.sun_path + 1, sizeof(local.sun_path) - 1,
			   "ltvm-whpx-relay-%u%s%s", port,
			   *revision ? "-" : "", revision);
	int fd = socket(AF_UNIX, SOCK_DGRAM, 0);

	if (fd < 0)
		return -1;
	if (bind(fd, (struct sockaddr *)&local,
		 offsetof(struct sockaddr_un, sun_path) + 1 + len) < 0) {
		int err = errno;

		close(fd);
		errno = err;
		return -1;
	}
	return fd;
}

static int authenticate_switch(int fd, const unsigned char *key,
			       const char *revision)
{
	struct timeval timeout = { .tv_sec = 1 };
	unsigned char msg[1 + 2 * NONCE_SIZE + REVISION_SIZE];
	unsigned char reply[2 * NONCE_SIZE];
	unsigned char proof[NONCE_SIZE];
	struct iovec out = { msg + 1, NONCE_SIZE };
	char ack[4];
	unsigned int size;

	if (setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &timeout, sizeof(timeout)) < 0 ||
	    setsockopt(fd, SOL_SOCKET, SO_SNDTIMEO, &timeout, sizeof(timeout)) < 0 ||
	    RAND_bytes(msg + 1, NONCE_SIZE) != 1 ||
	    socket_writev(fd, &out, 1) < 0 ||
	    recv_exact(fd, reply, sizeof(reply)) < 0)
		return -1;

	memcpy(msg + 1 + NONCE_SIZE, reply, NONCE_SIZE);
	memcpy(msg + 1 + 2 * NONCE_SIZE, revision, REVISION_SIZE);
	msg[0] = 'S';
	if (!HMAC(EVP_sha256(), key, NONCE_SIZE, msg, sizeof(msg), proof, &size) ||
	    size != NONCE_SIZE ||
	    CRYPTO_memcmp(reply + NONCE_SIZE, proof, NONCE_SIZE) != 0)
		return -1;

	msg[0] = 'R';
	if (!HMAC(EVP_sha256(), key, NONCE_SIZE, msg, sizeof(msg), proof, &size) ||
	    size != NONCE_SIZE)
		return -1;
	out.iov_base = proof;
	out.iov_len = sizeof(proof);
	if (socket_writev(fd, &out, 1) < 0 || recv_exact(fd, ack, sizeof(ack)) < 0 ||
	    memcmp(ack, "LTVA", sizeof(ack)) != 0)
		return -1;

	timeout.tv_sec = 0;
	if (setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &timeout, sizeof(timeout)) < 0)
		return -1;
	return setsockopt(fd, SOL_SOCKET, SO_SNDTIMEO, &timeout, sizeof(timeout));
}

static int open_tap(const char *name)
{
	struct ifreq ifr = { 0 };
	int fd = open("/dev/net/tun", O_RDWR);

	if (fd < 0) {
		perror("/dev/net/tun");
		return -1;
	}
	ifr.ifr_flags = IFF_TAP | IFF_NO_PI;
	strncpy(ifr.ifr_name, name, IFNAMSIZ - 1);
	if (ioctl(fd, TUNSETIFF, &ifr) < 0) {
		perror("TUNSETIFF");
		close(fd);
		return -1;
	}
	return fd;
}

static int write_frame(int fd, unsigned char *buf, size_t size)
{
	uint32_t len = htonl(size);
	struct iovec iov[] = {
		{ &len, sizeof(len) },
		{ buf, size },
	};

	return socket_writev(fd, iov, 2);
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
	struct sockaddr_in sa = { .sin_family = AF_INET };
	int one = 1;
	unsigned char key[NONCE_SIZE];
	FILE *file;
	unsigned long port;
	char *end;
	int lease;

	if (argc != 5 || strlen(argv[4]) != REVISION_SIZE) {
		fprintf(stderr, "usage: %s TAP PORT KEY_FILE REVISION\n", argv[0]);
		return 2;
	}
	port = strtoul(argv[2], &end, 10);
	if (!port || port > UINT16_MAX || *end || strlen(argv[1]) >= IFNAMSIZ) {
		fprintf(stderr, "invalid tap name or port\n");
		return 2;
	}
	file = fopen(argv[3], "rb");
	if (!file || fread(key, 1, sizeof(key), file) != sizeof(key) ||
	    fgetc(file) != EOF) {
		fprintf(stderr, "cannot read relay key file\n");
		return 1;
	}
	fclose(file);
	lease = relay_lock(port, "");
	if (lease < 0) {
		perror("bind relay lock");
		return 1;
	}
	signal(SIGPIPE, SIG_IGN);
	sa.sin_addr.s_addr = htonl(INADDR_LOOPBACK);
	sa.sin_port = htons(port);
	for (;;) {
		pthread_t t;
		int fd = socket(AF_INET, SOCK_STREAM, 0);
		int ready;
		int rc;

		if (fd < 0) {
			usleep(200000);
			continue;
		}
		setsockopt(fd, IPPROTO_TCP, TCP_NODELAY, &one, sizeof(one));
		if (connect(fd, (struct sockaddr *)&sa, sizeof(sa)) < 0 ||
		    authenticate_switch(fd, key, argv[4]) < 0) {
			close(fd);
			usleep(200000);
			continue;
		}
		tapfd = open_tap(argv[1]);
		if (tapfd < 0)
			return 1;
		rc = pthread_create(&t, NULL, tap_to_sock, &fd);
		if (rc != 0) {
			fprintf(stderr, "pthread_create: %s\n", strerror(rc));
		} else {
			ready = relay_lock(port, argv[4]);
			if (ready >= 0) {
				sock_to_tap(fd);
				close(ready);
			} else {
				perror("bind relay readiness");
			}
			shutdown(fd, SHUT_RDWR);
			pthread_cancel(t);
			pthread_join(t, NULL);
		}
		close(tapfd);
		close(fd);
		usleep(200000);
	}
}
