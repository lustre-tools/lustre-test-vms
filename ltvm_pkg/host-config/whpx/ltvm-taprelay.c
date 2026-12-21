// ltvm-taprelay: join a tap device to ltvm-vswitch as one of its ports.
// usage: ltvm-taprelay TAP PORT KEY_FILE [WINDOWS_SWITCH_EXE] REVISION
// Frames on the TCP side are QEMU's: 4-byte big-endian length, then the frame.
#define _GNU_SOURCE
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
#include <poll.h>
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
#include <sys/wait.h>
#include <unistd.h>

#define MAXFRAME 70000
#define NONCE_SIZE 32
#define REVISION_SIZE 16

static int tapfd;

struct uplink {
	int input;
	int output;
	pid_t child;
};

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

static int recv_exact(int fd, void *buffer, size_t size, int timeout)
{
	unsigned char *p = buffer;
	struct pollfd event = { .fd = fd, .events = POLLIN };

	while (size) {
		ssize_t n;
		int rc;

		do {
			rc = poll(&event, 1, timeout);
		} while (rc < 0 && errno == EINTR);
		if (rc <= 0)
			return -1;
		n = read(fd, p, size);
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
	int fd = socket(AF_UNIX, SOCK_DGRAM | SOCK_CLOEXEC, 0);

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

static int authenticate_switch(const struct uplink *link,
			       const unsigned char *key,
			       const char *revision)
{
	struct timeval timeout = { .tv_sec = 1 };
	unsigned char msg[1 + 2 * NONCE_SIZE + REVISION_SIZE];
	unsigned char reply[2 * NONCE_SIZE];
	unsigned char proof[NONCE_SIZE];
	struct iovec out = { msg + 1, NONCE_SIZE };
	char ack[4];
	unsigned int size;
	int input = link->input, output = link->output;
	int timeout_ms = link->child > 0 ? 4000 : 1000;

	if ((input == output &&
	     setsockopt(output, SOL_SOCKET, SO_SNDTIMEO, &timeout,
			sizeof(timeout)) < 0) ||
	    RAND_bytes(msg + 1, NONCE_SIZE) != 1 ||
	    socket_writev(output, &out, 1) < 0 ||
	    recv_exact(input, reply, sizeof(reply), timeout_ms) < 0)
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
	if (socket_writev(output, &out, 1) < 0 ||
	    recv_exact(input, ack, sizeof(ack), timeout_ms) < 0 ||
	    memcmp(ack, "LTVA", sizeof(ack)) != 0)
		return -1;

	timeout.tv_sec = 0;
	return input == output ?
		setsockopt(output, SOL_SOCKET, SO_SNDTIMEO, &timeout,
			   sizeof(timeout)) : 0;
}

static int open_pipe_uplink(struct uplink *link, const char *exe, const char *port)
{
	int to_windows[2], from_windows[2];
	pid_t child;

	if (pipe2(to_windows, O_CLOEXEC) < 0)
		return -1;
	if (pipe2(from_windows, O_CLOEXEC) < 0) {
		close(to_windows[0]);
		close(to_windows[1]);
		return -1;
	}
	fcntl(to_windows[1], F_SETPIPE_SZ, 256 << 10);
	fcntl(from_windows[0], F_SETPIPE_SZ, 256 << 10);
	child = fork();
	if (child == 0) {
		if (dup2(to_windows[0], STDIN_FILENO) >= 0 &&
		    dup2(from_windows[1], STDOUT_FILENO) >= 0)
			execl(exe, exe, "--stdio-uplink", port, NULL);
		perror("Windows uplink");
		_exit(127);
	}
	close(to_windows[0]);
	close(from_windows[1]);
	if (child < 0) {
		close(to_windows[1]);
		close(from_windows[0]);
		return -1;
	}
	link->input = from_windows[0];
	link->output = to_windows[1];
	link->child = child;
	return 0;
}

static void shutdown_uplink(const struct uplink *link)
{
	if (link->child > 0)
		kill(link->child, SIGTERM);
	else
		shutdown(link->input, SHUT_RDWR);
}

static void close_uplink(const struct uplink *link)
{
	shutdown_uplink(link);
	close(link->input);
	if (link->child > 0) {
		close(link->output);
		while (waitpid(link->child, NULL, 0) < 0 && errno == EINTR)
			;
	}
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
	const struct uplink *link = arg;

	for (;;) {
		ssize_t n = read(tapfd, buf, sizeof(buf));
		if (n < 0 && errno == EINTR)
			continue;
		if (n <= 0 || write_frame(link->output, buf, n) < 0)
			break;
	}
	shutdown_uplink(link);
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
	const char *revision;

	if ((argc != 5 && argc != 6) || strlen(argv[argc - 1]) != REVISION_SIZE) {
		fprintf(stderr, "usage: %s TAP PORT KEY_FILE [WINDOWS_SWITCH_EXE] REVISION\n", argv[0]);
		return 2;
	}
	revision = argv[argc - 1];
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
		struct uplink link = { .child = -1 };
		int ready;
		int rc;

		if (argc == 6) {
			rc = open_pipe_uplink(&link, argv[4], argv[2]);
		} else {
			int fd = socket(AF_INET, SOCK_STREAM | SOCK_CLOEXEC, 0);

			rc = fd;
			if (fd >= 0) {
				setsockopt(fd, IPPROTO_TCP, TCP_NODELAY, &one,
					   sizeof(one));
				rc = connect(fd, (struct sockaddr *)&sa, sizeof(sa));
				if (rc < 0)
					close(fd);
				link.input = fd;
				link.output = fd;
			}
		}
		if (rc < 0 || authenticate_switch(&link, key, revision) < 0) {
			if (rc >= 0)
				close_uplink(&link);
			usleep(200000);
			continue;
		}
		tapfd = open_tap(argv[1]);
		if (tapfd < 0) {
			close_uplink(&link);
			return 1;
		}
		rc = pthread_create(&t, NULL, tap_to_sock, &link);
		if (rc != 0) {
			fprintf(stderr, "pthread_create: %s\n", strerror(rc));
		} else {
			ready = relay_lock(port, revision);
			if (ready >= 0) {
				sock_to_tap(link.input);
				close(ready);
			} else {
				perror("bind relay readiness");
			}
			shutdown_uplink(&link);
			pthread_cancel(t);
			pthread_join(t, NULL);
		}
		close(tapfd);
		close_uplink(&link);
		usleep(200000);
	}
}
