// Windows x64 exception dispatch: RaiseException, RtlUnwindEx/RtlUnwind and RtlRestoreContext with unwind
// consolidation (how MSVC's C++ runtime runs catch blocks). Follows Wine's ntdll design. The DLL's own
// __CxxFrameHandler4 implements C++ semantics; this file only walks frames and calls handlers.
//
// pehost's Mac frames have no .pdata. Wherever control crosses from the DLL into Mac code and an unwind may later
// cross back (a raise, a consolidation callback), we record the DLL-side context; the unwinder substitutes it when it
// reaches a Mac frame below that point.
#include "pehost.h"

#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

#if PH_X86  // arm64: native.c (M2 has no exceptions yet)

#define CTX_REG(ctx, n) (*(uint64_t *)((ctx) + 0x78 + 8 * (n)))
#define CTX_RAX(ctx) CTX_REG(ctx, 0)
#define CTX_RSP(ctx) CTX_REG(ctx, 4)
#define CTX_RIP(ctx) (*(uint64_t *)((ctx) + 0xf8))
#define CTX_SIZE 0x4d0

#define EH_NONCONTINUABLE 0x01
#define EH_UNWINDING 0x02
#define EH_EXIT_UNWIND 0x04
#define EH_STACK_INVALID 0x08
#define EH_TARGET_UNWIND 0x20
#define EH_COLLIDED_UNWIND 0x40
#define STATUS_UNWIND 0xc0000027u
#define STATUS_UNWIND_CONSOLIDATE 0x80000029u
#define CXX_EXCEPTION 0xe06d7363u
enum { ExceptionContinueExecution, ExceptionContinueSearch, ExceptionNestedException, ExceptionCollidedUnwind };

typedef struct EXCEPTION_RECORD {
    DWORD code, flags;
    struct EXCEPTION_RECORD *record;
    uint64_t address;
    DWORD nparams;
    uint64_t info[15];
} EXCEPTION_RECORD;

typedef struct {
    uint64_t ControlPc, ImageBase;
    const uint8_t *FunctionEntry;
    uint64_t EstablisherFrame, TargetIp;
    uint8_t *ContextRecord;
    void *LanguageHandler, *HandlerData, *HistoryTable;
    DWORD ScopeIndex, Fill0;
} DISPATCHER_CONTEXT;

typedef DWORD WINAPI (*language_handler)(EXCEPTION_RECORD *, uint64_t, uint8_t *, DISPATCHER_CONTEXT *);

extern const uint8_t *ph_lookup_function(uint64_t pc, uint64_t *image_base);
extern void *ph_virtual_unwind(uint32_t type, uint64_t base, uint64_t pc, const uint8_t *function, uint8_t *ctx,
                               void **handler_data, uint64_t *frame_ret, uint8_t *ptrs);
extern void ph_backtrace_ctx(const uint8_t *ctx);
_Noreturn extern void WINAPI ph_restore_context(uint8_t *ctx);
extern uint64_t WINAPI ph_call_consolidate(uint8_t *ctx, void *callback, EXCEPTION_RECORD *rec);

// ---- substitutions for Mac frames ----------------------------------------------------------------------------------
typedef struct {
    uint64_t marker;  // Mac frames with rsp below this belong to this crossing
    _Alignas(16) uint8_t ctx[CTX_SIZE];
} crossing;
#define MAX_CROSSINGS 32
static __thread crossing crossings[MAX_CROSSINGS];
static __thread int ncrossings;

static void push_crossing(uint64_t marker, const uint8_t *ctx) {
    if (ncrossings == MAX_CROSSINGS) ph_fatal("exceptions nested too deeply");
    crossings[ncrossings].marker = marker;
    memcpy(crossings[ncrossings].ctx, ctx, CTX_SIZE);
    ncrossings++;
}

static void drop_crossings_below(uint64_t rsp) {
    while (ncrossings && crossings[ncrossings - 1].marker < rsp) ncrossings--;
}

static const crossing *crossing_for(uint64_t rsp) {
    for (int i = ncrossings - 1; i >= 0; i--)
        if (crossings[i].marker >= rsp) return &crossings[i];
    return NULL;
}

// One frame up, filling the dispatcher context like Wine's virtual_unwind. False at the end of the DLL's frames.
extern uint64_t lift_translate_return(uint64_t pc, uint64_t slot);
extern void lift_on_restore(uint64_t rsp);

static bool unwind_frame(uint32_t type, DISPATCHER_CONTEXT *d, uint8_t *ctx) {
    // Lifted code calls native code with a trampoline return address in the slot; the guest one is on record.
    uint64_t guest = lift_translate_return(CTX_RIP(ctx), CTX_RSP(ctx) - 8);
    if (guest) CTX_RIP(ctx) = guest;
    uint64_t pc = CTX_RIP(ctx);
    d->ImageBase = 0;
    d->ScopeIndex = 0;
    d->ControlPc = pc;
    d->LanguageHandler = NULL;
    d->HandlerData = NULL;
    if (ph_in_image(&ph_game, pc)) {
        d->FunctionEntry = ph_lookup_function(pc, &d->ImageBase);
        if (d->FunctionEntry) {
            d->LanguageHandler = ph_virtual_unwind(type, d->ImageBase, pc, d->FunctionEntry, ctx, &d->HandlerData,
                                                   &d->EstablisherFrame, NULL);
        } else {  // leaf function
            d->EstablisherFrame = CTX_RSP(ctx);
            CTX_RIP(ctx) = *(uint64_t *)CTX_RSP(ctx);
            CTX_RSP(ctx) += 8;
        }
        return true;
    }
    const crossing *c = crossing_for(CTX_RSP(ctx));
    if (!c) return false;
    // Skip pehost's own frames: continue at the DLL frame that entered them. Their pseudo-frame address is their own
    // rsp, below the DLL frame's, so it never matches a DLL frame (an unwind would stop one frame early).
    d->FunctionEntry = NULL;
    d->EstablisherFrame = CTX_RSP(ctx);
    memcpy(ctx, c->ctx, CTX_SIZE);
    return true;
}

static bool frame_valid(uint64_t frame) {
    ph_teb *teb = ph_current_teb();
    uint64_t base, limit;
    memcpy(&base, teb->raw + 0x08, 8);
    memcpy(&limit, teb->raw + 0x10, 8);
    return !(frame & 7) && frame >= limit && frame <= base;
}

static const char *cxx_type_name(const EXCEPTION_RECORD *rec) {
    if (rec->code != CXX_EXCEPTION || rec->nparams < 4) return NULL;
    uint64_t base = rec->info[3];
    const int32_t *throw_info = (const int32_t *)rec->info[2];
    if (!throw_info || !ph_in_image(&ph_game, base)) return NULL;
    const int32_t *types = (const int32_t *)(base + (uint32_t)throw_info[3]);
    if (types[0] < 1) return NULL;
    const int32_t *catchable = (const int32_t *)(base + (uint32_t)types[1]);
    return (const char *)(base + (uint32_t)catchable[1] + 16);  // TypeDescriptor name, e.g. ".?AVFoo@@"
}

// PH_DLL_CALLABLE thunks: DLL code calls a Mac function that may raise back through it.
void WINAPI ph_enter_mac(const uint8_t *ctx) { push_crossing(CTX_RSP(ctx), ctx); }
void WINAPI ph_leave_mac(void) { ncrossings--; }

// PEHOST_TRACE_EH=1 logs every frame the dispatcher and unwinder visit.
static int eh_trace = -1;
#define EH_TRACE(...)                                                 \
    do {                                                              \
        if (eh_trace < 0) eh_trace = getenv("PEHOST_TRACE_EH") != NULL; \
        if (eh_trace) ph_log(__VA_ARGS__);                            \
    } while (0)
static const char *sym(uint64_t pc) {
    static __thread char buf[4][256];
    static __thread int i;
    i = (i + 1) & 3;
    return ph_symbolize(pc, buf[i], sizeof buf[i]);
}

// ---- dispatch ------------------------------------------------------------------------------------------------------
static bool dispatch_exception(EXCEPTION_RECORD *rec, uint8_t *orig) {
    _Alignas(16) uint8_t ctx[CTX_SIZE];
    memcpy(ctx, orig, CTX_SIZE);
    DISPATCHER_CONTEXT d = {0};
    d.ContextRecord = ctx;
    for (;;) {
        if (!unwind_frame(1 /* UNW_FLAG_EHANDLER */, &d, ctx)) return false;
    unwind_done:
        if (!frame_valid(d.EstablisherFrame)) {
            ph_log("exception: invalid frame 0x%llx", (unsigned long long)d.EstablisherFrame);
            rec->flags |= EH_STACK_INVALID;
            return false;
        }
        EH_TRACE("  dispatch: pc %s frame 0x%llx handler %s", sym(d.ControlPc), (unsigned long long)d.EstablisherFrame,
                 d.LanguageHandler ? sym((uint64_t)d.LanguageHandler) : "-");
        if (!d.LanguageHandler) continue;
        TRACE("exception 0x%08x: handler %p for frame 0x%llx", rec->code, d.LanguageHandler,
              (unsigned long long)d.EstablisherFrame);
        DWORD r = ((language_handler)d.LanguageHandler)(rec, d.EstablisherFrame, orig, &d);
        switch (r) {
        case ExceptionContinueExecution:
            return !(rec->flags & EH_NONCONTINUABLE);
        case ExceptionContinueSearch:
            break;
        case ExceptionCollidedUnwind: {
            uint64_t frame;
            memcpy(ctx, d.ContextRecord, CTX_SIZE);
            d.ContextRecord = ctx;
            ph_virtual_unwind(0, d.ImageBase, d.ControlPc, d.FunctionEntry, ctx, NULL, &frame, NULL);
            goto unwind_done;
        }
        default:
            ph_log("exception: handler returned %u", r);
            break;
        }
    }
}

// Called from the RaiseException stub with the caller's context (Rip = return address in the DLL).
void WINAPI ph_raise(DWORD code, DWORD flags, DWORD nargs, const uint64_t *args, uint8_t *ctx) {
    EXCEPTION_RECORD rec = {code, flags & EH_NONCONTINUABLE, NULL, CTX_RIP(ctx), nargs > 15 ? 15 : nargs, {0}};
    for (DWORD i = 0; i < rec.nparams; i++) rec.info[i] = args[i];
    EH_TRACE("RaiseException(0x%08x) %s at %s object %p rsp 0x%llx", code, cxx_type_name(&rec) ? cxx_type_name(&rec) : "",
             sym(CTX_RIP(ctx)), (void *)rec.info[1], (unsigned long long)CTX_RSP(ctx));
    push_crossing(CTX_RSP(ctx), ctx);
    int depth = ncrossings;
    if (dispatch_exception(&rec, ctx)) {
        ncrossings = depth - 1;
        return;  // continue execution: the stub restores the (possibly changed) context
    }
    char buf[512];
    const char *type = cxx_type_name(&rec);
    fprintf(stderr, "\n[pehost] UNHANDLED EXCEPTION 0x%08x%s%s raised at %s\n", code, type ? " C++ " : "",
            type ? type : "", ph_symbolize(CTX_RIP(ctx), buf, sizeof buf));
    ph_backtrace_ctx(ctx);
    fflush(stderr);
    _exit(1);
}

// Called from the RtlUnwindEx stub with the caller's context.
_Noreturn void WINAPI ph_unwind(uint64_t end_frame, uint64_t target_ip, EXCEPTION_RECORD *rec, uint64_t retval,
                                uint8_t *ctx) {
    _Alignas(16) uint8_t context[CTX_SIZE], next[CTX_SIZE];
    memcpy(context, ctx, CTX_SIZE);
    memcpy(next, ctx, CTX_SIZE);
    EXCEPTION_RECORD local;
    if (!rec) {
        memset(&local, 0, sizeof local);
        local.code = STATUS_UNWIND;
        local.address = CTX_RIP(ctx);
        rec = &local;
    }
    rec->flags |= EH_UNWINDING | (end_frame ? 0 : EH_EXIT_UNWIND);
    DISPATCHER_CONTEXT d = {0};
    d.EstablisherFrame = CTX_RSP(context);
    d.TargetIp = target_ip;
    d.ContextRecord = context;
    EH_TRACE("RtlUnwindEx(frame 0x%llx, target %s, code 0x%08x) from %s", (unsigned long long)end_frame, sym(target_ip),
             rec->code, sym(CTX_RIP(ctx)));
    for (;;) {
        if (!unwind_frame(2 /* UNW_FLAG_UHANDLER */, &d, next)) {
            ph_log("unwind: ran off the DLL's frames looking for frame 0x%llx", (unsigned long long)end_frame);
            ph_backtrace_ctx(ctx);
            _exit(1);
        }
    unwind_done:
        if (!frame_valid(d.EstablisherFrame)) {
            ph_log("unwind: invalid frame 0x%llx", (unsigned long long)d.EstablisherFrame);
            _exit(1);
        }
        EH_TRACE("  unwind: pc %s frame 0x%llx handler %s", sym(d.ControlPc), (unsigned long long)d.EstablisherFrame,
                 d.LanguageHandler ? sym((uint64_t)d.LanguageHandler) : "-");
        if (d.LanguageHandler) {
            if (end_frame && d.EstablisherFrame > end_frame) {
                ph_log("unwind: passed the target frame 0x%llx", (unsigned long long)end_frame);
                _exit(1);
            }
            if (d.EstablisherFrame == end_frame) rec->flags |= EH_TARGET_UNWIND;
            DWORD r = ((language_handler)d.LanguageHandler)(rec, d.EstablisherFrame, d.ContextRecord, &d);
            if (r == ExceptionCollidedUnwind) {
                uint64_t frame;
                memcpy(context, d.ContextRecord, CTX_SIZE);
                memcpy(next, context, CTX_SIZE);
                d.ContextRecord = context;
                ph_virtual_unwind(0, d.ImageBase, d.ControlPc, d.FunctionEntry, next, NULL, &frame, NULL);
                rec->flags |= EH_COLLIDED_UNWIND;
                goto unwind_done;
            }
            rec->flags &= ~EH_COLLIDED_UNWIND;
        }
        if (d.EstablisherFrame == end_frame) break;
        memcpy(context, next, CTX_SIZE);
    }
    CTX_RAX(context) = retval;
    CTX_RIP(context) = target_ip;
    drop_crossings_below(CTX_RSP(context));
    lift_on_restore(CTX_RSP(context));
    if (rec->code == STATUS_UNWIND_CONSOLIDATE && rec->nparams >= 1) {
        // Run the callback (MSVC's __CxxCallCatchBlock: the catch block) here, below the target frame; it returns the
        // continuation address. A throw inside it unwinds through the callback into the target frame.
        EH_TRACE("  consolidate: callback %s establisher 0x%llx handler %s; target rsp 0x%llx", sym(rec->info[0]),
                 (unsigned long long)rec->info[1], sym(rec->info[2]), (unsigned long long)CTX_RSP(context));
        push_crossing((uint64_t)__builtin_frame_address(0), context);
        int depth = ncrossings;
        CTX_RIP(context) = ph_call_consolidate(context, (void *)rec->info[0], rec);
        ncrossings = depth - 1;
    }
    ph_restore_context(context);
}

// ---- assembly: stubs that capture the caller's context, context restore, consolidation call ------------------------

__asm__(".intel_syntax noprefix\n"
        ".globl _ph_RaiseException\n"
        "_ph_RaiseException:\n" PH_CAPTURE_CALLER_CONTEXT
        "  lea rax, [rsp+0x30]\n  mov [rsp+0x20], rax\n"
        "  call _ph_raise\n"
        "  lea rcx, [rsp+0x30]\n"
        "  call _ph_restore_context\n"
        ".globl _ph_RtlUnwindEx\n"
        "_ph_RtlUnwindEx:\n" PH_CAPTURE_CALLER_CONTEXT
        "  lea rax, [rsp+0x30]\n  mov [rsp+0x20], rax\n"
        "  call _ph_unwind\n"
        "  int3\n"
        // ph_restore_context(CONTEXT *rcx): load every register and jump to Rip with Rsp.
        ".globl _ph_restore_context\n"
        "_ph_restore_context:\n"
        "  fxrstor [rcx+0x100]\n  ldmxcsr [rcx+0x34]\n"
        "  mov rax, [rcx+0x78]\n  mov rdx, [rcx+0x88]\n  mov rbx, [rcx+0x90]\n  mov rbp, [rcx+0xa0]\n"
        "  mov rsi, [rcx+0xa8]\n  mov rdi, [rcx+0xb0]\n  mov r8, [rcx+0xb8]\n  mov r9, [rcx+0xc0]\n"
        "  mov r12, [rcx+0xd8]\n  mov r13, [rcx+0xe0]\n  mov r14, [rcx+0xe8]\n  mov r15, [rcx+0xf0]\n"
        "  mov r11, [rcx+0x98]\n  sub r11, 16\n"
        "  mov r10, [rcx+0xf8]\n  mov [r11+8], r10\n"
        "  mov r10, [rcx+0x80]\n  mov [r11], r10\n"
        "  mov r10, [rcx+0xc8]\n"
        "  mov rsp, r11\n"
        "  pop rcx\n"
        "  ret\n"
        // ph_call_consolidate(CONTEXT *rcx, callback rdx, EXCEPTION_RECORD *r8) -> new rip, on the current stack.
        ".globl _ph_call_consolidate\n"
        "_ph_call_consolidate:\n"
        "  push rbx\n  push rbp\n  push rsi\n  push rdi\n  push r12\n  push r13\n  push r14\n  push r15\n"
        "  sub rsp, 0x28\n"
        "  mov rbx, [rcx+0x90]\n  mov rbp, [rcx+0xa0]\n  mov rsi, [rcx+0xa8]\n  mov rdi, [rcx+0xb0]\n"
        "  mov r12, [rcx+0xd8]\n  mov r13, [rcx+0xe0]\n  mov r14, [rcx+0xe8]\n  mov r15, [rcx+0xf0]\n"
        "  mov rcx, r8\n"
        "  call rdx\n"
        "  add rsp, 0x28\n"
        "  pop r15\n  pop r14\n  pop r13\n  pop r12\n  pop rdi\n  pop rsi\n  pop rbp\n  pop rbx\n"
        "  ret\n"
        ".att_syntax\n");
extern void ph_RaiseException(void), ph_RtlUnwindEx(void);
PH_REGISTER_RAW("KERNEL32.dll", "RaiseException", ph_RaiseException)
PH_REGISTER_RAW("KERNEL32.dll", "RtlUnwindEx", ph_RtlUnwindEx)
PH_REGISTER_RAW("KERNEL32.dll", "RtlUnwind", ph_RtlUnwindEx)  // same arguments, minus the last two
PH_REGISTER_RAW("KERNEL32.dll", "RtlRestoreContext", ph_restore_context)
#endif  // PH_X86
