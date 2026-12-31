/* SPDX-License-Identifier: GPL-2.0 */
/*
 * Platform primitives for shmrdmad's worker and copy paths, and for
 * forknet's sockets.  Windows uses Win32 events and the device transport
 * in win32-transport.c.
 *
 * On Unix, in plat_linux.h or plat_macos.h:
 *   - poller: a set of fds that wakes one thread (epoll / kqueue);
 *   - notifiers: the kick and call fds QEMU passes, and each worker's
 *     wake fd.  An eventfd on Linux; on macOS QEMU uses non-blocking
 *     pipes (it writes an 8-byte 1 per kick and drops it when the pipe
 *     is full).  PLAT_NOTIFIER_DRAIN says whether kick fds must be
 *     drained.  A drained fd must have exactly one poller: epoll and
 *     kqueue both re-check readability before reporting an event, so
 *     a drain by one thread drops the others' wakeups for that kick;
 *   - spinlocks, and the socket calls whose flags macOS lacks.
 *
 * By arch, here: now_ns, cpu_relax, the non-temporal bulk copy.
 *
 * Everything is static inline: each program is one translation unit
 * (ltvm builds it with a single cc call), and spinlocks and notifiers
 * sit on the hot path.
 */
#ifndef SHMRDMA_PLAT_H
#define SHMRDMA_PLAT_H

#include <errno.h>
#include <fcntl.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>

#if defined(__x86_64__)
#include <immintrin.h>
#endif

#define ACQ(p)		__atomic_load_n((p), __ATOMIC_ACQUIRE)
#define RLX(p)		__atomic_load_n((p), __ATOMIC_RELAXED)
#ifndef REL
#define REL(p, v)	__atomic_store_n((p), (v), __ATOMIC_RELEASE)
#endif

/* one event from plat_poller_wait() */
struct plat_event {
	void *tag;		/* what plat_poller_add() was given */
	bool hup;		/* the peer hung up, or the fd is in error */
	bool in;		/* there is something to read */
	bool out;		/* room to write, if plat_poller_want_write() */
};

#ifdef _WIN32
#include "plat_win32.h"
#else
#include <sys/socket.h>
#include <unistd.h>

typedef int plat_notifier_t;

#if defined(__linux__)
#include "plat_linux.h"
#elif defined(__APPLE__)
#include "plat_macos.h"
#else
#error "shmrdmad: no platform layer for this OS"
#endif

/*
 * Interface each OS file provides:
 *
 *   int  plat_poller_new(void);
 *   int  plat_poller_add(int poller, int fd, void *tag, bool edge);
 *		0, also when fd was already there
 *   int  plat_poller_want_write(int poller, int fd, void *tag, bool on);
 *		start or stop reporting room to write on an fd
 *		added without edge
 *   void plat_poller_del(int poller, int fd);
 *   int  plat_poller_wait(int poller, struct plat_event *evs, int max,
 *			   int timeout_ms);
 *   int  plat_notifier_new(int *wfd);	read end; *wfd the write end
 *   PLAT_NOTIFIER_DRAIN		1 if kick fds must be drained
 *   plat_spinlock_t, plat_spin_init/lock/unlock/destroy
 *   int  plat_unix_socket(void);	AF_UNIX stream, close-on-exec
 *   int  plat_accept(int lsock);	close-on-exec
 *   ssize_t plat_recvmsg(int sock, struct msghdr *mh);
 *		received fds close-on-exec
 *   PLAT_MSG_NOSIGNAL			send() flag (SIGPIPE is ignored)
 */

/* wake whoever waits on the read end; EAGAIN means a wake is pending */
static inline void plat_notifier_signal(int wfd)
{
	static const uint64_t one = 1;

	(void)!write(wfd, &one, sizeof(one));
}

/*
 * Empty a notifier's read end (non-blocking).  True when its writer is
 * gone: a pipe whose write end QEMU closed reads as EOF, and stays
 * readable, so the caller must stop polling it.  An eventfd never does.
 */
static inline bool plat_notifier_drain(int rfd)
{
	uint64_t buf[64];
	ssize_t n;

	do {
		n = read(rfd, buf, sizeof(buf));
	} while (n == (ssize_t)sizeof(buf) || (n < 0 && errno == EINTR));
	return n == 0;
}

#endif /* !_WIN32 */

/* ---------------------------------------------------------------- */
/* by arch                                                          */

static inline uint64_t now_ns(void)
{
	struct timespec ts;

	clock_gettime(CLOCK_MONOTONIC, &ts);
	return (uint64_t)ts.tv_sec * 1000000000ull + ts.tv_nsec;
}

static inline void cpu_relax(void)
{
#if defined(__x86_64__)
	__builtin_ia32_pause();
#elif defined(__aarch64__)
	__asm__ volatile("yield");
#endif
}

/*
 * Bulk copies into another guest's buffer can use non-temporal stores:
 * the destination is not in this CPU's cache, and streaming stores skip
 * reading each destination line first.  AVX2 on x86_64.  On aarch64
 * plain memcpy is kept: on an Apple M5, NEON ldp/stp, stnp and
 * ldnp/stnp copies all measured within 2% of libc memcpy, about
 * 50 GB/s per thread from DRAM (tools/memcpy_bw.c), so plat_have_nt
 * stays false there.
 */
__attribute__((unused)) static bool plat_have_nt;

#if defined(__x86_64__)
__attribute__((target("avx2")))
static inline void plat_copy_nt(uint8_t *dst, const uint8_t *src, uint64_t n)
{
	uint64_t head = (32 - ((uintptr_t)dst & 31)) & 31;

	if (head > n)
		head = n;
	memcpy(dst, src, head);
	dst += head;
	src += head;
	n -= head;
	while (n >= 128) {
		__m256i a = _mm256_loadu_si256((const __m256i *)src);
		__m256i b = _mm256_loadu_si256((const __m256i *)(src + 32));
		__m256i c = _mm256_loadu_si256((const __m256i *)(src + 64));
		__m256i d = _mm256_loadu_si256((const __m256i *)(src + 96));

		_mm256_stream_si256((__m256i *)dst, a);
		_mm256_stream_si256((__m256i *)(dst + 32), b);
		_mm256_stream_si256((__m256i *)(dst + 64), c);
		_mm256_stream_si256((__m256i *)(dst + 96), d);
		dst += 128;
		src += 128;
		n -= 128;
	}
	memcpy(dst, src, n);
}

/* order streaming stores before what follows */
static inline void plat_nt_fence(void)
{
	_mm_sfence();
}

static inline void plat_init(void)
{
	__builtin_cpu_init();
	plat_have_nt = __builtin_cpu_supports("avx2") &&
		       !getenv("SHMRDMA_NO_NT");
}
#else
static inline void plat_copy_nt(uint8_t *dst, const uint8_t *src, uint64_t n)
{
	memcpy(dst, src, n);
}

static inline void plat_nt_fence(void)
{
}

static inline void plat_init(void)
{
}
#endif

#endif /* SHMRDMA_PLAT_H */
