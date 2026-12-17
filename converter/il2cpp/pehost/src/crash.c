// Crash reports and traps for unimplemented imports. Both print a .pdata backtrace named with the PDB symbol map.
#include "pehost.h"

#include <signal.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <sys/ucontext.h>
#include <unistd.h>

void ph_backtrace_ctx(const uint8_t *ctx);  // seh.c

// Windows CONTEXT with the integer registers set (Windows order: rax rcx rdx rbx rsp rbp rsi rdi r8..r15).
__attribute__((unused)) static void ctx_set(uint8_t *ctx, const uint64_t regs[16], uint64_t rip) {
    memset(ctx, 0, 0x4d0);
    memcpy(ctx + 0x78, regs, 16 * 8);
    memcpy(ctx + 0xf8, &rip, 8);
}

static bool looks_like_return(uint64_t a) {
    if (a < (uint64_t)ph_game.base + 7 || !ph_in_image(&ph_game, a)) return false;
    const uint8_t *p = (const uint8_t *)a;
    return p[-5] == 0xe8 || (p[-6] == 0xff && p[-5] == 0x15) || (p[-2] == 0xff && (p[-1] & 0x38) == 0x10) ||
           (p[-3] == 0xff && (p[-2] & 0x38) == 0x10) || (p[-7] == 0xff && (p[-6] & 0x38) == 0x10);
}

extern bool ph_stack_of(uint64_t addr, uint64_t *low, uint64_t *high);

void ph_print_backtrace(uint64_t rip, uint64_t rsp, uint64_t rbp) {
    (void)rip, (void)rbp;
    char buf[512];
    uint64_t lo, hi;
    if (!ph_stack_of(rsp, &lo, &hi)) return;  // only scan a known thread stack
    fprintf(stderr, "  stack scan from rsp=0x%llx (return addresses into the DLL):\n", (unsigned long long)rsp);
    const uint64_t *sp = (const uint64_t *)rsp;
    int limit = (int)((hi - rsp) / 8);
    for (int i = 0, found = 0; i < limit && i < 8192 && found < 24; i++)
        if (looks_like_return(sp[i]))
            fprintf(stderr, "    [rsp+0x%x] %s\n", i * 8, ph_symbolize(sp[i], buf, sizeof buf)), found++;
}

// ---- signals -------------------------------------------------------------------------------------------------------
#if PH_NATIVE
extern void ph_native_crash_report(void *uctx);  // native.c: host frames as lifted functions, guest registers
#endif

static void on_signal(int sig, siginfo_t *si, void *uctx) {
    static volatile int reporting;
    if (__atomic_exchange_n(&reporting, 1, __ATOMIC_SEQ_CST)) {
        fprintf(stderr, "[pehost] signal %d while writing a crash report; stopping\n", sig);
        _exit(128 + sig);
    }
#if PH_NATIVE
    fprintf(stderr, "\n[pehost] CRASH: signal %d (%s), fault address %p\n", sig, strsignal(sig), si->si_addr);
    ph_native_crash_report(uctx);
    fflush(stderr);
    _exit(128 + sig);
#else
    ucontext_t *uc = uctx;
    _STRUCT_X86_THREAD_STATE64 *ss = &uc->uc_mcontext->__ss;
    char buf[512];
    const uint8_t *ip = (const uint8_t *)ss->__rip;
    fprintf(stderr, "\n[pehost] CRASH: signal %d (%s), fault address %p\n", sig, strsignal(sig), si->si_addr);
    fprintf(stderr, "  rip %s\n", ph_symbolize(ss->__rip, buf, sizeof buf));
    if (ph_in_image(&ph_game, ss->__rip) && ip[0] == 0xcd && ip[1] == 0x29)
        fprintf(stderr, "  this is __fastfail(%llu) (Windows fail-fast)\n", (unsigned long long)ss->__rcx);
    fprintf(stderr,
            "  rax %016llx rbx %016llx rcx %016llx rdx %016llx\n  rsi %016llx rdi %016llx rbp %016llx rsp %016llx\n"
            "  r8  %016llx r9  %016llx r10 %016llx r11 %016llx\n  r12 %016llx r13 %016llx r14 %016llx r15 %016llx\n",
            ss->__rax, ss->__rbx, ss->__rcx, ss->__rdx, ss->__rsi, ss->__rdi, ss->__rbp, ss->__rsp, ss->__r8, ss->__r9,
            ss->__r10, ss->__r11, ss->__r12, ss->__r13, ss->__r14, ss->__r15);
    uint64_t regs[16] = {ss->__rax, ss->__rcx, ss->__rdx, ss->__rbx, ss->__rsp, ss->__rbp, ss->__rsi, ss->__rdi,
                         ss->__r8,  ss->__r9,  ss->__r10, ss->__r11, ss->__r12, ss->__r13, ss->__r14, ss->__r15};
    _Alignas(16) uint8_t ctx[0x4d0];
    ctx_set(ctx, regs, ss->__rip);
    ph_backtrace_ctx(ctx);
    ph_print_backtrace(ss->__rip, ss->__rsp, ss->__rbp);
    fflush(stderr);
    _exit(128 + sig);
#endif
}

void ph_signal_stack(void) {
    stack_t ss = {.ss_sp = malloc(256 * 1024), .ss_size = 256 * 1024, .ss_flags = 0};
    sigaltstack(&ss, NULL);
}

void ph_crash_install(void) {
    ph_signal_stack();
    struct sigaction sa;
    memset(&sa, 0, sizeof sa);
    sa.sa_sigaction = on_signal;
    sa.sa_flags = SA_SIGINFO | SA_ONSTACK | SA_NODEFER;
    int sigs[] = {SIGSEGV, SIGBUS, SIGILL, SIGFPE, SIGTRAP};
    for (size_t i = 0; i < sizeof sigs / sizeof *sigs; i++) sigaction(sigs[i], &sa, NULL);
}

// ---- traps for unimplemented imports -------------------------------------------------------------------------------
typedef struct { const char *dll, *name; int ordinal; } trap_info;
#define MAX_TRAPS 1024
static trap_info traps[MAX_TRAPS];
static int ntraps;
__attribute__((unused)) static uint8_t *trap_code;  // x86_64 trap stubs
static int traps_continue = -1;

static const char *trap_name(int index, char *what, size_t len) {
    trap_info *t = &traps[index];
    if (t->name) snprintf(what, len, "%s!%s", t->dll, t->name);
    else snprintf(what, len, "%s!#%d", t->dll, t->ordinal);
    if (traps_continue < 0) {
        const char *v = getenv("PEHOST_TRAPS");
        traps_continue = v && !strcmp(v, "continue");
    }
    return what;
}

#if PH_NATIVE
// arm64: a trap is the address of its traps[] entry; lifted code calling one ends up here (native.c).
extern void ph_native_backtrace(cpu_t *c);
bool ph_trap_call(cpu_t *c, uint64_t target) {
    if (target < (uint64_t)traps || target >= (uint64_t)(traps + ntraps)) return false;
    char buf[512], what[256];
    int index = (int)((target - (uint64_t)traps) / sizeof *traps);
    ph_log("UNIMPLEMENTED %s(0x%llx, 0x%llx, ...) called from %s", trap_name(index, what, sizeof what),
           (unsigned long long)c->r[1], (unsigned long long)c->r[2], ph_symbolize(R64(c->r[4]), buf, sizeof buf));
    if (!traps_continue) {
        ph_native_backtrace(c);
        fflush(stderr);
        _exit(3);
    }
    c->r[0] = 0;
    ph_gret(c);
    return true;
}

void *ph_make_trap(const char *dll, const char *name, int ordinal) {
    if (ntraps == MAX_TRAPS) ph_fatal("too many traps");
    traps[ntraps] = (trap_info){dll, name, ordinal};
    if (getenv("PEHOST_LIST_TRAPS")) {
        if (name) ph_log("trap: %s!%s", dll, name);
        else ph_log("trap: %s!#%d", dll, ordinal);
    }
    return &traps[ntraps++];
}
#else
// saved: rbx rbp rsi rdi r12 r13 r14 r15, then the guest's return address; the guest's rsp is &saved[9].
uint64_t WINAPI ph_trap_hit(uint64_t index, uint64_t a1, uint64_t a2, uint64_t *saved) {
    char buf[512], what[256];
    ph_log("UNIMPLEMENTED %s(0x%llx, 0x%llx, ...) called from %s", trap_name((int)index, what, sizeof what),
           (unsigned long long)a1, (unsigned long long)a2, ph_symbolize(saved[8], buf, sizeof buf));
    if (traps_continue) return 0;
    uint64_t regs[16] = {0, 0, 0, saved[0], (uint64_t)&saved[9], saved[1], saved[2], saved[3],
                         0, 0, 0, 0, saved[4], saved[5], saved[6], saved[7]};
    _Alignas(16) uint8_t ctx[0x4d0];
    ctx_set(ctx, regs, saved[8]);
    ph_backtrace_ctx(ctx);
    fflush(stderr);
    _exit(3);
}

// rax = trap index; rcx, rdx = the guest's first two arguments; [rsp] = the guest's return address.
__asm__(".intel_syntax noprefix\n"
        ".globl _ph_trap_entry\n"
        "_ph_trap_entry:\n"
        "  push r15\n  push r14\n  push r13\n  push r12\n  push rdi\n  push rsi\n  push rbp\n  push rbx\n"
        "  mov r9, rsp\n"
        "  mov r8, rdx\n"
        "  mov rdx, rcx\n"
        "  mov rcx, rax\n"
        "  sub rsp, 40\n"
        "  call _ph_trap_hit\n"
        "  add rsp, 40\n"
        "  pop rbx\n  pop rbp\n  pop rsi\n  pop rdi\n  pop r12\n  pop r13\n  pop r14\n  pop r15\n"
        "  ret\n"
        ".att_syntax\n");
extern void ph_trap_entry(void);

void *ph_make_trap(const char *dll, const char *name, int ordinal) {
    if (!trap_code) {
        trap_code = mmap(NULL, MAX_TRAPS * 32, PROT_READ | PROT_WRITE, MAP_PRIVATE | MAP_ANON, -1, 0);
        if (trap_code == MAP_FAILED) ph_fatal("cannot allocate trap stubs");
    }
    if (ntraps == MAX_TRAPS) ph_fatal("too many traps");
    mprotect(trap_code, MAX_TRAPS * 32, PROT_READ | PROT_WRITE);
    int i = ntraps++;
    traps[i] = (trap_info){dll, name, ordinal};
    uint8_t *p = trap_code + 32 * i;
    uint64_t idx = (uint64_t)i, entry = (uint64_t)ph_trap_entry;
    p[0] = 0x48, p[1] = 0xb8, memcpy(p + 2, &idx, 8);     // movabs rax, index
    p[10] = 0x49, p[11] = 0xbb, memcpy(p + 12, &entry, 8);  // movabs r11, ph_trap_entry
    p[20] = 0x41, p[21] = 0xff, p[22] = 0xe3;               // jmp r11
    mprotect(trap_code, MAX_TRAPS * 32, PROT_READ | PROT_EXEC);
    if (getenv("PEHOST_LIST_TRAPS")) {
        if (name) ph_log("trap: %s!%s", dll, name);
        else ph_log("trap: %s!#%d", dll, ordinal);
    }
    return p;
}
#endif  // PH_NATIVE
