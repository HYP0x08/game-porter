// Mixed-mode runtime for lifted code on the Rosetta bench (M1).
//
// The lifted C (lift/lift.py) runs inside pehost next to the original machine code. PEHOST_LIFT picks which lifted
// functions run: their entries in the mapped DLL are patched with a jump to an entry stub, so native callers enter the
// lifted body. Lifted code calls native code (imports, functions left native) through a trampoline, and anything the
// lifter does not cover falls back to the original code at that instruction. Guest stacks are the real thread stacks;
// lifted C runs on a separate host ("shadow") stack per thread.
//
//   PEHOST_LIFT=all | none | N-M (function indexes) | 0xVA,0xVA,...   which lifted functions run (default none)
//   PEHOST_LIFT_EXCLUDE=0xVA,...   keep these native
//   PEHOST_LIFT_REPORT=1           print coverage at exit
#include "pehost.h"
#include "lift_rt.h"

#if defined(__x86_64__)
#include <cpuid.h>
#endif
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <unistd.h>

#if PH_X86  // arm64 runs lifted code only: native.c

#define TEB_CPU 0x1f00  // cpu_t pointer, in TEB space the real TEB does not use
#define SHADOW_SIZE (16u << 20)

// The generated table (lifted_table.c; weak fallbacks in lift_weak.c so pehost links without lifted code).
extern const uint32_t lift_nfuncs;
extern const uint32_t lift_entry_rva[];
extern const lift_fn lift_entry_fn[];
extern const uint8_t lift_entry_patch[];
extern const uint32_t lift_nsites;
extern const uint32_t lift_site_rva[];
extern const char *const lift_site_why[];

static bool enabled;
uint64_t lift_image_base;
extern void lift_enter(void), ph_native_return(void);
_Noreturn extern void lift_resume(cpu_t *c, uint64_t target);
extern void WINAPI ph_RtlCaptureContext(void);

// ---- per-thread state ----------------------------------------------------------------------------------------------
void lift_thread_attach(ph_teb *teb) {
    if (!enabled) return;
    cpu_t *c = calloc(1, sizeof *c);
    uint8_t *shadow = mmap(NULL, SHADOW_SIZE, PROT_READ | PROT_WRITE, MAP_PRIVATE | MAP_ANON, -1, 0);
    if (shadow == MAP_FAILED) ph_fatal("lift: cannot allocate a shadow stack");
    c->shadow_base = c->shadow_sp = (uint64_t)shadow + SHADOW_SIZE - 64;
    c->teb = (uint64_t)teb->raw;
    c->rflags = 0x202;
    c->mxcsr = 0x1f80;
    memcpy(teb->raw + TEB_CPU, &c, sizeof c);
}

static cpu_t *cpu_self(void) {
    ph_teb *teb = ph_current_teb();
    cpu_t *c;
    memcpy(&c, teb->raw + TEB_CPU, sizeof c);
    return c;
}

static void reset_shadow(cpu_t *c) {
    c->shadow_sp = c->ncalls ? c->calls[c->ncalls - 1].shadow_sp : c->shadow_base;
}

// Native calls whose frames are gone once the guest stack is back at rsp (an exception unwound past them, or lifted
// code gave up and continued natively).
static void drop_calls_below(cpu_t *c, uint64_t rsp) {
    while (c->ncalls && c->calls[c->ncalls - 1].guest_rsp < rsp) c->ncalls--;
    reset_shadow(c);
}

// except.c: a context is about to be restored with this rsp.
void lift_on_restore(uint64_t rsp) {
    if (enabled) drop_calls_below(cpu_self(), rsp);
}

// except.c: the unwinder met ph_native_return at this stack slot; the guest return address it replaced, or 0.
uint64_t lift_translate_return(uint64_t pc, uint64_t slot) {
    if (!enabled || pc != (uint64_t)ph_native_return) return 0;
    cpu_t *c = cpu_self();
    for (uint64_t i = c->ncalls; i-- > 0;)
        if (c->calls[i].guest_rsp == slot) return c->calls[i].ret;
    return 0;
}

// ---- dispatch ------------------------------------------------------------------------------------------------------
static int64_t find(uint64_t va) {
    uint64_t rva = va - lift_image_base;
    if (rva >= ph_game.size) return -1;
    int64_t lo = 0, hi = (int64_t)lift_nfuncs - 1;
    while (lo <= hi) {
        int64_t mid = (lo + hi) / 2;
        if (lift_entry_rva[mid] == rva) return mid;
        if (lift_entry_rva[mid] < rva) lo = mid + 1;
        else hi = mid - 1;
    }
    return -1;
}

// RtlCaptureContext from lifted code: capture the guest state as the caller sees it after the call returns.
static void capture_context(cpu_t *c) {
    uint8_t *ctx = (uint8_t *)c->r[1];
    uint64_t ret = R64(c->r[4]);
    memset(ctx + 0x30, 0, 0x4d0 - 0x30);
    *(uint32_t *)(ctx + 0x30) = 0x10000f;
    *(uint32_t *)(ctx + 0x34) = c->mxcsr;
    *(uint16_t *)(ctx + 0x38) = 0x33;
    *(uint16_t *)(ctx + 0x42) = 0x2b;
    *(uint32_t *)(ctx + 0x44) = 0x202;
    for (int i = 0; i < 16; i++) memcpy(ctx + 0x78 + 8 * i, &c->r[i], 8);
    uint64_t rsp = c->r[4] + 8;
    memcpy(ctx + 0x78 + 8 * 4, &rsp, 8);
    memcpy(ctx + 0xf8, &ret, 8);
    *(uint32_t *)(ctx + 0x100 + 0x18) = c->mxcsr;  // FltSave.MxCsr
    memcpy(ctx + 0x1a0, c->x, sizeof c->x);
    c->r[4] = rsp;
    c->rip = ret;
}

// Calls to DLL code that has no lifted function (an entry the lifter did not discover): the arm64 build cannot run them.
#define MAX_MISSES 64
static struct { uint64_t va, n; } misses[MAX_MISSES];

void lift_call(cpu_t *c, uint64_t target) {
    int64_t k = find(target);
    if (k >= 0 && lift_on[k]) {
        lift_entry_fn[k](c);
        return;
    }
    if (target == (uint64_t)ph_RtlCaptureContext) {
        capture_context(c);
        return;
    }
    if (k < 0 && ph_in_image(&ph_game, target)) {
        int i;
        for (i = 0; i < MAX_MISSES && misses[i].va && misses[i].va != target; i++) {}
        if (i < MAX_MISSES) misses[i].va = target, misses[i].n++;
    }
    lift_call_native(c, target);
}

void lift_tail(cpu_t *c, uint64_t target) { lift_call(c, target); }

// CPUID as lifted code sees it: the host's answer with every feature past SSE3 removed, so the C runtime and baselib
// pick their SSE2 code paths (the lifter covers SSE2, and the arm64 build reports the same CPU).
uint64_t lift_cpuid(cpu_t *c, uint32_t leaf, uint32_t sub) {
    unsigned a, b, cx, d;
    __cpuid_count(leaf, sub, a, b, cx, d);
    if (leaf == 1) {
        cx &= 1u << 0 | 1u << 13 | 1u << 23;  // SSE3, CMPXCHG16B, POPCNT
        d &= ~(1u << 28);                      // no HTT topology games
    } else if (leaf == 7) {
        a = b = cx = d = 0;
    } else if (leaf == 0x80000001) {
        cx &= 1u << 0;                         // LAHF/SAHF only (no LZCNT/ABM)
    } else if (leaf == 0xd) {
        a = b = cx = d = 0;                    // no XSAVE state components
    }
    c->r[1] = cx;
    c->r[2] = d;
    return a | (uint64_t)b << 32;
}

// ---- leaving lifted code -------------------------------------------------------------------------------------------
#define MAX_EXITS 64
static struct { uint64_t va, n; } exits[MAX_EXITS];
static uint64_t exits_other;

_Noreturn void lift_jump_native(cpu_t *c, uint64_t target) {
    int i;
    for (i = 0; i < MAX_EXITS && exits[i].va && exits[i].va != target; i++) {}
    if (i < MAX_EXITS) exits[i].va = target, exits[i].n++;
    else exits_other++;
    drop_calls_below(c, c->r[4]);
    lift_resume(c, target);
}

// ---- assembly ------------------------------------------------------------------------------------------------------
// cpu_t offsets: r[i] 8*i, x[i] 0x80+16*i, rip 0x180, rflags 0x188, mxcsr 0x190, shadow_sp 0x1a0, shadow_base 0x1a8,
// ncalls 0x1b0, calls 0x1b8 (24 bytes each: guest_rsp, ret, shadow_sp).
_Static_assert(offsetof(cpu_t, x) == 0x80, "cpu_t layout");
_Static_assert(offsetof(cpu_t, rip) == 0x180, "cpu_t layout");
_Static_assert(offsetof(cpu_t, shadow_sp) == 0x1a0, "cpu_t layout");
_Static_assert(offsetof(cpu_t, calls) == 0x1b8, "cpu_t layout");

#define SAVE_GUEST(B)                                                                                          \
    "  mov [" B "+0x00], rax\n  mov [" B "+0x08], rcx\n  mov [" B "+0x10], rdx\n  mov [" B "+0x18], rbx\n"      \
    "  mov [" B "+0x20], rsp\n  mov [" B "+0x28], rbp\n  mov [" B "+0x30], rsi\n  mov [" B "+0x38], rdi\n"      \
    "  mov [" B "+0x40], r8\n  mov [" B "+0x48], r9\n  mov [" B "+0x60], r12\n  mov [" B "+0x68], r13\n"        \
    "  mov [" B "+0x70], r14\n  mov [" B "+0x78], r15\n"                                                       \
    "  movaps [" B "+0x80], xmm0\n  movaps [" B "+0x90], xmm1\n  movaps [" B "+0xa0], xmm2\n"                  \
    "  movaps [" B "+0xb0], xmm3\n  movaps [" B "+0xc0], xmm4\n  movaps [" B "+0xd0], xmm5\n"                  \
    "  movaps [" B "+0xe0], xmm6\n  movaps [" B "+0xf0], xmm7\n  movaps [" B "+0x100], xmm8\n"                 \
    "  movaps [" B "+0x110], xmm9\n  movaps [" B "+0x120], xmm10\n  movaps [" B "+0x130], xmm11\n"             \
    "  movaps [" B "+0x140], xmm12\n  movaps [" B "+0x150], xmm13\n  movaps [" B "+0x160], xmm14\n"            \
    "  movaps [" B "+0x170], xmm15\n  stmxcsr [" B "+0x190]\n"
// Loads everything but rsp, rdi (the base) and r10/r11.
#define LOAD_GUEST(B)                                                                                          \
    "  ldmxcsr [" B "+0x190]\n"                                                                               \
    "  movaps xmm0, [" B "+0x80]\n  movaps xmm1, [" B "+0x90]\n  movaps xmm2, [" B "+0xa0]\n"                  \
    "  movaps xmm3, [" B "+0xb0]\n  movaps xmm4, [" B "+0xc0]\n  movaps xmm5, [" B "+0xd0]\n"                  \
    "  movaps xmm6, [" B "+0xe0]\n  movaps xmm7, [" B "+0xf0]\n  movaps xmm8, [" B "+0x100]\n"                 \
    "  movaps xmm9, [" B "+0x110]\n  movaps xmm10, [" B "+0x120]\n  movaps xmm11, [" B "+0x130]\n"             \
    "  movaps xmm12, [" B "+0x140]\n  movaps xmm13, [" B "+0x150]\n  movaps xmm14, [" B "+0x160]\n"            \
    "  movaps xmm15, [" B "+0x170]\n"                                                                          \
    "  mov rax, [" B "+0x00]\n  mov rcx, [" B "+0x08]\n  mov rdx, [" B "+0x10]\n  mov rbx, [" B "+0x18]\n"      \
    "  mov rbp, [" B "+0x28]\n  mov rsi, [" B "+0x30]\n  mov r8, [" B "+0x40]\n  mov r9, [" B "+0x48]\n"        \
    "  mov r12, [" B "+0x60]\n  mov r13, [" B "+0x68]\n  mov r14, [" B "+0x70]\n  mov r15, [" B "+0x78]\n"

__asm__(".intel_syntax noprefix\n"
        // Native code entered a patched function: r11 = its lifted body.
        ".globl _lift_enter\n"
        "_lift_enter:\n"
        "  mov r10, gs:[0x30]\n  mov r10, [r10+0x1f00]\n" SAVE_GUEST("r10")
        "  mov rsp, [r10+0x1a0]\n  and rsp, -16\n"
        "  mov rdi, r10\n"
        "  call r11\n"
        "  mov r10, gs:[0x30]\n  mov r10, [r10+0x1f00]\n" LOAD_GUEST("r10")
        "  mov rdi, [r10+0x38]\n  mov rsp, [r10+0x20]\n"
        "  jmp qword ptr [r10+0x180]\n"

        // lift_call_native(cpu_t *c = rdi, uint64_t target = rsi): the return address is already at [c->rsp].
        ".globl _lift_call_native\n"
        "_lift_call_native:\n"
        "  push rbp\n  mov rbp, rsp\n  push rbx\n  push r12\n  push r13\n  push r14\n  push r15\n  sub rsp, 8\n"
        "  mov rax, [rdi+0x1b0]\n  cmp rax, 512\n  jae 9f\n"
        "  imul rcx, rax, 24\n  lea rcx, [rdi+rcx+0x1b8]\n  inc rax\n  mov [rdi+0x1b0], rax\n"
        "  mov rdx, [rdi+0x20]\n  mov [rcx], rdx\n  mov r8, [rdx]\n  mov [rcx+8], r8\n  mov [rcx+16], rsp\n"
        "  lea r8, [rip+_ph_native_return]\n  mov [rdx], r8\n"
        "  mov [rdi+0x1a0], rsp\n"
        "  push qword ptr [rdi+0x188]\n  popfq\n"
        // Every register is guest state (r10/r11 too: a jump into a function body may need them), so the target goes
        // just below the guest rsp and a ret takes it.
        "  mov rax, [rdi+0x20]\n  mov [rax-8], rsi\n  lea rsp, [rax-8]\n" LOAD_GUEST("rdi")
        "  mov r10, [rdi+0x50]\n  mov r11, [rdi+0x58]\n  mov rdi, [rdi+0x38]\n"
        "  ret\n"
        "9:\n  lea rdi, [rip+L_too_deep]\n  xor eax, eax\n  call _ph_fatal\n"

        // The native callee returned.
        ".globl _ph_native_return\n"
        "_ph_native_return:\n"
        "  mov r10, gs:[0x30]\n  mov r10, [r10+0x1f00]\n" SAVE_GUEST("r10")
        "  mov rax, [r10+0x1b0]\n  dec rax\n  mov [r10+0x1b0], rax\n"
        "  imul rcx, rax, 24\n  lea rcx, [r10+rcx+0x1b8]\n"
        "  mov rdx, [rcx]\n  add rdx, 8\n  cmp rdx, [r10+0x20]\n  jne 8f\n"
        "  mov rdx, [rcx+8]\n  mov [r10+0x180], rdx\n"
        "  mov rsp, [rcx+16]\n"
        "  test rax, rax\n  jz 1f\n  mov rdx, [rcx-24+16]\n  jmp 2f\n1:\n  mov rdx, [r10+0x1a8]\n2:\n"
        "  mov [r10+0x1a0], rdx\n"
        "  add rsp, 8\n  pop r15\n  pop r14\n  pop r13\n  pop r12\n  pop rbx\n  pop rbp\n  ret\n"
        "8:\n  mov rsp, [r10+0x1a8]\n  and rsp, -16\n  lea rdi, [rip+L_bad_return]\n  xor eax, eax\n  call _ph_fatal\n"

        // lift_resume(cpu_t *c = rdi, uint64_t target = rsi): continue natively, flags from c->rflags.
        ".globl _lift_resume\n"
        "_lift_resume:\n"
        "  push qword ptr [rdi+0x188]\n  popfq\n"
        "  mov rax, [rdi+0x20]\n  mov [rax-8], rsi\n  lea rsp, [rax-8]\n" LOAD_GUEST("rdi")
        "  mov r10, [rdi+0x50]\n  mov r11, [rdi+0x58]\n  mov rdi, [rdi+0x38]\n"
        "  ret\n"
        "L_too_deep: .asciz \"lift: more than 512 nested native calls\"\n"
        "L_bad_return: .asciz \"lift: a native call returned to a stack slot that is not the innermost one\"\n"
        ".att_syntax\n");

// ---- setup ---------------------------------------------------------------------------------------------------------
static void parse_list(const char *spec, uint8_t value) {
    char *s = strdup(spec), *save = NULL;
    for (char *tok = strtok_r(s, ",", &save); tok; tok = strtok_r(NULL, ",", &save)) {
        if (!strcmp(tok, "all")) {
            memset(lift_on, value, lift_nfuncs);
        } else if (!strncmp(tok, "0x", 2)) {
            int64_t k = find(strtoull(tok, NULL, 16));
            if (k >= 0) lift_on[k] = value;
            else ph_log("lift: %s is not a lifted function entry", tok);
        } else if (strchr(tok, '-')) {
            uint64_t lo = strtoull(tok, NULL, 10), hi = strtoull(strchr(tok, '-') + 1, NULL, 10);
            for (uint64_t k = lo; k <= hi && k < lift_nfuncs; k++) lift_on[k] = value;
        }
    }
    free(s);
}

static void report(void) {
    uint64_t entered = 0, calls = 0;
    for (uint32_t k = 0; k < lift_nfuncs; k++)
        if (lift_counts[k]) entered++, calls += lift_counts[k];
    ph_log("lift: %llu lifted functions ran, %llu entries", (unsigned long long)entered, (unsigned long long)calls);
    for (int i = 0; i < MAX_MISSES && misses[i].va; i++) {
        char buf[256];
        ph_log("lift:   called unlifted DLL code %llu x at %s", (unsigned long long)misses[i].n,
               ph_symbolize(misses[i].va, buf, sizeof buf));
    }
    for (int i = 0; i < MAX_EXITS && exits[i].va; i++) {
        char buf[256];
        const char *why = "";
        int64_t lo = 0, hi = (int64_t)lift_nsites - 1;
        while (lo <= hi) {
            int64_t mid = (lo + hi) / 2;
            uint64_t rva = exits[i].va - lift_image_base;
            if (lift_site_rva[mid] == rva) { why = lift_site_why[mid]; break; }
            if (lift_site_rva[mid] < rva) lo = mid + 1;
            else hi = mid - 1;
        }
        ph_log("lift:   fell back %llu x at %s %s", (unsigned long long)exits[i].n,
               ph_symbolize(exits[i].va, buf, sizeof buf), why);
    }
}

// Patches the selected entries; called after the DLL is mapped, before any of its code runs.
void lift_init(void) {
    const char *spec = getenv("PEHOST_LIFT");
    if (!lift_nfuncs || !spec || !strcmp(spec, "none")) return;
    enabled = true;
    lift_image_base = (uint64_t)ph_game.base;
    parse_list(spec, 1);
    const char *excl = getenv("PEHOST_LIFT_EXCLUDE");
    if (excl) parse_list(excl, 0);
    // Entry stubs within rel32 reach of the image: mov r11, imm64; jmp [rip]; .quad lift_enter.
    uint64_t want = ((uint64_t)ph_game.base + ph_game.size + 0xffff) & ~0xffffull;
    size_t size = ((size_t)lift_nfuncs * 24 + 0xfff) & ~(size_t)0xfff;
    uint8_t *stubs = mmap((void *)want, size, PROT_READ | PROT_WRITE, MAP_PRIVATE | MAP_ANON, -1, 0);
    if (stubs == MAP_FAILED || (uint64_t)stubs - (uint64_t)ph_game.base > 0x7fff0000) ph_fatal("lift: cannot place entry stubs");
    if (mprotect((void *)ph_game.base, ph_game.size, PROT_READ | PROT_WRITE | PROT_EXEC))
        ph_fatal("lift: cannot unprotect the image");
    uint32_t patched = 0, on = 0;
    for (uint32_t k = 0; k < lift_nfuncs; k++) {
        if (!lift_on[k]) continue;
        on++;
        if (!lift_entry_patch[k]) continue;
        uint8_t *s = stubs + 24 * k;
        s[0] = 0x49, s[1] = 0xbb;
        uint64_t fn = (uint64_t)lift_entry_fn[k], enter = (uint64_t)lift_enter;
        memcpy(s + 2, &fn, 8);
        s[10] = 0xff, s[11] = 0x25;
        memset(s + 12, 0, 4);
        memcpy(s + 16, &enter, 8);
        uint8_t *e = ph_game.base + lift_entry_rva[k];
        int32_t rel = (int32_t)((int64_t)(uint64_t)s - (int64_t)((uint64_t)e + 5));
        e[0] = 0xe9;
        memcpy(e + 1, &rel, 4);
        patched++;
    }
    mprotect(stubs, size, PROT_READ | PROT_EXEC);
    // Restore section protections (pe.c maps code RX, data RW).
    for (int i = 0; i < ph_game.nsections; i++) {
        const ph_section *sec = &ph_game.sections[i];
        int prot = PROT_READ | (sec->characteristics & 0x20000000 ? PROT_EXEC : 0) |
                   (sec->characteristics & 0x80000000 ? PROT_WRITE : 0);
        mprotect(ph_game.base + sec->rva, (sec->vsize + 0xfff) & ~0xfffu, prot);
    }
    ph_log("lift: %u of %u functions lifted, %u entries patched", on, lift_nfuncs, patched);
    if (getenv("PEHOST_LIFT_REPORT")) atexit(report);
}

void lift_report(void) {
    if (enabled && getenv("PEHOST_LIFT_REPORT")) report();
}
#endif  // PH_X86
