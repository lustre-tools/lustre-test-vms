// SPDX-License-Identifier: GPL-2.0
/*
 * Does a snapshot restore leave old translations behind?  Run this in the
 * guest, then save and restore the guest a few times (docs/HVF_64K.md):
 *
 *	gcc -O2 -pthread -o restore hvf_64k_restore.c && ./restore [SECONDS]
 *
 * One thread spends nearly all its time in an O_DIRECT read into pages that
 * are shared with a child, so each is copied, by a kernel that does not
 * touch the thread's own addresses.  The others read the same pages.  When
 * the read is done none of them may still see what was there before.
 */
#define _GNU_SOURCE
#include <fcntl.h>
#include <pthread.h>
#include <signal.h>
#include <stdatomic.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <sys/wait.h>
#include <time.h>
#include <unistd.h>

#define N 3000

static long pg;
static char *area;
static _Atomic unsigned long done;	/* rounds whose read has finished */
static atomic_ulong passes, bad;
static atomic_int stop;

#define MUST(x) do { if (!(x)) { perror(#x); exit(1); } } while (0)

static void *reader(void *arg)
{
	unsigned long seen = 0;
	unsigned seed = (uintptr_t)arg;

	while (!stop) {
		unsigned long round = done;

		/*
		 * Fill entries while it reads, but not all the time: after a
		 * restore the kernel should be there first.
		 */
		if (round == seen) {
			usleep(rand_r(&seed) % 1000);
			(void)*(_Atomic uint64_t *)(area + rand_r(&seed) % N * pg);
			continue;
		}
		for (int p = 0; p < N; p++) {
			uint64_t v = *(_Atomic uint64_t *)(area + p * pg);

			if (v != ~0UL) {
				if (!bad++)
					printf("FAIL round %lu page %d: %#lx\n",
					       round, p, v);
				fflush(stdout);
			}
		}
		seen = round;
		passes++;
	}
	return NULL;
}

int main(int argc, char **argv)
{
	int secs = argc > 1 ? atoi(argv[1]) : 30, fd, n;
	time_t end = time(NULL) + secs;
	unsigned long round = 0;
	pthread_t t[64];
	double in_read = 0, all = 0;

	pg = sysconf(_SC_PAGESIZE);
	n = sysconf(_SC_NPROCESSORS_ONLN) - 1;
	MUST(n > 0 && n <= 64);
	area = mmap(NULL, N * pg, PROT_READ | PROT_WRITE,
		    MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
	MUST(area != MAP_FAILED);
	memset(area, 0xff, N * pg);
	fd = open("restore.tmp", O_RDWR | O_CREAT | O_TRUNC | O_DIRECT, 0600);
	MUST(fd >= 0 && !unlink("restore.tmp"));
	MUST(write(fd, area, N * pg) == N * pg);
	for (long i = 0; i < n; i++)
		MUST(!pthread_create(&t[i], NULL, reader, (void *)i));

	while (time(NULL) < end && !bad) {
		struct timespec a, b, c;
		pid_t child;

		clock_gettime(CLOCK_MONOTONIC, &a);
		for (int p = 0; p < N; p++)
			*(_Atomic uint64_t *)(area + p * pg) = round;
		child = fork();
		MUST(child >= 0);
		if (!child) {
			pause();
			_exit(0);
		}
		clock_gettime(CLOCK_MONOTONIC, &b);
		MUST(pread(fd, area, N * pg, 0) == N * pg);
		clock_gettime(CLOCK_MONOTONIC, &c);
		passes = 0;
		done = ++round;
		while (passes < (unsigned long)n && !bad)
			usleep(100);
		kill(child, SIGKILL);
		waitpid(child, NULL, 0);
		in_read += c.tv_sec - b.tv_sec + (c.tv_nsec - b.tv_nsec) / 1e9;
		clock_gettime(CLOCK_MONOTONIC, &b);
		all += b.tv_sec - a.tv_sec + (b.tv_nsec - a.tv_nsec) / 1e9;
	}
	stop = 1;
	for (int i = 0; i < n; i++)
		pthread_join(t[i], NULL);
	printf("%s: %lu rounds, %.0f%% of the time in reads\n",
	       bad ? "FAILED" : "ok", round, 100 * in_read / all);
	return !!bad;
}
