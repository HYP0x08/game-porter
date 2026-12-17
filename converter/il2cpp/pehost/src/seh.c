// Windows x64 unwinding from .pdata/.xdata: RtlLookupFunctionEntry, RtlVirtualUnwind, RtlCaptureContext, plus the
// backtraces in crash reports. Works on the real Windows CONTEXT layout (integer register n at 0x78 + 8n, in Windows
// order rax rcx rdx rbx rsp rbp rsi rdi r8..r15; rip at 0xf8; xmm n at 0x1a0 + 16n).
#include "pehost.h"

#include <stdio.h>
#include <string.h>

#define CTX_REG(ctx, n) (*(uint64_t *)((ctx) + 0x78 + 8 * (n)))
#define CTX_RSP(ctx) CTX_REG(ctx, 4)
#define CTX_RIP(ctx) (*(uint64_t *)((ctx) + 0xf8))
#define CTX_XMM(ctx, n) ((ctx) + 0x1a0 + 16 * (n))

enum { UWOP_PUSH_NONVOL, UWOP_ALLOC_LARGE, UWOP_ALLOC_SMALL, UWOP_SET_FPREG, UWOP_SAVE_NONVOL, UWOP_SAVE_NONVOL_FAR,
       UWOP_EPILOG, UWOP_SPARE, UWOP_SAVE_XMM128, UWOP_SAVE_XMM128_FAR, UWOP_PUSH_MACHFRAME };
#define UNW_FLAG_CHAININFO 4

static int opcode_slots(const uint8_t *op) {
    switch (op[1] & 0xf) {
    case UWOP_ALLOC_LARGE: return 2 + ((op[1] >> 4) != 0);
    case UWOP_SAVE_NONVOL: case UWOP_SAVE_XMM128: case UWOP_EPILOG: return 2;
    case UWOP_SAVE_NONVOL_FAR: case UWOP_SAVE_XMM128_FAR: return 3;
    default: return 1;
    }
}

const uint8_t *ph_lookup_function(uint64_t pc, uint64_t *image_base) {
    if (!ph_in_image(&ph_game, pc) || !ph_game.pdata_size) return NULL;
    uint64_t base = (uint64_t)ph_game.base;
    if (image_base) *image_base = base;
    uint32_t rva = (uint32_t)(pc - base);
    const uint8_t *table = ph_game.base + ph_game.pdata_rva;
    int lo = 0, hi = (int)(ph_game.pdata_size / 12) - 1;
    while (lo <= hi) {
        int mid = (lo + hi) / 2;
        const uint32_t *f = (const uint32_t *)(table + 12 * mid);
        if (rva < f[0]) hi = mid - 1;
        else if (rva >= f[1]) lo = mid + 1;
        else return (const uint8_t *)f;
    }
    return NULL;
}

static void set_reg(uint8_t *ctx, uint8_t *ptrs, int reg, uint64_t *at) {
    CTX_REG(ctx, reg) = *at;
    if (ptrs) ((uint64_t **)(ptrs + 0x80))[reg] = at;
}

static void set_xmm(uint8_t *ctx, uint8_t *ptrs, int reg, uint8_t *at) {
    memcpy(CTX_XMM(ctx, reg), at, 16);
    if (ptrs) ((uint8_t **)ptrs)[reg] = at;
}

// Epilog: [add rsp, imm | lea rsp, [reg+disp]] pop* (ret | jmp out of the function).
static bool is_inside_epilog(const uint8_t *pc, uint64_t base, const uint32_t *fn) {
    const uint8_t *p = pc;
    if ((p[0] & 0xf8) == 0x48) {
        if (p[1] == 0x83 && p[2] == 0xc4) p += 4;
        else if (p[1] == 0x81 && p[2] == 0xc4) p += 7;
        else if (p[1] == 0x8d && (p[2] & 0x38) == 0x20 && (p[2] & 0xc0) == 0x40) p += 4;
        else if (p[1] == 0x8d && (p[2] & 0x38) == 0x20 && (p[2] & 0xc0) == 0x80) p += 7;
    }
    for (;;) {
        if ((p[0] & 0xf8) == 0x58) { p += 1; continue; }
        if ((p[0] & 0xf8) == 0x40 && (p[1] & 0xf8) == 0x58) { p += 2; continue; }
        break;
    }
    if (p[0] == 0xc3 || (p[0] == 0xf3 && p[1] == 0xc3) || p[0] == 0xc2) return true;
    if (p[0] == 0xe9) {  // tail call: only if the target is outside this function
        int32_t rel;
        memcpy(&rel, p + 1, 4);
        uint64_t target = (uint64_t)(p + 5) + rel;
        return target < base + fn[0] || target >= base + fn[1];
    }
    if ((p[0] == 0xff && p[1] == 0x25) || (p[0] == 0x48 && p[1] == 0xff && p[2] == 0x25)) return true;
    return false;
}

static void interpret_epilog(const uint8_t *pc, uint8_t *ctx, uint8_t *ptrs) {
    const uint8_t *p = pc;
    if ((p[0] & 0xf8) == 0x48) {
        int rex_b = p[0] & 1;
        if (p[1] == 0x83 && p[2] == 0xc4) { CTX_RSP(ctx) += (int8_t)p[3]; p += 4; }
        else if (p[1] == 0x81 && p[2] == 0xc4) { int32_t v; memcpy(&v, p + 3, 4); CTX_RSP(ctx) += v; p += 7; }
        else if (p[1] == 0x8d && (p[2] & 0x38) == 0x20 && (p[2] & 0xc0) == 0x40) {
            CTX_RSP(ctx) = CTX_REG(ctx, (p[2] & 7) + 8 * rex_b) + (int8_t)p[3]; p += 4;
        } else if (p[1] == 0x8d && (p[2] & 0x38) == 0x20 && (p[2] & 0xc0) == 0x80) {
            int32_t v; memcpy(&v, p + 3, 4);
            CTX_RSP(ctx) = CTX_REG(ctx, (p[2] & 7) + 8 * rex_b) + v; p += 7;
        }
    }
    for (;;) {
        if ((p[0] & 0xf8) == 0x58) {
            set_reg(ctx, ptrs, p[0] & 7, (uint64_t *)CTX_RSP(ctx)); CTX_RSP(ctx) += 8; p += 1;
        } else if ((p[0] & 0xf8) == 0x40 && (p[1] & 0xf8) == 0x58) {
            set_reg(ctx, ptrs, (p[1] & 7) + 8 * (p[0] & 1), (uint64_t *)CTX_RSP(ctx)); CTX_RSP(ctx) += 8; p += 2;
        } else break;
    }
    CTX_RIP(ctx) = *(uint64_t *)CTX_RSP(ctx);
    CTX_RSP(ctx) += 8;
}

// Returns the language handler (or NULL), like RtlVirtualUnwind.
void *ph_virtual_unwind(uint32_t type, uint64_t base, uint64_t pc, const uint8_t *function, uint8_t *ctx,
                        void **handler_data, uint64_t *frame_ret, uint8_t *ptrs) {
    const uint32_t *fn = (const uint32_t *)function;
    const uint8_t *info = NULL;
    uint64_t frame = 0, prolog_offset = ~0ull;
    bool mach_frame = false;
    for (;;) {
        info = (const uint8_t *)base + fn[2];
        int count = info[2], frame_reg = info[3] & 0xf, frame_off = info[3] >> 4;
        const uint8_t *ops = info + 4;
        if (pc >= base + fn[0] && pc < base + fn[0] + info[1]) prolog_offset = pc - base - fn[0];
        else {
            prolog_offset = ~0ull;
            if (info == (const uint8_t *)base + ((const uint32_t *)function)[2] &&
                is_inside_epilog((const uint8_t *)pc, base, fn)) {
                if (frame_ret) *frame_ret = CTX_RSP(ctx);
                interpret_epilog((const uint8_t *)pc, ctx, ptrs);
                return NULL;
            }
        }
        frame = CTX_RSP(ctx);
        if (frame_reg) {
            bool fp_set = true;
            for (int i = 0; i < count; i += opcode_slots(ops + 2 * i))
                if ((ops[2 * i + 1] & 0xf) == UWOP_SET_FPREG && prolog_offset < ops[2 * i]) fp_set = false;
            if (fp_set) frame = CTX_REG(ctx, frame_reg) - (uint64_t)frame_off * 16;
        }
        if (frame_ret && fn == (const uint32_t *)function) *frame_ret = frame;
        for (int i = 0; i < count; i += opcode_slots(ops + 2 * i)) {
            const uint8_t *op = ops + 2 * i;
            if (prolog_offset < op[0]) continue;
            int code = op[1] & 0xf, opinfo = op[1] >> 4;
            uint16_t u16; uint32_t u32;
            switch (code) {
            case UWOP_PUSH_NONVOL: set_reg(ctx, ptrs, opinfo, (uint64_t *)CTX_RSP(ctx)); CTX_RSP(ctx) += 8; break;
            case UWOP_ALLOC_LARGE:
                if (opinfo) { memcpy(&u32, op + 2, 4); CTX_RSP(ctx) += u32; }
                else { memcpy(&u16, op + 2, 2); CTX_RSP(ctx) += (uint64_t)u16 * 8; }
                break;
            case UWOP_ALLOC_SMALL: CTX_RSP(ctx) += (uint64_t)(opinfo + 1) * 8; break;
            case UWOP_SET_FPREG: CTX_RSP(ctx) = frame; break;
            case UWOP_SAVE_NONVOL: memcpy(&u16, op + 2, 2); set_reg(ctx, ptrs, opinfo, (uint64_t *)(frame + u16 * 8ull)); break;
            case UWOP_SAVE_NONVOL_FAR: memcpy(&u32, op + 2, 4); set_reg(ctx, ptrs, opinfo, (uint64_t *)(frame + u32)); break;
            case UWOP_SAVE_XMM128: memcpy(&u16, op + 2, 2); set_xmm(ctx, ptrs, opinfo, (uint8_t *)(frame + u16 * 16ull)); break;
            case UWOP_SAVE_XMM128_FAR: memcpy(&u32, op + 2, 4); set_xmm(ctx, ptrs, opinfo, (uint8_t *)(frame + u32)); break;
            case UWOP_PUSH_MACHFRAME:
                if (opinfo) CTX_RSP(ctx) += 8;
                CTX_RIP(ctx) = *(uint64_t *)CTX_RSP(ctx);
                CTX_RSP(ctx) = *(uint64_t *)(CTX_RSP(ctx) + 24);
                mach_frame = true;
                break;
            case UWOP_EPILOG: break;
            default: ph_log("unwind: unknown opcode %d at rva 0x%x", code, fn[0]); break;
            }
        }
        if (!(info[0] >> 3 & UNW_FLAG_CHAININFO)) break;
        fn = (const uint32_t *)(ops + 2 * ((count + 1) & ~1));
    }
    if (!mach_frame) {
        CTX_RIP(ctx) = *(uint64_t *)CTX_RSP(ctx);
        CTX_RSP(ctx) += 8;
    }
    // The handler belongs to the primary (non-chained) unwind info.
    const uint8_t *primary = (const uint8_t *)base + ((const uint32_t *)function)[2];
    int flags = primary[0] >> 3;
    if (!(flags & type) || prolog_offset != ~0ull) return NULL;
    const uint8_t *hd = primary + 4 + 2 * ((primary[2] + 1) & ~1);
    uint32_t handler;
    memcpy(&handler, hd, 4);
    if (handler_data) *handler_data = (void *)(hd + 4);
    return (void *)(base + handler);
}

// One frame up. Leaf functions (no .pdata entry) just return.
bool ph_unwind_ctx(uint8_t *ctx) {
    uint64_t pc = CTX_RIP(ctx), base;
    if (!ph_in_image(&ph_game, pc)) return false;
    const uint8_t *fn = ph_lookup_function(pc, &base);
    uint64_t old_rsp = CTX_RSP(ctx);
    if (fn) ph_virtual_unwind(0, base, pc, fn, ctx, NULL, NULL, NULL);
    else { CTX_RIP(ctx) = *(uint64_t *)CTX_RSP(ctx); CTX_RSP(ctx) += 8; }
    return CTX_RSP(ctx) > old_rsp && CTX_RIP(ctx) != 0;
}

// ---- stand-ins -----------------------------------------------------------------------------------------------------
WIN("KERNEL32.dll", void *, RtlLookupFunctionEntry, uint64_t pc, uint64_t *image_base, void *history) {
    (void)history;
    return (void *)ph_lookup_function(pc, image_base);
}

WIN("KERNEL32.dll", void *, RtlVirtualUnwind, uint32_t type, uint64_t base, uint64_t pc, void *function,
    uint8_t *ctx, void **handler_data, uint64_t *frame, uint8_t *ptrs) {
    return ph_virtual_unwind(type, base, pc, function, ctx, handler_data, frame, ptrs);
}

WIN("KERNEL32.dll", void *, RtlPcToFileHeader, uint64_t pc, void **base) {
    *base = ph_in_image(&ph_game, pc) ? ph_game.base : NULL;
    return *base;
}

// RtlCaptureContext(CONTEXT*): the caller's registers; Rip = return address, Rsp = caller's rsp after return.
// (arm64: native.c, from the guest registers.)
#if PH_X86
__asm__(".intel_syntax noprefix\n"
        ".globl _ph_RtlCaptureContext\n"
        "_ph_RtlCaptureContext:\n"
        "  pushfq\n"
        "  mov [rcx+0x78], rax\n  mov [rcx+0x80], rcx\n  mov [rcx+0x88], rdx\n  mov [rcx+0x90], rbx\n"
        "  mov [rcx+0xa0], rbp\n  mov [rcx+0xa8], rsi\n  mov [rcx+0xb0], rdi\n"
        "  mov [rcx+0xb8], r8\n  mov [rcx+0xc0], r9\n  mov [rcx+0xc8], r10\n  mov [rcx+0xd0], r11\n"
        "  mov [rcx+0xd8], r12\n  mov [rcx+0xe0], r13\n  mov [rcx+0xe8], r14\n  mov [rcx+0xf0], r15\n"
        "  lea rax, [rsp+16]\n  mov [rcx+0x98], rax\n"
        "  mov rax, [rsp+8]\n  mov [rcx+0xf8], rax\n"
        "  pop rax\n  mov [rcx+0x44], eax\n"
        "  mov word ptr [rcx+0x38], 0x33\n  mov word ptr [rcx+0x42], 0x2b\n"
        "  mov dword ptr [rcx+0x30], 0x10000f\n"  // CONTEXT_AMD64 | CONTROL | INTEGER | SEGMENTS | FLOATING_POINT
        "  stmxcsr [rcx+0x34]\n"
        "  fxsave [rcx+0x100]\n"
        "  mov rax, [rcx+0x78]\n"
        "  ret\n"
        ".att_syntax\n");
extern void ph_RtlCaptureContext(void);
PH_REGISTER_RAW("KERNEL32.dll", "RtlCaptureContext", ph_RtlCaptureContext)
#endif

void ph_backtrace_ctx(const uint8_t *start_ctx) {
    uint8_t ctx[0x4d0];
    memcpy(ctx, start_ctx, sizeof ctx);
    char buf[512];
    fprintf(stderr, "  backtrace:\n");
    for (int n = 0; n < 48; n++) {
        fprintf(stderr, "    #%-2d %s\n", n, ph_symbolize(CTX_RIP(ctx), buf, sizeof buf));
        if (!ph_unwind_ctx(ctx)) break;
    }
}

#if PH_NATIVE
#include "bridges/seh.inc"  // generated by tools/gen_bridges.py
#endif
