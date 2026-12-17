// Synchronization: critical sections, SRW locks, condition variables, interlocked SLists, TLS and FLS slots, Sleep.
// SRW locks and condition variables are pointer-sized and may be zero-initialized statically, so they are built on
// the word itself with macOS's os_sync_wait_on_address (the same mechanism baselib's futex uses).
#include "pehost.h"

#include <errno.h>
#include <os/os_sync_wait_on_address.h>
#include <pthread.h>
#include <sched.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
#include <unistd.h>

#define ERROR_TIMEOUT 1460
#define INFINITE 0xffffffffu

// ---- futex helpers -------------------------------------------------------------------------------------------------
// Returns false on timeout.
bool ph_futex_wait(volatile uint32_t *addr, uint32_t expected, uint32_t timeout_ms) {
    int r;
    if (timeout_ms == INFINITE)
        r = os_sync_wait_on_address((void *)addr, expected, 4, OS_SYNC_WAIT_ON_ADDRESS_NONE);
    else
        r = os_sync_wait_on_address_with_timeout((void *)addr, expected, 4, OS_SYNC_WAIT_ON_ADDRESS_NONE,
                                                 OS_CLOCK_MACH_ABSOLUTE_TIME, (uint64_t)timeout_ms * 1000000ull);
    return !(r < 0 && errno == ETIMEDOUT);
}

void ph_futex_wake(volatile uint32_t *addr, bool all) {
    if (all) os_sync_wake_by_address_all((void *)addr, 4, OS_SYNC_WAKE_BY_ADDRESS_NONE);
    else os_sync_wake_by_address_any((void *)addr, 4, OS_SYNC_WAKE_BY_ADDRESS_NONE);
}

// ---- critical sections ---------------------------------------------------------------------------------------------
// CRITICAL_SECTION: DebugInfo +0 (our mutex), LockCount +8, RecursionCount +12, OwningThread +16, SpinCount +32.
typedef struct {
    pthread_mutex_t *mutex;
    LONG lock_count, recursion;
    uint64_t owner;
    void *semaphore;
    uint64_t spin;
} CS;

static void cs_init(CS *cs) {
    memset(cs, 0, sizeof *cs);
    cs->lock_count = -1;
    cs->mutex = malloc(sizeof *cs->mutex);
    pthread_mutexattr_t a;
    pthread_mutexattr_init(&a);
    pthread_mutexattr_settype(&a, PTHREAD_MUTEX_RECURSIVE);
    pthread_mutex_init(cs->mutex, &a);
    pthread_mutexattr_destroy(&a);
}

WIN("KERNEL32.dll", void, InitializeCriticalSection, CS *cs) { cs_init(cs); }
WIN("KERNEL32.dll", BOOL, InitializeCriticalSectionEx, CS *cs, DWORD spin, DWORD flags) {
    (void)flags;
    cs_init(cs);
    cs->spin = spin;
    return TRUE;
}
WIN("KERNEL32.dll", BOOL, InitializeCriticalSectionAndSpinCount, CS *cs, DWORD spin) {
    cs_init(cs);
    cs->spin = spin;
    return TRUE;
}
WIN("KERNEL32.dll", void, EnterCriticalSection, CS *cs) {
    if (!cs->mutex) ph_fatal("EnterCriticalSection on an uninitialized critical section %p", (void *)cs);
    pthread_mutex_lock(cs->mutex);
    cs->owner = ph_current_thread_id();
    cs->recursion++;
}
WIN("KERNEL32.dll", BOOL, TryEnterCriticalSection, CS *cs) {
    if (pthread_mutex_trylock(cs->mutex)) return FALSE;
    cs->owner = ph_current_thread_id();
    cs->recursion++;
    return TRUE;
}
WIN("KERNEL32.dll", void, LeaveCriticalSection, CS *cs) {
    if (--cs->recursion == 0) cs->owner = 0;
    pthread_mutex_unlock(cs->mutex);
}
WIN("KERNEL32.dll", void, DeleteCriticalSection, CS *cs) {
    if (cs->mutex) {
        pthread_mutex_destroy(cs->mutex);
        free(cs->mutex);
    }
    memset(cs, 0, sizeof *cs);
}

// ---- SRW locks -----------------------------------------------------------------------------------------------------
// Low 32 bits of the SRWLOCK: bit 31 writer, bit 30 waiters, bits 0-29 reader count.
#define SRW_WRITER 0x80000000u
#define SRW_WAITERS 0x40000000u
#define SRW_READERS 0x3fffffffu

static void srw_wait(volatile uint32_t *s, uint32_t seen) {
    if (!(seen & SRW_WAITERS)) {
        if (!__atomic_compare_exchange_n(s, &seen, seen | SRW_WAITERS, false, __ATOMIC_ACQ_REL, __ATOMIC_ACQUIRE))
            return;
        seen |= SRW_WAITERS;
    }
    ph_futex_wait(s, seen, INFINITE);
}

void ph_srw_acquire_exclusive(volatile uint32_t *s) {
    for (;;) {
        uint32_t v = __atomic_load_n(s, __ATOMIC_ACQUIRE);
        if (!(v & (SRW_WRITER | SRW_READERS))) {
            if (__atomic_compare_exchange_n(s, &v, v | SRW_WRITER, false, __ATOMIC_ACQUIRE, __ATOMIC_RELAXED)) return;
            continue;
        }
        srw_wait(s, v);
    }
}

void ph_srw_release_exclusive(volatile uint32_t *s) {
    uint32_t old = __atomic_exchange_n(s, 0, __ATOMIC_RELEASE);
    if (old & SRW_WAITERS) ph_futex_wake(s, true);
}

void ph_srw_acquire_shared(volatile uint32_t *s) {
    for (;;) {
        uint32_t v = __atomic_load_n(s, __ATOMIC_ACQUIRE);
        if (!(v & SRW_WRITER)) {
            if (__atomic_compare_exchange_n(s, &v, v + 1, false, __ATOMIC_ACQUIRE, __ATOMIC_RELAXED)) return;
            continue;
        }
        srw_wait(s, v);
    }
}

void ph_srw_release_shared(volatile uint32_t *s) {
    uint32_t v = __atomic_sub_fetch(s, 1, __ATOMIC_RELEASE);
    if ((v & SRW_READERS) == 0 && (v & SRW_WAITERS) &&
        __atomic_compare_exchange_n(s, &v, v & ~SRW_WAITERS, false, __ATOMIC_RELEASE, __ATOMIC_RELAXED))
        ph_futex_wake(s, true);
}

WIN("KERNEL32.dll", void, InitializeSRWLock, uint64_t *lock) { *lock = 0; }
WIN("KERNEL32.dll", void, AcquireSRWLockExclusive, uint64_t *lock) { ph_srw_acquire_exclusive((uint32_t *)lock); }
WIN("KERNEL32.dll", void, ReleaseSRWLockExclusive, uint64_t *lock) { ph_srw_release_exclusive((uint32_t *)lock); }
WIN("KERNEL32.dll", void, AcquireSRWLockShared, uint64_t *lock) { ph_srw_acquire_shared((uint32_t *)lock); }
WIN("KERNEL32.dll", void, ReleaseSRWLockShared, uint64_t *lock) { ph_srw_release_shared((uint32_t *)lock); }
WIN("KERNEL32.dll", BOOL, TryAcquireSRWLockExclusive, uint64_t *lock) {
    uint32_t v = 0;
    return __atomic_compare_exchange_n((uint32_t *)lock, &v, SRW_WRITER, false, __ATOMIC_ACQUIRE, __ATOMIC_RELAXED);
}

// ---- condition variables -------------------------------------------------------------------------------------------
// The low 32 bits are a wake sequence number.
WIN("KERNEL32.dll", void, InitializeConditionVariable, uint64_t *cv) { *cv = 0; }
WIN("KERNEL32.dll", BOOL, SleepConditionVariableSRW, uint64_t *cv, uint64_t *lock, DWORD ms, ULONG flags) {
    volatile uint32_t *seq = (uint32_t *)cv;
    uint32_t seen = __atomic_load_n(seq, __ATOMIC_ACQUIRE);
    bool shared = flags & 1;  // CONDITION_VARIABLE_LOCKMODE_SHARED
    if (shared) ph_srw_release_shared((uint32_t *)lock);
    else ph_srw_release_exclusive((uint32_t *)lock);
    bool woke = ph_futex_wait(seq, seen, ms);
    if (shared) ph_srw_acquire_shared((uint32_t *)lock);
    else ph_srw_acquire_exclusive((uint32_t *)lock);
    if (!woke) { ph_set_last_error(ERROR_TIMEOUT); return FALSE; }
    return TRUE;
}
WIN("KERNEL32.dll", BOOL, SleepConditionVariableCS, uint64_t *cv, CS *cs, DWORD ms) {
    volatile uint32_t *seq = (uint32_t *)cv;
    uint32_t seen = __atomic_load_n(seq, __ATOMIC_ACQUIRE);
    LONG depth = cs->recursion;
    cs->recursion = 0, cs->owner = 0;
    for (LONG i = 0; i < depth; i++) pthread_mutex_unlock(cs->mutex);
    bool woke = ph_futex_wait(seq, seen, ms);
    for (LONG i = 0; i < depth; i++) pthread_mutex_lock(cs->mutex);
    cs->recursion = depth, cs->owner = ph_current_thread_id();
    if (!woke) { ph_set_last_error(ERROR_TIMEOUT); return FALSE; }
    return TRUE;
}
WIN("KERNEL32.dll", void, WakeAllConditionVariable, uint64_t *cv) {
    __atomic_add_fetch((uint32_t *)cv, 1, __ATOMIC_RELEASE);
    ph_futex_wake((uint32_t *)cv, true);
}
WIN("KERNEL32.dll", void, WakeConditionVariable, uint64_t *cv) {
    __atomic_add_fetch((uint32_t *)cv, 1, __ATOMIC_RELEASE);
    ph_futex_wake((uint32_t *)cv, false);
}

// ---- interlocked singly linked lists (x64 SLIST_HEADER) ------------------------------------------------------------
// Low qword: Depth:16, Sequence:48. High qword: flags:4, NextEntry:60 (entry address >> 4).
typedef unsigned __int128 u128;

WIN("KERNEL32.dll", void, InitializeSListHead, u128 *head) { memset(head, 0, 16); }

WIN("KERNEL32.dll", void *, InterlockedFlushSList, u128 *head) {
    u128 old = __atomic_load_n(head, __ATOMIC_ACQUIRE), next;
    do {
        uint64_t lo = (uint64_t)old, hi = (uint64_t)(old >> 64);
        if (!(hi & ~0xfull)) return NULL;
        next = ((u128)(hi & 0xf) << 64) | (lo & ~0xffffull);
    } while (!__atomic_compare_exchange_n(head, &old, next, false, __ATOMIC_ACQ_REL, __ATOMIC_ACQUIRE));
    return (void *)((uint64_t)(old >> 64) & ~0xfull);
}

WIN("KERNEL32.dll", void *, InterlockedPushEntrySList, u128 *head, void **entry) {
    u128 old = __atomic_load_n(head, __ATOMIC_ACQUIRE), next;
    do {
        uint64_t lo = (uint64_t)old, hi = (uint64_t)(old >> 64);
        *entry = (void *)(hi & ~0xfull);
        uint64_t nlo = ((lo + 1) & 0xffff) | ((lo & ~0xffffull) + 0x10000);
        next = ((u128)(((uint64_t)entry & ~0xfull) | (hi & 0xf)) << 64) | nlo;
    } while (!__atomic_compare_exchange_n(head, &old, next, false, __ATOMIC_ACQ_REL, __ATOMIC_ACQUIRE));
    return (void *)((uint64_t)(old >> 64) & ~0xfull);
}

WIN("KERNEL32.dll", void *, InterlockedPopEntrySList, u128 *head) {
    u128 old = __atomic_load_n(head, __ATOMIC_ACQUIRE), next;
    void **first;
    do {
        uint64_t lo = (uint64_t)old, hi = (uint64_t)(old >> 64);
        first = (void **)(hi & ~0xfull);
        if (!first) return NULL;
        uint64_t nlo = ((lo - 1) & 0xffff) | ((lo & ~0xffffull) + 0x10000);
        next = ((u128)(((uint64_t)*first & ~0xfull) | (hi & 0xf)) << 64) | nlo;
    } while (!__atomic_compare_exchange_n(head, &old, next, false, __ATOMIC_ACQ_REL, __ATOMIC_ACQUIRE));
    return first;
}

// ---- TLS and FLS ---------------------------------------------------------------------------------------------------
#define TLS_OUT_OF_INDEXES 0xffffffffu
static uint8_t tls_used[PH_TLS_SLOTS], fls_used[PH_FLS_SLOTS];
typedef void WINAPI (*fls_callback)(void *);
fls_callback ph_fls_callbacks[PH_FLS_SLOTS];
static pthread_mutex_t slot_lock = PTHREAD_MUTEX_INITIALIZER;
extern void ph_for_each_teb(void (*fn)(ph_teb *, void *), void *arg);  // k32_thread.c

static void clear_tls(ph_teb *t, void *i) { t->tls[(uintptr_t)i] = NULL; }
static void clear_fls(ph_teb *t, void *i) { t->fls[(uintptr_t)i] = NULL; }

WIN("KERNEL32.dll", DWORD, TlsAlloc, void) {
    pthread_mutex_lock(&slot_lock);
    for (DWORD i = 0; i < PH_TLS_SLOTS; i++)
        if (!tls_used[i]) {
            tls_used[i] = 1;
            pthread_mutex_unlock(&slot_lock);
            ph_for_each_teb(clear_tls, (void *)(uintptr_t)i);
            return i;
        }
    pthread_mutex_unlock(&slot_lock);
    ph_set_last_error(ERROR_NOT_ENOUGH_MEMORY);
    return TLS_OUT_OF_INDEXES;
}
WIN("KERNEL32.dll", BOOL, TlsFree, DWORD i) {
    if (i >= PH_TLS_SLOTS || !tls_used[i]) { ph_set_last_error(ERROR_INVALID_PARAMETER); return FALSE; }
    ph_for_each_teb(clear_tls, (void *)(uintptr_t)i);
    tls_used[i] = 0;
    return TRUE;
}
WIN("KERNEL32.dll", void *, TlsGetValue, DWORD i) {
    if (i >= PH_TLS_SLOTS) { ph_set_last_error(ERROR_INVALID_PARAMETER); return NULL; }
    ph_set_last_error(ERROR_SUCCESS);
    return ph_current_teb()->tls[i];
}
WIN("KERNEL32.dll", BOOL, TlsSetValue, DWORD i, void *v) {
    if (i >= PH_TLS_SLOTS) { ph_set_last_error(ERROR_INVALID_PARAMETER); return FALSE; }
    ph_current_teb()->tls[i] = v;
    return TRUE;
}

WIN("KERNEL32.dll", DWORD, FlsAlloc, fls_callback cb) {
    pthread_mutex_lock(&slot_lock);
    for (DWORD i = 1; i < PH_FLS_SLOTS; i++)
        if (!fls_used[i]) {
            fls_used[i] = 1;
            ph_fls_callbacks[i] = cb;
            pthread_mutex_unlock(&slot_lock);
            ph_for_each_teb(clear_fls, (void *)(uintptr_t)i);
            return i;
        }
    pthread_mutex_unlock(&slot_lock);
    ph_set_last_error(ERROR_NOT_ENOUGH_MEMORY);
    return TLS_OUT_OF_INDEXES;
}
WIN("KERNEL32.dll", BOOL, FlsFree, DWORD i) {
    if (i >= PH_FLS_SLOTS || !fls_used[i]) { ph_set_last_error(ERROR_INVALID_PARAMETER); return FALSE; }
    ph_teb *t = ph_current_teb();
    if (ph_fls_callbacks[i] && t->fls[i]) GCALL(ph_fls_callbacks[i], t->fls[i]);
    ph_for_each_teb(clear_fls, (void *)(uintptr_t)i);
    ph_fls_callbacks[i] = NULL;
    fls_used[i] = 0;
    return TRUE;
}
WIN("KERNEL32.dll", void *, FlsGetValue, DWORD i) {
    if (i >= PH_FLS_SLOTS) { ph_set_last_error(ERROR_INVALID_PARAMETER); return NULL; }
    ph_set_last_error(ERROR_SUCCESS);
    return ph_current_teb()->fls[i];
}
WIN("KERNEL32.dll", BOOL, FlsSetValue, DWORD i, void *v) {
    if (i >= PH_FLS_SLOTS) { ph_set_last_error(ERROR_INVALID_PARAMETER); return FALSE; }
    ph_current_teb()->fls[i] = v;
    return TRUE;
}

// ---- sleeping ------------------------------------------------------------------------------------------------------
WIN("KERNEL32.dll", void, Sleep, DWORD ms) {
    if (!ms) { sched_yield(); return; }
    if (ms == INFINITE) for (;;) pause();
    struct timespec ts = {ms / 1000, (long)(ms % 1000) * 1000000};
    while (nanosleep(&ts, &ts)) {}
}
WIN("KERNEL32.dll", BOOL, SwitchToThread, void) { sched_yield(); return TRUE; }

#if PH_NATIVE
#include "bridges/k32_sync.inc"  // generated by tools/gen_bridges.py
#endif
