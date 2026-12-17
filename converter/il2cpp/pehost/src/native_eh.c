// Windows exceptions for lifted code (arm64, Route 2A M3): RaiseException, RtlUnwindEx/RtlUnwind, RtlRestoreContext.
//
// The same dispatch as the bench's except.c (modeled on Wine), working on the guest state instead of machine
// registers. The context of a raise is the guest registers at the call (cpu_t). Frames are walked with the image's
// .pdata over the guest stack; the DLL's own language handlers (__CxxFrameHandler4, __C_specific_handler) run as
// lifted code through GCALL. pehost frames show up on the guest stack as PH_GUEST_RETURN: native.c records which guest
// frame lies beyond them. Restoring a context sets the guest registers and longjmps to the resume point of the lifted
// function that holds the target frame (LIFT_RESUME_POINT in lift_rt.h), which continues at the continuation address.
//
//   PEHOST_TRACE_EH=1   log each frame the dispatcher and unwinder visit
#include "pehost.h"

#if PH_NATIVE
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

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

extern const uint8_t *ph_lookup_function(uint64_t pc, uint64_t *image_base);
extern void *ph_virtual_unwind(uint32_t type, uint64_t base, uint64_t pc, const uint8_t *function, uint8_t *ctx,
                               void **handler_data, uint64_t *frame_ret, uint8_t *ptrs);
extern void ph_backtrace_ctx(const uint8_t *ctx);
extern cpu_t *ph_cpu_self(void);
extern uint64_t ph_guest_call_ex(uint64_t fn, int nargs, const uint64_t *args, const uint8_t *beyond);
extern const uint8_t *ph_guest_frame_beyond(uint64_t slot);
extern void ph_drop_guest_calls_below(uint64_t rsp);
_Noreturn extern void ph_native_stop(cpu_t *c, const char *fmt, ...) __attribute__((format(printf, 2, 3)));

static int eh_trace = -1;
#define EH_TRACE(...)                                                     \
    do {                                                                  \
        if (eh_trace < 0) eh_trace = getenv("PEHOST_TRACE_EH") != NULL; \
        if (eh_trace) ph_log(__VA_ARGS__);                                \
    } while (0)
static const char *sym(uint64_t pc) {
    static __thread char buf[4][256];
    static __thread int i;
    i = (i + 1) & 3;
    return ph_symbolize(pc, buf[i], sizeof buf[i]);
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

// The caller's context at a stand-in call: as if the stand-in had returned (Rip = return address).
static void capture(const cpu_t *c, uint8_t *ctx) {
    memset(ctx, 0, CTX_SIZE);
    W32(ctx + 0x30, 0x10000f);
    W32(ctx + 0x34, c->mxcsr);
    W16(ctx + 0x38, 0x33);
    W16(ctx + 0x42, 0x2b);
    W32(ctx + 0x44, 0x202);
    memcpy(ctx + 0x78, c->r, sizeof c->r);
    CTX_RSP(ctx) = c->r[4] + 8;
    CTX_RIP(ctx) = R64(c->r[4]);
    W32(ctx + 0x100 + 0x18, c->mxcsr);
    memcpy(ctx + 0x1a0, c->x, sizeof c->x);
}

// One frame up, filling the dispatcher context like Wine's virtual_unwind. False at the end of the guest's frames.
static bool unwind_frame(uint32_t type, DISPATCHER_CONTEXT *d, uint8_t *ctx) {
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
            CTX_RIP(ctx) = R64(CTX_RSP(ctx));
            CTX_RSP(ctx) += 8;
        }
        return true;
    }
    if (pc != PH_GUEST_RETURN) return false;
    // pehost frames: continue with the guest frame beyond them. Their pseudo-frame address is their own rsp, below
    // that frame's, so it never matches a DLL frame.
    const uint8_t *beyond = ph_guest_frame_beyond(CTX_RSP(ctx) - 8);
    if (!beyond) return false;
    d->FunctionEntry = NULL;
    d->EstablisherFrame = CTX_RSP(ctx);
    memcpy(ctx, beyond, CTX_SIZE);
    return true;
}

static bool frame_valid(uint64_t frame) {
    ph_teb *teb = ph_current_teb();
    uint64_t base, limit;
    memcpy(&base, teb->raw + 0x08, 8);
    memcpy(&limit, teb->raw + 0x10, 8);
    return !(frame & 7) && frame >= limit && frame <= base;
}

static DWORD call_handler(DISPATCHER_CONTEXT *d, EXCEPTION_RECORD *rec, uint64_t frame, uint8_t *ctx) {
    uint64_t args[4] = {(uint64_t)rec, frame, (uint64_t)ctx, (uint64_t)d};
    return (DWORD)ph_guest_call_ex((uint64_t)d->LanguageHandler, 4, args, NULL);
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
        DWORD r = call_handler(&d, rec, d.EstablisherFrame, orig);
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

// ---- restoring a context -------------------------------------------------------------------------------------------
// Continue the guest at ctx: the lifted function holding ctx's frame resumes (longjmp) and runs the code at Rip.
_Noreturn static void restore(cpu_t *c, const uint8_t *ctx) {
    uint64_t rsp = CTX_RSP(ctx);
    ph_drop_guest_calls_below(rsp);
    memcpy(c->r, ctx + 0x78, sizeof c->r);
    memcpy(c->x, ctx + 0x1a0, sizeof c->x);
    c->mxcsr = R32(ctx + 0x34);
    c->rip = CTX_RIP(ctx);
    lift_frame *f = c->frames;
    while (f && f->rsp < rsp) f = f->prev;
    if (!f) ph_native_stop(c, "exception: no lifted function to resume at %s (rsp 0x%llx)", sym(c->rip),
                           (unsigned long long)rsp);
    EH_TRACE("  resume at %s rsp 0x%llx (lifted frame entered at rsp 0x%llx)", sym(c->rip), (unsigned long long)rsp,
             (unsigned long long)f->rsp);
    c->frames = f;
    c->bridge_depth = f->bridge_depth;
    _longjmp(f->jb, 1);
}

// STATUS_UNWIND_CONSOLIDATE: run the callback (MSVC's CxxCallCatchBlock: the catch block) below the target frame; it
// returns where to continue. A throw inside it unwinds through the callback into the target frame.
static void consolidate(EXCEPTION_RECORD *rec, uint8_t *context) {
    EH_TRACE("  consolidate: callback %s establisher 0x%llx handler %s; target rsp 0x%llx", sym(rec->info[0]),
             (unsigned long long)rec->info[1], sym(rec->info[2]), (unsigned long long)CTX_RSP(context));
    cpu_t *c = ph_cpu_self();
    static const int nonvolatile[] = {3, 5, 6, 7, 12, 13, 14, 15};  // rbx rbp rsi rdi r12-r15, as the target has them
    for (size_t i = 0; i < sizeof nonvolatile / sizeof *nonvolatile; i++) c->r[nonvolatile[i]] = CTX_REG(context, nonvolatile[i]);
    uint64_t arg = (uint64_t)rec;
    CTX_RIP(context) = ph_guest_call_ex(rec->info[0], 1, &arg, context);
}

// ---- the stand-ins ---------------------------------------------------------------------------------------------------
static void raw_RaiseException(cpu_t *c) {
    DWORD code = (DWORD)c->r[1], flags = (DWORD)c->r[2], nargs = (DWORD)c->r[8];
    const uint64_t *args = (const uint64_t *)c->r[9];
    _Alignas(16) uint8_t ctx[CTX_SIZE];
    capture(c, ctx);
    EXCEPTION_RECORD rec = {code, flags & EH_NONCONTINUABLE, NULL, CTX_RIP(ctx), nargs > 15 ? 15 : nargs, {0}};
    for (DWORD i = 0; i < rec.nparams; i++) rec.info[i] = args[i];
    EH_TRACE("RaiseException(0x%08x) %s at %s object %p rsp 0x%llx", code, cxx_type_name(&rec) ? cxx_type_name(&rec) : "",
             sym(CTX_RIP(ctx)), (void *)rec.info[1], (unsigned long long)CTX_RSP(ctx));
    if (dispatch_exception(&rec, ctx)) {  // continue execution: return to the (possibly changed) context
        memcpy(c->r, ctx + 0x78, sizeof c->r);
        memcpy(c->x, ctx + 0x1a0, sizeof c->x);
        c->rip = CTX_RIP(ctx);
        return;
    }
    const char *type = cxx_type_name(&rec);
    fprintf(stderr, "\n[pehost] UNHANDLED EXCEPTION 0x%08x%s%s raised at %s\n", code, type ? " C++ " : "",
            type ? type : "", sym(CTX_RIP(ctx)));
    ph_backtrace_ctx(ctx);
    fflush(stderr);
    _exit(1);
}

// RtlUnwindEx(TargetFrame, TargetIp, ExceptionRecord, ReturnValue, ContextRecord, HistoryTable)
static void raw_RtlUnwindEx(cpu_t *c) {
    uint64_t end_frame = c->r[1], target_ip = c->r[2], retval = c->r[9];
    EXCEPTION_RECORD *rec = (EXCEPTION_RECORD *)c->r[8];
    _Alignas(16) uint8_t start[CTX_SIZE], context[CTX_SIZE], next[CTX_SIZE];
    capture(c, start);
    memcpy(context, start, CTX_SIZE);
    memcpy(next, start, CTX_SIZE);
    EXCEPTION_RECORD local;
    if (!rec) {
        memset(&local, 0, sizeof local);
        local.code = STATUS_UNWIND;
        local.address = CTX_RIP(start);
        rec = &local;
    }
    rec->flags |= EH_UNWINDING | (end_frame ? 0 : EH_EXIT_UNWIND);
    DISPATCHER_CONTEXT d = {0};
    d.EstablisherFrame = CTX_RSP(context);
    d.TargetIp = target_ip;
    d.ContextRecord = context;
    EH_TRACE("RtlUnwindEx(frame 0x%llx, target %s, code 0x%08x) from %s", (unsigned long long)end_frame, sym(target_ip),
             rec->code, sym(CTX_RIP(start)));
    for (;;) {
        if (!unwind_frame(2 /* UNW_FLAG_UHANDLER */, &d, next)) {
            ph_log("unwind: ran off the guest's frames looking for frame 0x%llx", (unsigned long long)end_frame);
            ph_backtrace_ctx(start);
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
            DWORD r = call_handler(&d, rec, d.EstablisherFrame, d.ContextRecord);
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
    if (rec->code == STATUS_UNWIND_CONSOLIDATE && rec->nparams >= 1) consolidate(rec, context);
    restore(c, context);
}

// RtlRestoreContext(ContextRecord, ExceptionRecord)
static void raw_RtlRestoreContext(cpu_t *c) {
    _Alignas(16) uint8_t context[CTX_SIZE];
    memcpy(context, (const uint8_t *)c->r[1], CTX_SIZE);
    EXCEPTION_RECORD *rec = (EXCEPTION_RECORD *)c->r[2];
    if (rec && rec->code == STATUS_UNWIND_CONSOLIDATE && rec->nparams >= 1) consolidate(rec, context);
    restore(c, context);
}

PH_REGISTER_RAW("KERNEL32.dll", "RaiseException", raw_RaiseException)
PH_REGISTER_RAW("KERNEL32.dll", "RtlUnwindEx", raw_RtlUnwindEx)
PH_REGISTER_RAW("KERNEL32.dll", "RtlUnwind", raw_RtlUnwindEx)  // same arguments, minus the last two
PH_REGISTER_RAW("KERNEL32.dll", "RtlRestoreContext", raw_RtlRestoreContext)
#endif  // PH_NATIVE
