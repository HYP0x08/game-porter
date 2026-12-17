// Threads: CreateThread, thread handles, and SuspendThread/GetThreadContext for the garbage collector's
// stop-the-world. Suspension uses a signal: the target captures its registers in the handler and waits there until
// ResumeThread.
//
// arm64: DLL code runs as lifted C, with the guest's stack (what its rsp points into) separate from the host stack the
// C runs on. Each thread gets one mapping: guest stack on top, host stack below it, so the range from a suspended
// thread's host sp up to its guest stack top covers both, and the collector, scanning [Rsp, StackBase), sees the
// pointers lifted code holds in host registers (saved by the signal) and host frames as well as the guest frames.
#include "pehost.h"

#include <errno.h>
#include <mach/mach.h>
#include <pthread.h>
#include <signal.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <sys/ucontext.h>
#include <unistd.h>

#define CREATE_SUSPENDED 0x4
#define SUSPEND_SIGNAL SIGUSR2
#define DLL_PROCESS_ATTACH 1
#define DLL_THREAD_ATTACH 2
#define DLL_THREAD_DETACH 3

struct ph_thread {
    ph_handle h;
    pthread_t pt;
    DWORD tid;
    DWORD WINAPI (*start)(void *);
    void *param;
    DWORD exit_code;
    volatile int finished;
    ph_teb *teb;
    uint64_t stack_lo, stack_hi;
    int suspend_count;
    volatile int start_gate;  // CREATE_SUSPENDED: 0 until the first ResumeThread
    semaphore_t ack, resume;
    uint64_t guest_lo, guest_hi;  // arm64: the guest stack (stack_lo/stack_hi span host and guest stacks)
    bool foreign;                 // a thread the DLL did not create (the player's), adopted on its first call
    _Alignas(16) uint8_t ctx[0x4d0];
    WCHAR *description;
    ph_thread *next;
};

static ph_thread *threads;
static pthread_mutex_t thread_lock = PTHREAD_MUTEX_INITIALIZER;
static DWORD next_tid = 0x100;
extern void ph_signal_stack(void);
extern void ph_dll_notify(DWORD reason);  // main.c: TLS callbacks + DllMain for thread attach/detach

DWORD ph_thread_id_of(ph_thread *t) { return t->tid; }

// The stack the DLL sees (TEB StackBase/StackLimit).
void ph_thread_stack(ph_thread *t, uint64_t *lo, uint64_t *hi) {
#if PH_NATIVE
    *lo = t->stack_lo, *hi = t->guest_hi;
#else
    *lo = t->stack_lo, *hi = t->stack_hi;
#endif
}

#if PH_NATIVE
#define HOST_STACK (64u << 20)  // lifted C nests one C frame per guest call: generous, and only touched pages count
static bool stack_attr(pthread_attr_t *attr, ph_thread *t, size_t guest_size) {
    size_t page = 0x4000, guard = page;
    guest_size = (guest_size + page - 1) & ~(page - 1);
    uint8_t *m = mmap(NULL, guard + HOST_STACK + guest_size, PROT_READ | PROT_WRITE, MAP_PRIVATE | MAP_ANON, -1, 0);
    if (m == MAP_FAILED) return false;
    mprotect(m, guard, PROT_NONE);
    pthread_attr_setstack(attr, m + guard, HOST_STACK);
    t->guest_lo = (uint64_t)m + guard + HOST_STACK;
    t->guest_hi = t->guest_lo + guest_size;
    return true;  // the mapping is not freed: a thread cannot unmap the stack it exits on (few threads; fine for now)
}
#endif
DWORD ph_current_thread_id(void) {
    ph_teb *teb = ph_current_teb();
    return teb && teb->thread ? teb->thread->tid : 0;
}

void ph_for_each_teb(void (*fn)(ph_teb *, void *), void *arg) {
    pthread_mutex_lock(&thread_lock);
    for (ph_thread *t = threads; t; t = t->next)
        if (t->teb) fn(t->teb, arg);
    pthread_mutex_unlock(&thread_lock);
}

bool ph_stack_of(uint64_t addr, uint64_t *low, uint64_t *high) {
    bool found = false;
    pthread_mutex_lock(&thread_lock);
    for (ph_thread *t = threads; t; t = t->next)
        if (addr >= t->stack_lo && addr < t->stack_hi) {
            *low = t->stack_lo, *high = t->stack_hi;
            found = true;
            break;
        }
    pthread_mutex_unlock(&thread_lock);
    return found;
}

static void thread_close(ph_handle *h) {
    ph_thread *t = (ph_thread *)h;
    pthread_mutex_lock(&thread_lock);
    for (ph_thread **pp = &threads; *pp; pp = &(*pp)->next)
        if (*pp == t) { *pp = t->next; break; }
    pthread_mutex_unlock(&thread_lock);
    semaphore_destroy(mach_task_self(), t->ack);
    semaphore_destroy(mach_task_self(), t->resume);
    free(t->description);
    free(t);
}

static ph_thread *thread_new(void) {
    ph_thread *t = calloc(1, sizeof *t);
    t->h.kind = H_THREAD;
    t->h.close = thread_close;
    semaphore_create(mach_task_self(), &t->ack, SYNC_POLICY_FIFO, 0);
    semaphore_create(mach_task_self(), &t->resume, SYNC_POLICY_FIFO, 0);
    pthread_mutex_lock(&thread_lock);
    t->tid = next_tid;
    next_tid += 4;
    t->next = threads;
    threads = t;
    pthread_mutex_unlock(&thread_lock);
    return t;
}

// A thread pehost did not start (GameAssembly.dylib: the player's threads), on its first call into the DLL. The TEB's
// stack is the thread's native stack, which also holds its guest stack (lib.c).
ph_thread *ph_adopt_thread(void) {
    ph_thread *t = thread_new();
    t->h.refs = 1;  // the running thread's own reference (dropped by ph_foreign_thread_exit)
    t->start_gate = 1;
    t->foreign = true;
    t->pt = pthread_self();
    t->stack_hi = (uint64_t)pthread_get_stackaddr_np(t->pt);
    t->stack_lo = t->stack_hi - pthread_get_stacksize_np(t->pt);
    t->guest_lo = t->stack_lo, t->guest_hi = t->stack_hi;
    t->teb = ph_thread_attach(t);
    return t;
}

bool ph_thread_is_foreign(ph_thread *t) { return t->foreign; }
void ph_thread_native_stack(ph_thread *t, uint64_t *lo, uint64_t *hi) { *lo = t->stack_lo, *hi = t->stack_hi; }

ph_teb *ph_thread_teb(ph_thread *t) { return t->teb; }

// The thread's last act (lib.c): no more suspension; FLS callbacks; its TEB freed.
void ph_foreign_thread_exit(ph_thread *t) {
    __atomic_store_n(&t->finished, 1, __ATOMIC_RELEASE);
    pthread_mutex_lock(&thread_lock);
    t->teb = NULL;
    pthread_mutex_unlock(&thread_lock);
    ph_thread_detach();
    pthread_mutex_lock(&thread_lock);
    bool last = --t->h.refs == 0;
    pthread_mutex_unlock(&thread_lock);
    if (last) thread_close(&t->h);
}

static void thread_register_self(ph_thread *t) {
    t->pt = pthread_self();
    t->stack_hi = (uint64_t)pthread_get_stackaddr_np(t->pt);
    t->stack_lo = t->stack_hi - pthread_get_stacksize_np(t->pt);
#if PH_NATIVE
    if (t->guest_hi != t->stack_hi + (t->guest_hi - t->guest_lo)) ph_fatal("thread stack layout");
    t->stack_hi = t->guest_hi;
#endif
    t->teb = ph_thread_attach(t);
    ph_signal_stack();
}

// The process's first thread: x86_64 runs fn on the main thread; arm64 runs it on a new thread with the stack layout
// above (guest stack of guest_size) and waits for it.
static void *(*main_fn)(void *);
static void *main_thread_start(void *arg) {
    ph_thread *t = arg;
    thread_register_self(t);
    return main_fn(NULL);
}

void ph_run_main_thread(void *(*fn)(void *), size_t guest_size) {
    ph_thread *t = thread_new();
    t->h.refs = 1;  // never closed
    t->start_gate = 1;
    main_fn = fn;
#if PH_NATIVE
    pthread_attr_t attr;
    pthread_attr_init(&attr);
    if (!stack_attr(&attr, t, guest_size)) ph_fatal("cannot allocate the main thread's stacks");
    pthread_t pt;
    if (pthread_create(&pt, &attr, main_thread_start, t)) ph_fatal("cannot start the main thread");
    pthread_attr_destroy(&attr);
    pthread_join(pt, NULL);
#else
    (void)guest_size;
    main_thread_start(t);
#endif
}

static void *thread_main(void *arg) {
    ph_thread *t = arg;
    thread_register_self(t);
    while (!__atomic_load_n(&t->start_gate, __ATOMIC_ACQUIRE)) semaphore_wait(t->resume);
    ph_dll_notify(DLL_THREAD_ATTACH);
    t->exit_code = GCALL(t->start, t->param);
    ph_dll_notify(DLL_THREAD_DETACH);
    ph_thread_detach();
    t->teb = NULL;
    __atomic_store_n(&t->finished, 1, __ATOMIC_RELEASE);
    HANDLE self = NULL;
    (void)self;
    pthread_mutex_lock(&thread_lock);
    bool last = --t->h.refs == 0;
    pthread_mutex_unlock(&thread_lock);
    if (last) thread_close(&t->h);
    return NULL;
}

WIN("KERNEL32.dll", HANDLE, CreateThread, void *sa, SIZE_T stack, DWORD WINAPI (*start)(void *), void *param,
    DWORD flags, DWORD *tid) {
    (void)sa;
    ph_thread *t = thread_new();
    t->start = start;
    t->param = param;
    HANDLE h = ph_handle_new(&t->h);
    t->h.refs++;  // the running thread's own reference
    if (flags & CREATE_SUSPENDED) t->suspend_count = 1;
    else t->start_gate = 1;
    if (tid) *tid = t->tid;
    pthread_attr_t attr;
    pthread_attr_init(&attr);
    pthread_attr_setdetachstate(&attr, PTHREAD_CREATE_DETACHED);
    size_t size = stack < (1 << 20) ? (1 << 20) : (stack + 0xfff) & ~(size_t)0xfff;
#if PH_NATIVE
    int err = stack_attr(&attr, t, size) ? pthread_create(&t->pt, &attr, thread_main, t) : ENOMEM;
#else
    pthread_attr_setstacksize(&attr, size);
    int err = pthread_create(&t->pt, &attr, thread_main, t);
#endif
    pthread_attr_destroy(&attr);
    TRACE("CreateThread(start=%p, flags=0x%x) -> tid 0x%x", (void *)start, flags, t->tid);
    if (err) {
        ph_set_last_error(ERROR_NOT_ENOUGH_MEMORY);
        ph_handle_close(h);
        return NULL;
    }
    return h;
}

static ph_thread *current_thread(void) { return ph_current_teb()->thread; }

static ph_thread *thread_from(HANDLE h) {
    if (h == PSEUDO_THREAD) return current_thread();
    return (ph_thread *)ph_handle_get(h, H_THREAD);
}

WIN("KERNEL32.dll", HANDLE, GetCurrentThread, void) { return PSEUDO_THREAD; }
WIN("KERNEL32.dll", DWORD, GetCurrentThreadId, void) { return ph_current_thread_id(); }
WIN("KERNEL32.dll", HANDLE, GetCurrentProcess, void) { return PSEUDO_PROCESS; }
WIN("KERNEL32.dll", DWORD, GetCurrentProcessId, void) { return (DWORD)getpid(); }
WIN("KERNEL32.dll", BOOL, SetThreadPriority, HANDLE h, int priority) { (void)h, (void)priority; return TRUE; }
WIN("KERNEL32.dll", int, GetThreadPriority, HANDLE h) { (void)h; return 0; }

WIN("KERNEL32.dll", HRESULT, SetThreadDescription, HANDLE h, LPCWSTR name) {
    ph_thread *t = thread_from(h);
    if (!t) return E_FAIL;
    size_t n = ph_wcslen(name);
    WCHAR *copy = malloc((n + 1) * 2);
    memcpy(copy, name, (n + 1) * 2);
    free(t->description);
    t->description = copy;
    if (t == current_thread()) {
        char *u = ph_utf16_to_utf8(name, -1);
        pthread_setname_np(u);
        free(u);
    }
    return 0;
}

WIN("KERNEL32.dll", HRESULT, GetThreadDescription, HANDLE h, WCHAR **out) {
    ph_thread *t = thread_from(h);
    if (!t) return E_FAIL;
    size_t n = t->description ? ph_wcslen(t->description) : 0;
    *out = calloc(n + 1, 2);  // freed by LocalFree (free)
    if (n) memcpy(*out, t->description, n * 2);
    return 0;
}

WIN("KERNEL32.dll", BOOL, DuplicateHandle, HANDLE src_proc, HANDLE src, HANDLE dst_proc, HANDLE *dst, DWORD access,
    BOOL inherit, DWORD options) {
    (void)src_proc, (void)dst_proc, (void)access, (void)inherit;
    HANDLE out;
    if (src == PSEUDO_THREAD) {
        ph_thread *t = current_thread();
        out = ph_handle_new(&t->h);
    } else if (src == PSEUDO_PROCESS) {
        out = PSEUDO_PROCESS;
    } else {
        out = ph_handle_dup(src);
        if (!out) return FALSE;
        if (options & 1) ph_handle_close(src);  // DUPLICATE_CLOSE_SOURCE
    }
    if (dst) *dst = out;
    return TRUE;
}

WIN("KERNEL32.dll", BOOL, CloseHandle, HANDLE h) {
    if (h == PSEUDO_PROCESS || h == PSEUDO_THREAD) return TRUE;
    return ph_handle_close(h);
}

// ---- suspension ----------------------------------------------------------------------------------------------------
static __thread ph_thread *suspend_self;  // set before the signal is sent; read in the handler

static void on_suspend(int sig, siginfo_t *si, void *uctx) {
    (void)sig, (void)si;
    ph_teb *teb = ph_current_teb();
    ph_thread *t = teb ? teb->thread : NULL;
    if (!t) return;
    memset(t->ctx, 0, sizeof t->ctx);
#if PH_NATIVE
    // The guest registers as last synced to cpu_t, and Rsp = this handler's host sp: the signal frame (all host
    // registers) and every host frame lie between it and the guest stack above (see the top of this file).
    (void)uctx;
    extern cpu_t *ph_cpu_self(void);
    cpu_t *c = ph_cpu_self();
    volatile uint64_t here = 0;
    uint64_t regs[16];
    memcpy(regs, c->r, sizeof regs);
    regs[4] = (uint64_t)&here & ~15ull;
    memcpy(t->ctx + 0x78, regs, sizeof regs);
    memcpy(t->ctx + 0xf8, &c->rip, 8);
    memcpy(t->ctx + 0x1a0, c->x, 16 * 16);
#else
    ucontext_t *uc = uctx;
    _STRUCT_X86_THREAD_STATE64 *ss = &uc->uc_mcontext->__ss;
    uint64_t regs[16] = {ss->__rax, ss->__rcx, ss->__rdx, ss->__rbx, ss->__rsp, ss->__rbp, ss->__rsi, ss->__rdi,
                         ss->__r8,  ss->__r9,  ss->__r10, ss->__r11, ss->__r12, ss->__r13, ss->__r14, ss->__r15};
    memcpy(t->ctx + 0x78, regs, sizeof regs);
    memcpy(t->ctx + 0xf8, &ss->__rip, 8);
    uint32_t eflags = (uint32_t)ss->__rflags;
    memcpy(t->ctx + 0x44, &eflags, 4);
    memcpy(t->ctx + 0x100, &uc->uc_mcontext->__fs, 512);  // FXSAVE area: XMM registers at +0xa0 -> CONTEXT 0x1a0
    memcpy(t->ctx + 0x34, &uc->uc_mcontext->__fs.__fpu_mxcsr, 4);
#endif
    semaphore_signal(t->ack);
    semaphore_wait(t->resume);
}

void ph_threads_install_signals(void) {
    struct sigaction sa;
    memset(&sa, 0, sizeof sa);
    sa.sa_sigaction = on_suspend;
    sa.sa_flags = SA_SIGINFO | SA_RESTART;
    sigfillset(&sa.sa_mask);
    sigaction(SUSPEND_SIGNAL, &sa, NULL);
}

WIN("KERNEL32.dll", DWORD, SuspendThread, HANDLE h) {
    ph_thread *t = thread_from(h);
    if (!t) return (DWORD)-1;
    if (t == current_thread()) ph_fatal("SuspendThread on the current thread is not supported");
    pthread_mutex_lock(&thread_lock);
    int prev = t->suspend_count++;
    pthread_mutex_unlock(&thread_lock);
    if (prev == 0 && t->start_gate && !t->finished) {
        int err = pthread_kill(t->pt, SUSPEND_SIGNAL);
        if (err) ph_log("SuspendThread: pthread_kill failed: %s", strerror(err));
        else semaphore_wait(t->ack);
    }
    (void)suspend_self;
    return (DWORD)prev;
}

WIN("KERNEL32.dll", DWORD, ResumeThread, HANDLE h) {
    ph_thread *t = thread_from(h);
    if (!t) return (DWORD)-1;
    pthread_mutex_lock(&thread_lock);
    int prev = t->suspend_count;
    if (prev > 0) t->suspend_count--;
    pthread_mutex_unlock(&thread_lock);
    if (prev == 1) {
        if (!t->start_gate) {
            __atomic_store_n(&t->start_gate, 1, __ATOMIC_RELEASE);
            semaphore_signal(t->resume);
        } else if (!t->finished) semaphore_signal(t->resume);
    }
    return (DWORD)prev;
}

WIN("KERNEL32.dll", BOOL, GetThreadContext, HANDLE h, uint8_t *ctx) {
    ph_thread *t = thread_from(h);
    if (!t) return FALSE;
    if (t == current_thread()) ph_fatal("GetThreadContext on the current thread is not supported");
    if (!t->suspend_count) { ph_set_last_error(ERROR_INVALID_PARAMETER); return FALSE; }
    DWORD flags;
    memcpy(&flags, ctx + 0x30, 4);
    memcpy(ctx + 0x34, t->ctx + 0x34, 0x4d0 - 0x34);
    memcpy(ctx + 0x30, &flags, 4);
    return TRUE;
}

#if PH_NATIVE
#include "bridges/k32_thread.inc"  // generated by tools/gen_bridges.py
#endif
