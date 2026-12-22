/* SPDX-License-Identifier: GPL-2.0 */
#ifndef SHMRDMA_PLAT_WIN32_H
#define SHMRDMA_PLAT_WIN32_H

typedef intptr_t plat_notifier_t;
typedef SRWLOCK plat_spinlock_t;

static inline void plat_spin_init(plat_spinlock_t *lock)
{
	InitializeSRWLock(lock);
}

static inline void plat_spin_lock(plat_spinlock_t *lock)
{
	AcquireSRWLockExclusive(lock);
}

static inline void plat_spin_unlock(plat_spinlock_t *lock)
{
	ReleaseSRWLockExclusive(lock);
}

static inline void plat_spin_destroy(plat_spinlock_t *lock)
{
}

static inline plat_notifier_t plat_notifier_new(plat_notifier_t *writer)
{
	HANDLE event = CreateEventW(NULL, FALSE, FALSE, NULL);

	*writer = event ? (intptr_t)event : -1;
	return *writer;
}

static inline void plat_notifier_signal(plat_notifier_t event)
{
	SetEvent((HANDLE)event);
}

#endif
