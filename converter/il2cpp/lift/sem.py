"""x86-64 instruction semantics as C statements (see rt/lift_rt.h for the execution model).

Lifter(prog, fn, index_of).emit() returns the C source of one guest function. Anything not covered here becomes a
fallback: the function hands its state to the runtime, which continues in the original machine code (on the Rosetta
bench) or stops with a report (natively).
"""
from iced_x86 import (Code, ConditionCode, FlowControl, Formatter, FormatterSyntax, MemorySizeInfo, Mnemonic,
                      OpKind, Register, RegisterInfo)

import cfg

M = Mnemonic
_fmt = Formatter(FormatterSyntax.INTEL)
_fmt.hex_prefix = "0x"
_fmt.hex_suffix = ""

GPR = ["rax", "rcx", "rdx", "rbx", "rsp", "rbp", "rsi", "rdi"] + [f"r{i}" for i in range(8, 16)]
_REGNAME = {v: k for k, v in vars(Register).items() if not k.startswith("_")}
_CC = {v: k.lower() for k, v in vars(ConditionCode).items() if not k.startswith("_")}

# Register -> (kind, index, bits, high8)
_REG = {}
for _val, _name in _REGNAME.items():
    if _name in ("NONE", "RIP", "EIP"):
        continue
    if _name.startswith("XMM"):
        _REG[_val] = ("x", int(_name[3:]), 128, False)
        continue
    try:
        info = RegisterInfo(_val)
    except Exception:
        continue
    full = _REGNAME.get(info.full_register, "")
    if full.lower() in GPR:
        _REG[_val] = ("r", GPR.index(full.lower()), info.size * 8, _name in ("AH", "CH", "DH", "BH"))

IMM_KINDS = {OpKind.IMMEDIATE8, OpKind.IMMEDIATE16, OpKind.IMMEDIATE32, OpKind.IMMEDIATE64, OpKind.IMMEDIATE8TO16,
             OpKind.IMMEDIATE8TO32, OpKind.IMMEDIATE8TO64, OpKind.IMMEDIATE32TO64}
UTYPE = {8: "uint8_t", 16: "uint16_t", 32: "uint32_t", 64: "uint64_t"}
STYPE = {8: "int8_t", 16: "int16_t", 32: "int32_t", 64: "int64_t"}


def mask(n):
    return (1 << n) - 1


def hx(v):
    return f"0x{v & 0xFFFFFFFFFFFFFFFF:x}ull"


class Unsupported(Exception):
    pass


class Lifter:
    def __init__(self, prog, fn, index_of):
        self.prog = prog
        self.fn = fn
        self.index_of = index_of  # entry VA -> function index (lifted functions)
        self.out = []
        self.r_read, self.r_written = {4}, {4}  # rsp always
        self.x_read, self.x_written = set(), set()
        self.uses_mxcsr = False
        self.fp = None  # last flag producer in this block: (kind, bits)
        self.fallbacks = 0

    # ---- registers ----
    def reg(self, r):
        info = _REG.get(r)
        if info is None:
            raise Unsupported(f"register {_REGNAME.get(r, r)}")
        return info

    def rreg(self, r):
        kind, i, n, high = self.reg(r)
        if kind == "x":
            self.x_read.add(i)
            return f"x{i}"
        self.r_read.add(i)
        name = GPR[i]
        if high:
            return f"(uint8_t)({name} >> 8)"
        return name if n == 64 else f"({UTYPE[n]}){name}"

    def wreg(self, r, v):
        kind, i, n, high = self.reg(r)
        if kind == "x":
            self.x_written.add(i)
            return f"x{i} = {v};"
        self.r_written.add(i)
        name = GPR[i]
        if n == 64:
            return f"{name} = {v};"
        if n == 32:
            return f"{name} = (uint32_t)({v});"
        self.r_read.add(i)
        if high:
            return f"{name} = ({name} & ~0xff00ull) | ((uint64_t)(uint8_t)({v}) << 8);"
        return f"{name} = ({name} & ~{hx(mask(n))}) | ({UTYPE[n]})({v});"

    def x(self, r, write=False):
        kind, i, n, high = self.reg(r)
        if kind != "x":
            raise Unsupported("expected xmm")
        (self.x_written if write else self.x_read).add(i)
        return f"x{i}"

    # ---- memory operands ----
    def addr(self, ins):
        if ins.memory_segment == Register.FS:
            raise Unsupported("fs segment")
        if ins.is_ip_rel_memory_operand:
            a = self.va(ins.ip_rel_memory_address)
        else:
            parts = []
            narrow = False
            if ins.memory_base != Register.NONE:
                kind, i, n, _ = self.reg(ins.memory_base)
                narrow |= n == 32
                self.r_read.add(i)
                parts.append(GPR[i])
            if ins.memory_index != Register.NONE:
                kind, i, n, _ = self.reg(ins.memory_index)
                if kind != "r":
                    raise Unsupported("vsib")
                narrow |= n == 32
                self.r_read.add(i)
                s = ins.memory_index_scale
                parts.append(GPR[i] if s == 1 else f"{GPR[i]} * {s}")
            d = ins.memory_displacement & mask(64)
            if d or not parts:
                parts.append(hx(d))
            a = " + ".join(parts)
            a = f"(uint32_t)({a})" if narrow else f"({a})"
        if ins.memory_segment == Register.GS:
            a = f"(c->teb + {a})"
        return a

    def msize(self, ins):
        return MemorySizeInfo(ins.memory_size).size * 8

    def opsize(self, ins, i):
        k = ins.op_kind(i)
        if k == OpKind.REGISTER:
            return self.reg(ins.op_register(i))[2]
        if k == OpKind.MEMORY:
            return self.msize(ins)
        raise Unsupported("operand size")

    def rd(self, ins, i, n=None):
        """Operand i as a zero-extended unsigned value of n bits."""
        k = ins.op_kind(i)
        if k == OpKind.REGISTER:
            return self.rreg(ins.op_register(i))
        if k == OpKind.MEMORY:
            size = n or self.msize(ins)
            return f"R{self.shared(ins)}{size}({self.addr(ins)})"
        if k in IMM_KINDS:
            n = n or 64
            return hx(ins.immediate(i) & mask(n))
        raise Unsupported(f"operand kind {k}")

    def wr(self, ins, i, v, n=None):
        k = ins.op_kind(i)
        if k == OpKind.REGISTER:
            return self.wreg(ins.op_register(i), v)
        if k == OpKind.MEMORY:
            size = n or self.msize(ins)
            return f"W{self.shared(ins)}{size}({self.addr(ins)}, {v});"
        raise Unsupported("write operand")

    def shared(self, ins):
        """"H" for an integer access other threads may see (RH/WH: ordered like x86 under LIFT_TSO, see lift_rt.h);
        "" for the stack (rsp-based) and the TEB (gs:), which belong to this thread."""
        if ins.memory_segment == Register.GS or ins.memory_base in (Register.RSP, Register.ESP):
            return ""
        return "H"

    # ---- flags ----
    def cond(self, cc):
        name = _CC[cc]
        fp = self.fp
        if fp:
            kind, n = fp
            s, u = STYPE[n], UTYPE[n]
            if kind == "sub":
                fused = {"e": "fa == fb", "ne": "fa != fb", "b": "fa < fb", "ae": "fa >= fb", "be": "fa <= fb",
                         "a": "fa > fb", "l": f"({s})fa < ({s})fb", "ge": f"({s})fa >= ({s})fb",
                         "le": f"({s})fa <= ({s})fb", "g": f"({s})fa > ({s})fb", "s": f"({s})fr < 0",
                         "ns": f"({s})fr >= 0"}
                if name in fused:
                    return fused[name]
            elif kind == "logic":
                fused = {"e": f"({u})fr == 0", "ne": f"({u})fr != 0", "s": f"({s})fr < 0", "ns": f"({s})fr >= 0",
                         "l": f"({s})fr < 0", "ge": f"({s})fr >= 0", "le": f"({s})fr <= 0", "g": f"({s})fr > 0",
                         "be": f"({u})fr == 0", "a": f"({u})fr != 0", "b": "0", "ae": "1", "o": "0", "no": "1"}
                if name in fused:
                    return fused[name]
            elif kind == "result":
                fused = {"e": f"({u})fr == 0", "ne": f"({u})fr != 0", "s": f"({s})fr < 0", "ns": f"({s})fr >= 0"}
                if name in fused:
                    return fused[name]
            elif kind == "fcmp":
                fused = {"a": "fda > fdb", "ae": "fda >= fdb", "b": "!(fda >= fdb)", "be": "!(fda > fdb)",
                         "e": "!(fda < fdb || fda > fdb)", "ne": "(fda < fdb || fda > fdb)",
                         "p": "__builtin_isunordered(fda, fdb)", "np": "!__builtin_isunordered(fda, fdb)"}
                if name in fused:
                    return fused[name]
        return {"o": "of", "no": "!of", "b": "cf", "ae": "!cf", "e": "zf", "ne": "!zf", "be": "(cf || zf)",
                "a": "(!cf && !zf)", "s": "sf", "ns": "!sf", "p": "pf", "np": "!pf", "l": "(sf != of)",
                "ge": "(sf == of)", "le": "(zf || sf != of)", "g": "(!zf && sf == of)"}[name]

    def va(self, v):
        """A guest address as C: relative to the image base the runtime loaded the DLL at (IMG)."""
        d = v - self.prog.base
        return f"(IMG + 0x{d:x}ull)" if d >= 0 else f"(IMG - 0x{-d:x}ull)"

    # ---- control flow helpers ----
    def sync_out(self):
        return "SYNC_OUT();"

    def leave_to(self, target_expr, flags=True):
        """Statements that leave lifted code and continue natively at target_expr (never returns)."""
        self.fallbacks += 1
        f = " c->rflags = MAKE_RFLAGS();" if flags else ""
        return f"{{ SYNC_OUT();{f} lift_jump_native(c, {target_expr}); }}"

    def tail_to(self, target):
        """A jump to another function's entry: tail call."""
        k = self.index_of.get(target)
        if k is not None:
            return (f"{{ SYNC_OUT(); LEAVE(); if (lift_on[{k}]) {{ __attribute__((musttail)) return F_{target:x}(c); }} "
                    f"c->rflags = MAKE_RFLAGS(); lift_tail(c, {self.va(target)}); return; }}")
        return self.native_jump(self.va(target))

    def native_jump(self, target_expr):
        """Jump to code that is not lifted (or not known): a tail call when the stack is as it was at entry (the
        return address on top), else continue natively."""
        return (f"{{ SYNC_OUT(); c->rflags = MAKE_RFLAGS(); if (rsp == entry_rsp) {{ LEAVE(); lift_tail(c, {target_expr}); "
                f"return; }} lift_jump_native(c, {target_expr}); }}")

    def jump_to(self, target):
        if target in self.fn.insns:
            return f"goto L_{target:x};"
        if target in self.prog.entries:
            return self.tail_to(target)
        return self.native_jump(self.va(target))

    def call(self, ins, target_expr, direct=None):
        nxt = ins.next_ip
        lines = [f"t = {target_expr};"] if direct is None else []
        lines.append(f"rsp -= 8; W64(rsp, {self.va(nxt)});")
        lines.append("SYNC_OUT();")
        if direct is not None:
            k = self.index_of.get(direct)
            if k is not None:
                lines.append(f"if (lift_on[{k}]) F_{direct:x}(c); else lift_call_native(c, {self.va(direct)});")
            else:
                lines.append(f"lift_call(c, {self.va(direct)});")
        else:
            lines.append("lift_call(c, t);")
        lines.append(f"if (c->rip != {self.va(nxt)}) {{ lift_jump_native(c, c->rip); }}")
        lines.append("SYNC_IN();")
        self.fp = None
        return lines

    # ---- the function ----
    def emit(self):
        fn = self.fn
        addrs = sorted(fn.insns)
        leaders = set(fn.leaders)
        falls = {}
        for i, va in enumerate(addrs):
            ins = fn.insns[va]
            fc = ins.flow_control
            if fc in (FlowControl.NEXT, FlowControl.CALL, FlowControl.INDIRECT_CALL, FlowControl.CONDITIONAL_BRANCH):
                nxt = ins.next_ip
                falls[va] = nxt
                if nxt in fn.insns and (i + 1 == len(addrs) or addrs[i + 1] != nxt):
                    leaders.add(nxt)
        # Code below the entry (a shared tail the compiler placed earlier) is emitted first: start at the entry.
        body = [] if addrs[0] == fn.entry else [f"  goto L_{fn.entry:x};"]
        for i, va in enumerate(addrs):
            ins = fn.insns[va]
            if va in leaders:
                body.append(f"L_{va:x}:")
                self.fp = None
            body.append(f"  // {va:x} {_fmt.format(ins)}")
            try:
                stmts = self.insn(ins)
            except Unsupported as e:
                stmts = [f"/* {e} */ " + self.leave_to(self.va(va))]
                self.fp = None
            body.extend("  " + s for s in stmts)
            nxt = falls.get(va)
            if nxt is not None:
                if nxt in fn.insns:
                    if i + 1 == len(addrs) or addrs[i + 1] != nxt:
                        body.append(f"  goto L_{nxt:x};")
                elif nxt in self.prog.entries:
                    body.append("  " + self.tail_to(nxt))
                else:
                    body.append("  " + self.leave_to(self.va(nxt)))
        return self.wrap(body)

    def wrap(self, body):
        fn = self.fn
        name = f"F_{fn.entry:x}"
        k = self.index_of[fn.entry]
        used = sorted(self.r_read | self.r_written)
        xused = sorted(self.x_read | self.x_written)
        load = " ".join(f"uint64_t {GPR[i]} = c->r[{i}];" for i in used)
        xload = " ".join(f"xmm_t x{i} = c->x[{i}];" for i in xused)
        sync_out = " ".join(f"c->r[{i}] = {GPR[i]};" for i in sorted(self.r_written)) + " " + \
            " ".join(f"c->x[{i}] = x{i};" for i in sorted(self.x_written))
        sync_in = " ".join(f"{GPR[i]} = c->r[{i}];" for i in sorted(self.r_read)) + " " + \
            " ".join(f"x{i} = c->x[{i}];" for i in sorted(self.x_read))
        head = [f"void {name}(cpu_t *restrict c) {{",
                f"#define SYNC_OUT() do {{ {sync_out} }} while (0)",
                f"#define SYNC_IN() do {{ {sync_in} }} while (0)",
                f"  lift_counts[{k}]++;",
                "  const uint64_t entry_rsp = c->r[4], IMG = lift_image_base; (void)entry_rsp; (void)IMG;",
                f"  {load}", f"  {xload}" if xload else "",
                "  bool cf = 0, zf = 0, sf = 0, of = 0, pf = 0; uint64_t fa = 0, fb = 0, fr = 0, t = 0, u = 0;",
                "  double fda = 0, fdb = 0; (void)cf; (void)zf; (void)sf; (void)of; (void)pf; (void)fa; (void)fb;",
                "  (void)fr; (void)t; (void)u; (void)fda; (void)fdb;"]
        if self.prog.catches(fn.entry):  # may be resumed after an exception (arm64)
            head += ["#define LEAVE() LIFT_LEAVE_FRAME()", "  LIFT_RESUME_POINT()"]
        else:
            head += ["#define LEAVE() ((void)0)"]
        tail = ["#undef SYNC_OUT", "#undef SYNC_IN", "#undef LEAVE", "}"]
        return "\n".join(h for h in head if h) + "\n" + "\n".join(body) + "\n" + "\n".join(tail) + "\n"

    # ---- instructions ----
    def insn(self, ins):
        m = ins.mnemonic
        h = HANDLERS.get(m)
        if h is None:
            raise Unsupported(f"no semantics for {_fmt.format(ins).split()[0]}")
        if ins.has_lock_prefix and m not in LOCKABLE:
            raise Unsupported("lock prefix")
        if (ins.has_rep_prefix or ins.has_repne_prefix) and not ins.is_string_instruction and \
                m not in (M.RET, M.CALL, M.JMP) and not _is_jcc(m):
            pass  # rep/bnd prefixes on non-string instructions are hints
        return h(self, ins)


def _is_jcc(m):
    return m in JCC


JCC = {M.JO, M.JNO, M.JB, M.JAE, M.JE, M.JNE, M.JBE, M.JA, M.JS, M.JNS, M.JP, M.JNP, M.JL, M.JGE, M.JLE, M.JG}
SETCC = {M.SETO, M.SETNO, M.SETB, M.SETAE, M.SETE, M.SETNE, M.SETBE, M.SETA, M.SETS, M.SETNS, M.SETP, M.SETNP,
         M.SETL, M.SETGE, M.SETLE, M.SETG}
CMOVCC = {M.CMOVO, M.CMOVNO, M.CMOVB, M.CMOVAE, M.CMOVE, M.CMOVNE, M.CMOVBE, M.CMOVA, M.CMOVS, M.CMOVNS, M.CMOVP,
          M.CMOVNP, M.CMOVL, M.CMOVGE, M.CMOVLE, M.CMOVG}
LOCKABLE = {M.ADD, M.SUB, M.AND, M.OR, M.XOR, M.INC, M.DEC, M.XADD, M.CMPXCHG, M.CMPXCHG16B, M.XCHG, M.BTS, M.BTR,
            M.NEG, M.NOT}
HANDLERS = {}


def handles(*mnems):
    def deco(f):
        for m in mnems:
            HANDLERS[m] = f
        return f
    return deco


# ---- data movement ----
@handles(M.MOV)
def _mov(L, ins):
    n = L.opsize(ins, 0)
    return [L.wr(ins, 0, L.rd(ins, 1, n), n)]


@handles(M.MOVZX)
def _movzx(L, ins):
    return [L.wr(ins, 0, L.rd(ins, 1))]


@handles(M.MOVSX, M.MOVSXD)
def _movsx(L, ins):
    src_n = L.opsize(ins, 1)
    return [L.wr(ins, 0, f"(uint64_t)(int64_t)({STYPE[src_n]}){L.rd(ins, 1)}")]


@handles(M.LEA)
def _lea(L, ins):
    a = L.addr(ins)
    return [L.wreg(ins.op0_register, a)]


@handles(M.PUSH)
def _push(L, ins):
    v = L.rd(ins, 0, 64) if ins.op0_kind != OpKind.REGISTER else L.rreg(ins.op0_register)
    if L.opsize(ins, 0) != 64 if ins.op0_kind not in IMM_KINDS else False:
        raise Unsupported("push16")
    return [f"t = {v}; rsp -= 8; W64(rsp, t);"]


@handles(M.POP)
def _pop(L, ins):
    if ins.op0_kind == OpKind.REGISTER:
        if L.reg(ins.op0_register)[2] != 64:
            raise Unsupported("pop16")
        if ins.op0_register == Register.RSP:
            return ["rsp = R64(rsp);"]
        return [f"t = R64(rsp); rsp += 8; {L.wreg(ins.op0_register, 't')}"]
    return [f"t = R64(rsp); rsp += 8; {L.wr(ins, 0, 't', 64)}"]


@handles(M.XCHG)
def _xchg(L, ins):
    n = L.opsize(ins, 0)
    if ins.op0_kind == OpKind.MEMORY or ins.op1_kind == OpKind.MEMORY:
        mi, ri = (0, 1) if ins.op0_kind == OpKind.MEMORY else (1, 0)
        a = L.addr(ins)
        r = ins.op_register(ri)
        return [f"t = __atomic_exchange_n(({UTYPE[n]} *)(uintptr_t){a}, ({UTYPE[n]}){L.rreg(r)}, __ATOMIC_SEQ_CST);",
                L.wreg(r, "t")]
    a, b = ins.op0_register, ins.op1_register
    return [f"t = {L.rreg(a)}; u = {L.rreg(b)};", L.wreg(a, "u"), L.wreg(b, "t")]


@handles(M.CDQE)
def _cdqe(L, ins):
    return [L.wreg(Register.RAX, "(uint64_t)(int64_t)(int32_t)rax")]


@handles(M.CWDE)
def _cwde(L, ins):
    return [L.wreg(Register.EAX, "(uint32_t)(int32_t)(int16_t)rax")]


@handles(M.CBW)
def _cbw(L, ins):
    return [L.wreg(Register.AX, "(uint16_t)(int16_t)(int8_t)rax")]


@handles(M.CDQ)
def _cdq(L, ins):
    L.r_read.add(0)
    return [L.wreg(Register.EDX, "(uint32_t)((int32_t)rax >> 31)")]


@handles(M.CQO)
def _cqo(L, ins):
    L.r_read.add(0)
    return [L.wreg(Register.RDX, "(uint64_t)((int64_t)rax >> 63)")]


@handles(M.CWD)
def _cwd(L, ins):
    L.r_read.add(0)
    return [L.wreg(Register.DX, "(uint16_t)((int16_t)rax >> 15)")]


@handles(M.BSWAP)
def _bswap(L, ins):
    n = L.opsize(ins, 0)
    if n == 32:
        return [L.wr(ins, 0, f"__builtin_bswap32({L.rd(ins, 0)})")]
    return [L.wr(ins, 0, f"__builtin_bswap64({L.rd(ins, 0)})")]


@handles(M.NOP, M.PAUSE, M.PREFETCHW, M.PREFETCHNTA, M.PREFETCHT0, M.PREFETCHT1, M.PREFETCHT2, M.ENDBR64)
def _nop(L, ins):
    return []


@handles(M.MFENCE, M.LFENCE, M.SFENCE)
def _fence(L, ins):
    return ["__atomic_thread_fence(__ATOMIC_SEQ_CST);"]


# ---- arithmetic ----
def _arith(L, ins, op, kind):
    n = L.opsize(ins, 0)
    a, b = L.rd(ins, 0, n), L.rd(ins, 1, n)
    u = UTYPE[n]
    lines = [f"fa = {a}; fb = {b};"]
    if ins.has_lock_prefix:
        fetch = {"+": "add", "-": "sub", "&": "and", "|": "or", "^": "xor"}[op]
        lines = [f"fb = {b};", f"fa = __atomic_fetch_{fetch}(({u} *)(uintptr_t){L.addr(ins)}, ({u})fb, __ATOMIC_SEQ_CST);",
                 f"fr = ({u})(fa {op} fb);"]
    else:
        lines.append(f"fr = ({u})(fa {op} fb);")
    if kind == "add":
        lines.append(f"FLAGS_ADD({n}, fa, fb, fr);")
    elif kind == "sub":
        lines.append(f"FLAGS_SUB({n}, fa, fb, fr);")
    else:
        lines.append(f"FLAGS_LOGIC({n}, fr);")
    if ins.mnemonic not in (M.CMP, M.TEST) and not ins.has_lock_prefix:
        # xor r, r: the common zeroing idiom
        lines.append(L.wr(ins, 0, "fr", n))
    L.fp = (kind, n)
    return lines


@handles(M.ADD)
def _add(L, ins):
    return _arith(L, ins, "+", "add")


@handles(M.SUB, M.CMP)
def _sub(L, ins):
    return _arith(L, ins, "-", "sub")


@handles(M.AND, M.TEST)
def _and(L, ins):
    return _arith(L, ins, "&", "logic")


@handles(M.OR)
def _or(L, ins):
    return _arith(L, ins, "|", "logic")


@handles(M.XOR)
def _xor(L, ins):
    if ins.op0_kind == OpKind.REGISTER and ins.op1_kind == OpKind.REGISTER and ins.op0_register == ins.op1_register:
        n = L.opsize(ins, 0)
        L.fp = ("logic", n)
        L.reg(ins.op0_register)
        return ["fr = 0; FLAGS_LOGIC(64, fr);", L.wreg(ins.op0_register, "0")]
    return _arith(L, ins, "^", "logic")


@handles(M.ADC, M.SBB)
def _adc(L, ins):
    n = L.opsize(ins, 0)
    u = UTYPE[n]
    a, b = L.rd(ins, 0, n), L.rd(ins, 1, n)
    if ins.mnemonic == M.ADC:
        lines = [f"fa = {a}; fb = {b}; t = cf; fr = ({u})(fa + fb + t);",
                 f"cf = t ? ({u})fr <= ({u})fa : ({u})fr < ({u})fa; of = SIGN({n}, (fa ^ fr) & (fb ^ fr));"]
    else:
        lines = [f"fa = {a}; fb = {b}; t = cf; fr = ({u})(fa - fb - t);",
                 f"cf = t ? ({u})fa <= ({u})fb : ({u})fa < ({u})fb; of = SIGN({n}, (fa ^ fb) & (fa ^ fr));"]
    lines.append(f"FLAGS_RESULT({n}, fr);")
    lines.append(L.wr(ins, 0, "fr", n))
    L.fp = ("result", n)
    return lines


@handles(M.INC, M.DEC)
def _incdec(L, ins):
    n = L.opsize(ins, 0)
    u = UTYPE[n]
    op = "+" if ins.mnemonic == M.INC else "-"
    sign = hx(1 << (n - 1))
    if ins.has_lock_prefix:
        fetch = "add" if op == "+" else "sub"
        lines = [f"fa = __atomic_fetch_{fetch}(({u} *)(uintptr_t){L.addr(ins)}, 1, __ATOMIC_SEQ_CST);",
                 f"fr = ({u})(fa {op} 1);"]
    else:
        lines = [f"fa = {L.rd(ins, 0, n)}; fr = ({u})(fa {op} 1);"]
    of = f"fr == {sign}" if op == "+" else f"fa == {sign}"
    lines.append(f"of = {of}; FLAGS_RESULT({n}, fr);")
    if not ins.has_lock_prefix:
        lines.append(L.wr(ins, 0, "fr", n))
    L.fp = ("result", n)
    return lines


@handles(M.NEG)
def _neg(L, ins):
    n = L.opsize(ins, 0)
    u = UTYPE[n]
    if ins.has_lock_prefix:
        raise Unsupported("lock neg")
    L.fp = ("result", n)
    return [f"fa = 0; fb = {L.rd(ins, 0, n)}; fr = ({u})(0 - fb); FLAGS_SUB({n}, fa, fb, fr);", L.wr(ins, 0, "fr", n)]


@handles(M.NOT)
def _not(L, ins):
    n = L.opsize(ins, 0)
    if ins.has_lock_prefix:
        raise Unsupported("lock not")
    return [L.wr(ins, 0, f"~{L.rd(ins, 0, n)}", n)]


def _shift_count(L, ins, n):
    if ins.op_count < 2:
        return "1", True
    k = ins.op1_kind
    if k in IMM_KINDS:
        cnt = ins.immediate(1) & (63 if n == 64 else 31)
        return str(cnt), cnt != 0
    return f"({L.rreg(ins.op1_register)} & {63 if n == 64 else 31})", None


@handles(M.SHL, M.SAL, M.SHR, M.SAR, M.ROL, M.ROR)
def _shift(L, ins):
    n = L.opsize(ins, 0)
    u, s = UTYPE[n], STYPE[n]
    cnt, nonzero = _shift_count(L, ins, n)
    if nonzero is False:
        return []
    m = ins.mnemonic
    a = L.rd(ins, 0, n)
    lines = [f"fa = {a}; t = {cnt};"]
    if m in (M.SHL, M.SAL):
        core = [f"fr = ({u})(fa << t); cf = (fa >> ({n} - t)) & 1; of = SIGN({n}, fr) ^ cf; FLAGS_RESULT({n}, fr);"]
        kind = "result"
    elif m == M.SHR:
        core = [f"fr = ({u})(fa >> t); cf = (fa >> (t - 1)) & 1; of = SIGN({n}, fa); FLAGS_RESULT({n}, fr);"]
        kind = "result"
    elif m == M.SAR:
        core = [f"fr = ({u})(({s})fa >> t); cf = (({s})fa >> (t - 1)) & 1; of = 0; FLAGS_RESULT({n}, fr);"]
        kind = "result"
    elif m == M.ROL:
        core = [f"t &= {n - 1}; fr = t ? ({u})((fa << t) | (fa >> ({n} - t))) : fa; cf = fr & 1; "
                f"of = SIGN({n}, fr) ^ cf;"]
        kind = None
    else:
        core = [f"t &= {n - 1}; fr = t ? ({u})((fa >> t) | (fa << ({n} - t))) : fa; cf = SIGN({n}, fr); "
                f"of = SIGN({n}, fr) ^ SIGN({n}, fr << 1);"]
        kind = None
    if nonzero is None:
        lines.append("if (t) { " + " ".join(core) + " " + L.wr(ins, 0, "fr", n) + " }")
        L.fp = None
    else:
        lines += core
        lines.append(L.wr(ins, 0, "fr", n))
        L.fp = (kind, n) if kind else None
    return lines


@handles(M.RCL, M.RCR)
def _rcx(L, ins):
    """Rotate through CF: an (n+1)-bit rotate of CF:dest by the masked count modulo n+1 (8/16-bit: % 9, % 17)."""
    n = L.opsize(ins, 0)
    u = UTYPE[n]
    cnt, nonzero = _shift_count(L, ins, n)
    zx = n == 32 and ins.op0_kind == OpKind.REGISTER  # written (upper half cleared) even when the count is 0
    if nonzero is False:
        return [L.wr(ins, 0, L.rd(ins, 0, n), n)] if zx else []
    a = L.rd(ins, 0, n)
    w = "((unsigned __int128)1 << {}) - 1".format(n + 1)
    mod = f" t %= {n + 1};" if n < 32 else ""
    if ins.mnemonic == M.RCL:
        rot = f"X = (X << t | X >> ({n + 1} - t)) & ({w});"
        of = f"of = SIGN({n}, fr) ^ cf;"
    else:
        rot = f"X = (X >> t | X << ({n + 1} - t)) & ({w});"
        of = f"of = SIGN({n}, fr) ^ SIGN({n}, fr << 1);"
    # t % (n+1) == 0 rotates by n+1: X is unchanged (no shift reaches 128 bits), so dest and CF stay as they were.
    core = (f"{{{mod} unsigned __int128 X = (unsigned __int128)cf << {n} | fa; {rot} fr = ({u})X; "
            f"cf = (bool)((X >> {n}) & 1); }} {of}")
    write = L.wr(ins, 0, "fr", n)
    L.fp = None
    if nonzero:
        return [f"fa = {a}; t = {cnt};", core, write]
    if zx:
        return [f"fa = {a}; t = {cnt}; fr = fa;", f"if (t) {{ {core} }}", write]
    return [f"fa = {a}; t = {cnt};", f"if (t) {{ {core} {write} }}"]


@handles(M.SHLX, M.SHRX, M.SARX)
def _shiftx(L, ins):
    n = L.opsize(ins, 0)
    u, s = UTYPE[n], STYPE[n]
    a = L.rd(ins, 1, n)
    c_ = f"({L.rd(ins, 2, n)} & {n - 1})"
    e = {M.SHLX: f"({u})({a} << {c_})", M.SHRX: f"({u})({a} >> {c_})", M.SARX: f"({u})(({s}){a} >> {c_})"}
    return [L.wr(ins, 0, e[ins.mnemonic], n)]


@handles(M.IMUL)
def _imul(L, ins):
    if ins.op_count == 1:
        return _mul1(L, ins, signed=True)
    n = L.opsize(ins, 0)
    s = STYPE[n]
    a = L.rd(ins, 1, n) if ins.op_count == 3 else L.rd(ins, 0, n)
    b = L.rd(ins, 2, n) if ins.op_count == 3 else L.rd(ins, 1, n)
    wide = "__int128" if n == 64 else "int64_t"
    L.fp = None
    return [f"{{ {wide} p = ({wide})({s}){a} * ({wide})({s}){b}; fr = ({UTYPE[n]})p; "
            f"cf = of = p != ({wide})({s})fr; sf = SIGN({n}, fr); zf = ({UTYPE[n]})fr == 0; pf = PARITY(fr); }}",
            L.wr(ins, 0, "fr", n)]


def _mul1(L, ins, signed):
    n = L.opsize(ins, 0)
    src = L.rd(ins, 0, n)
    L.fp = None
    if n == 64:
        t = "__int128" if signed else "unsigned __int128"
        cast = "(int64_t)" if signed else ""
        L.r_read.update({0})
        return [f"{{ {t} p = ({t}){cast}rax * ({t}){cast}{src}; rax = (uint64_t)p; rdx = (uint64_t)(p >> 64); "
                f"cf = of = {'p != (__int128)(int64_t)rax' if signed else 'rdx != 0'}; }}"] + \
            [L.wreg(Register.RAX, "rax"), L.wreg(Register.RDX, "rdx")]
    if n == 32:
        t = "int64_t" if signed else "uint64_t"
        cast = "(int32_t)" if signed else "(uint32_t)"
        L.r_read.add(0)
        return [f"{{ {t} p = ({t}){cast}rax * ({t}){cast}{src}; t = (uint32_t)p; u = (uint32_t)((uint64_t)p >> 32); "
                f"cf = of = {'p != (int64_t)(int32_t)t' if signed else 'u != 0'}; }}",
                L.wreg(Register.EAX, "t"), L.wreg(Register.EDX, "u")]
    raise Unsupported("mul8/16")


@handles(M.MUL)
def _mul(L, ins):
    return _mul1(L, ins, signed=False)


@handles(M.DIV, M.IDIV)
def _div(L, ins):
    n = L.opsize(ins, 0)
    signed = ins.mnemonic == M.IDIV
    src = L.rd(ins, 0, n)
    L.r_read.update({0, 2})
    lines = [f"t = {src};", f"if (t == 0) {L.leave_to(L.va(ins.ip))}"]
    L.fallbacks -= 1  # the divide-by-zero exit is not a coverage gap
    if n == 64:
        if signed:
            lines.append("{ __int128 num = (__int128)((unsigned __int128)rdx << 64 | rax); __int128 q = num / (int64_t)t; "
                         "if (q != (int64_t)q) " + L.leave_to(L.va(ins.ip)) +
                         " rax = (uint64_t)q; rdx = (uint64_t)(num % (int64_t)t); }")
        else:
            lines.append("{ unsigned __int128 num = (unsigned __int128)rdx << 64 | rax; unsigned __int128 q = num / t; "
                         "if (q >> 64) " + L.leave_to(L.va(ins.ip)) + " rax = (uint64_t)q; rdx = (uint64_t)(num % t); }")
        L.fallbacks -= 1
        L.r_written.update({0, 2})
        return lines
    if n == 32:
        if signed:
            lines.append("{ int64_t num = (int64_t)((uint64_t)(uint32_t)rdx << 32 | (uint32_t)rax); "
                         "int64_t q = num / (int32_t)t; if (q != (int32_t)q) " + L.leave_to(L.va(ins.ip)) +
                         " rax = (uint32_t)q; rdx = (uint32_t)(num % (int32_t)t); }")
        else:
            lines.append("{ uint64_t num = (uint64_t)(uint32_t)rdx << 32 | (uint32_t)rax; uint64_t q = num / (uint32_t)t; "
                         "if (q >> 32) " + L.leave_to(L.va(ins.ip)) + " rax = (uint32_t)q; rdx = (uint32_t)(num % (uint32_t)t); }")
        L.fallbacks -= 1
        L.r_written.update({0, 2})
        return lines
    raise Unsupported("div8/16")


# ---- bits ----
def _bt_common(L, ins, op):
    n = L.opsize(ins, 0)
    u = UTYPE[n]
    if ins.op0_kind == OpKind.MEMORY and ins.op1_kind == OpKind.REGISTER:
        idx = f"(int64_t)({STYPE[n]}){L.rreg(ins.op1_register)}"
        a = f"({L.addr(ins)} + ({idx} >> 3))"
        bit = f"({L.rreg(ins.op1_register)} & 7)"
        lines = [f"t = {a}; u = {bit}; cf = (R8(t) >> u) & 1;"]
        if op:
            if ins.has_lock_prefix:
                fn = {"s": "or", "r": "and", "c": "xor"}[op]
                v = {"s": "(uint8_t)(1u << u)", "r": "(uint8_t)~(1u << u)", "c": "(uint8_t)(1u << u)"}[op]
                lines = [f"t = {a}; u = {bit}; cf = (__atomic_fetch_{fn}((uint8_t *)(uintptr_t)t, {v}, __ATOMIC_SEQ_CST) >> u) & 1;"]
            else:
                e = {"s": "R8(t) | (1u << u)", "r": "R8(t) & ~(1u << u)", "c": "R8(t) ^ (1u << u)"}[op]
                lines.append(f"W8(t, {e});")
        L.fp = None
        return lines
    bit = f"({L.rd(ins, 1, n)} & {n - 1})"
    lines = [f"u = {bit}; t = {L.rd(ins, 0, n)}; cf = (t >> u) & 1;"]
    if op:
        if ins.has_lock_prefix:
            fn = {"s": "or", "r": "and", "c": "xor"}[op]
            v = {"s": f"({u})(1ull << u)", "r": f"({u})~(1ull << u)", "c": f"({u})(1ull << u)"}[op]
            lines = [f"u = {bit}; cf = (__atomic_fetch_{fn}(({u} *)(uintptr_t){L.addr(ins)}, {v}, __ATOMIC_SEQ_CST) >> u) & 1;"]
        else:
            e = {"s": "t | (1ull << u)", "r": "t & ~(1ull << u)", "c": "t ^ (1ull << u)"}[op]
            lines.append(L.wr(ins, 0, e, n))
    L.fp = None
    return lines


@handles(M.BT)
def _bt(L, ins):
    return _bt_common(L, ins, None)


@handles(M.BTS)
def _bts(L, ins):
    return _bt_common(L, ins, "s")


@handles(M.BTR)
def _btr(L, ins):
    return _bt_common(L, ins, "r")


@handles(M.BTC)
def _btc(L, ins):
    return _bt_common(L, ins, "c")


@handles(M.BSF, M.BSR)
def _bsf(L, ins):
    n = L.opsize(ins, 0)
    src = L.rd(ins, 1, n)
    f = f"__builtin_ctzll(t)" if ins.mnemonic == M.BSF else f"(63 - __builtin_clzll(t))"
    L.fp = None
    return [f"t = {src}; zf = t == 0;", f"if (t) {{ {L.wr(ins, 0, f, n)} }}"]


@handles(M.TZCNT, M.LZCNT)
def _tzcnt(L, ins):
    n = L.opsize(ins, 0)
    src = L.rd(ins, 1, n)
    if ins.mnemonic == M.TZCNT:
        f = f"(t ? (uint64_t)__builtin_ctzll(t) : {n})"
    else:
        f = f"(t ? (uint64_t)(__builtin_clzll(t) - {64 - n}) : {n})"
    L.fp = None
    return [f"t = {src}; cf = t == 0; u = {f}; zf = u == 0;", L.wr(ins, 0, "u", n)]


@handles(M.POPCNT)
def _popcnt(L, ins):
    n = L.opsize(ins, 0)
    L.fp = None
    return [f"t = {L.rd(ins, 1, n)}; u = __builtin_popcountll(t); zf = t == 0; cf = of = sf = pf = 0;",
            L.wr(ins, 0, "u", n)]


# ---- flag instructions (the flag locals are always current; L.fp only adds fused conditions, so drop it on change) ----
@handles(M.CLC, M.STC, M.CMC)
def _clc(L, ins):
    L.fp = None
    return [{M.CLC: "cf = 0;", M.STC: "cf = 1;", M.CMC: "cf = !cf;"}[ins.mnemonic]]


@handles(M.LAHF)
def _lahf(L, ins):
    # AH = SF:ZF:0:AF:0:PF:1:CF. AF is not kept (nothing the lifter emits reads it): 0.
    return [L.wreg(Register.AH, "(uint64_t)sf << 7 | (uint64_t)zf << 6 | (uint64_t)pf << 2 | 2 | (uint64_t)cf")]


@handles(M.SAHF)
def _sahf(L, ins):
    L.fp = None
    return [f"t = {L.rreg(Register.AH)}; sf = (t >> 7) & 1; zf = (t >> 6) & 1; pf = (t >> 2) & 1; cf = t & 1;"]


# ---- conditionals ----
@handles(*SETCC)
def _setcc(L, ins):
    return [L.wr(ins, 0, f"({L.cond(ins.condition_code)}) ? 1 : 0", 8)]


@handles(*CMOVCC)
def _cmov(L, ins):
    n = L.opsize(ins, 0)
    c_ = L.cond(ins.condition_code)
    return [L.wr(ins, 0, f"({c_}) ? {L.rd(ins, 1, n)} : {L.rd(ins, 0, n)}", n)]


@handles(M.CMPXCHG)
def _cmpxchg(L, ins):
    n = L.opsize(ins, 0)
    u = UTYPE[n]
    acc = {8: Register.AL, 16: Register.AX, 32: Register.EAX, 64: Register.RAX}[n]
    src = L.rreg(ins.op1_register)
    if ins.op0_kind == OpKind.MEMORY:
        a = L.addr(ins)
        lines = [f"{{ {u} exp = ({u}){L.rreg(acc)}; fa = exp; "
                 f"zf = __atomic_compare_exchange_n(({u} *)(uintptr_t){a}, &exp, ({u}){src}, 0, __ATOMIC_SEQ_CST, "
                 f"__ATOMIC_SEQ_CST); fb = exp; }}",
                 f"fr = ({u})(fa - fb); FLAGS_SUB({n}, fa, fb, fr);",
                 f"if (!zf) {{ {L.wreg(acc, 'fb')} }}"]
    else:
        d = L.rreg(ins.op0_register)
        lines = [f"fa = {L.rreg(acc)}; fb = {d}; fr = ({u})(fa - fb); FLAGS_SUB({n}, fa, fb, fr);",
                 f"if (zf) {{ {L.wreg(ins.op0_register, src)} }} else {{ {L.wreg(acc, 'fb')} }}"]
    L.fp = ("sub", n)
    return lines


@handles(M.CMPXCHG16B)
def _cmpxchg16b(L, ins):
    L.r_read.update({0, 1, 2, 3})
    L.r_written.update({0, 2})
    L.fp = None
    return [f"{{ unsigned __int128 exp = (unsigned __int128)rdx << 64 | rax, des = (unsigned __int128)rcx << 64 | rbx; "
            f"zf = __atomic_compare_exchange_n((unsigned __int128 *)(uintptr_t){L.addr(ins)}, &exp, des, 0, "
            f"__ATOMIC_SEQ_CST, __ATOMIC_SEQ_CST); if (!zf) {{ rax = (uint64_t)exp; rdx = (uint64_t)(exp >> 64); }} }}"]


@handles(M.FNSTCW)
def _fnstcw(L, ins):
    return [f"W16({L.addr(ins)}, 0x27f);"]  # x87 default control word; no x87 state is kept


@handles(M.FLDCW, M.FNCLEX, M.WAIT)
def _fldcw(L, ins):
    return []


@handles(M.FNSTSW)
def _fnstsw(L, ins):
    return [L.wr(ins, 0, "0", 16)]


@handles(M.XADD)
def _xadd(L, ins):
    n = L.opsize(ins, 0)
    u = UTYPE[n]
    r = ins.op1_register
    if ins.op0_kind == OpKind.MEMORY:
        lines = [f"fb = {L.rreg(r)}; fa = __atomic_fetch_add(({u} *)(uintptr_t){L.addr(ins)}, ({u})fb, __ATOMIC_SEQ_CST);",
                 f"fr = ({u})(fa + fb); FLAGS_ADD({n}, fa, fb, fr);", L.wreg(r, "fa")]
    else:
        lines = [f"fa = {L.rreg(ins.op0_register)}; fb = {L.rreg(r)}; fr = ({u})(fa + fb); FLAGS_ADD({n}, fa, fb, fr);",
                 L.wreg(r, "fa"), L.wreg(ins.op0_register, "fr")]
    L.fp = ("add", n)
    return lines


# ---- control flow ----
@handles(*JCC)
def _jcc(L, ins):
    c_ = L.cond(ins.condition_code)
    return [f"if ({c_}) {L.jump_to(ins.near_branch_target)}"]


@handles(M.JMP)
def _jmp(L, ins):
    if ins.op0_kind in (OpKind.NEAR_BRANCH64, OpKind.NEAR_BRANCH32, OpKind.NEAR_BRANCH16):
        return [L.jump_to(ins.near_branch_target)]
    t = L.rd(ins, 0, 64)
    sw = L.fn.switches.get(ins.ip)
    lines = [f"t = {t};"]
    if sw:
        base = L.prog.base
        cases = " ".join(f"case 0x{x - base:x}ull: goto L_{x:x};" for x in sorted(set(sw.targets)) if x in L.fn.insns)
        lines.append(f"switch (t - IMG) {{ {cases} default: break; }}")
    lines.append(L.native_jump("t"))
    return lines


@handles(M.JRCXZ, M.JECXZ)
def _jrcxz(L, ins):
    r = "rcx" if ins.mnemonic == M.JRCXZ else "(uint32_t)rcx"
    L.r_read.add(1)
    return [f"if ({r} == 0) {L.jump_to(ins.near_branch_target)}"]


@handles(M.CALL)
def _call(L, ins):
    if ins.op0_kind in (OpKind.NEAR_BRANCH64, OpKind.NEAR_BRANCH32):
        return L.call(ins, None, direct=ins.near_branch_target)
    return L.call(ins, L.rd(ins, 0, 64))


@handles(M.RET)
def _ret(L, ins):
    extra = ins.immediate(0) if ins.op_count else 0
    return [f"c->rip = R64(rsp); rsp += {8 + extra}; SYNC_OUT(); LEAVE(); return;"]


@handles(M.LEAVE)
def _leave(L, ins):
    L.r_read.add(5)
    L.r_written.add(5)
    return ["rsp = rbp; rbp = R64(rsp); rsp += 8;"]


# ---- string instructions (DF = 0) ----
@handles(M.STOSB, M.STOSW, M.STOSD, M.STOSQ)
def _stos(L, ins):
    n = {M.STOSB: 8, M.STOSW: 16, M.STOSD: 32, M.STOSQ: 64}[ins.mnemonic]
    L.r_read.update({0, 1, 7})
    L.r_written.update({1, 7})
    one = f"W{n}(rdi, rax); rdi += {n // 8};"
    if ins.has_rep_prefix:
        return [f"while (rcx) {{ {one} rcx--; }}"]
    return [one]


@handles(M.MOVSB, M.MOVSW, M.MOVSQ)
def _movs(L, ins):
    n = {M.MOVSB: 8, M.MOVSW: 16, M.MOVSQ: 64}[ins.mnemonic]
    L.r_read.update({1, 6, 7})
    L.r_written.update({1, 6, 7})
    one = f"W{n}(rdi, R{n}(rsi)); rsi += {n // 8}; rdi += {n // 8};"
    if ins.has_rep_prefix:
        return [f"while (rcx) {{ {one} rcx--; }}"]
    return [one]


# ---- SSE ----
def _xsrc(L, ins, i, bits=128):
    """Operand i of an SSE instruction as xmm_t (memory: loads `bits` bits into the low lanes)."""
    k = ins.op_kind(i)
    if k == OpKind.REGISTER:
        return L.x(ins.op_register(i))
    if k == OpKind.MEMORY:
        a = L.addr(ins)
        if bits == 128:
            return f"R128({a})"
        if bits == 64:
            return f"((xmm_t){{R64({a}), 0}})"
        if bits == 32:
            return f"((xmm_t){{R32({a}), 0}})"
    raise Unsupported("sse operand")


def _is_xmm(ins, i):
    return ins.op_kind(i) == OpKind.REGISTER and _REG.get(ins.op_register(i), ("?",))[0] == "x"


@handles(M.MOVUPS, M.MOVAPS, M.MOVDQA, M.MOVDQU, M.MOVAPD, M.MOVUPD, M.MOVNTDQ, M.MOVNTPS, M.LDDQU)
def _mov128(L, ins):
    if ins.op0_kind == OpKind.MEMORY:
        return [f"W128({L.addr(ins)}, {L.x(ins.op1_register)});"]
    return [f"{L.x(ins.op0_register, True)} = {_xsrc(L, ins, 1)};"]


def _movs_scalar(L, ins, bits):
    if ins.is_string_instruction:
        raise Unsupported("string movsd")
    if ins.op0_kind == OpKind.MEMORY:
        return [f"W{bits}({L.addr(ins)}, {L.x(ins.op1_register)}[0]);"]
    d = L.x(ins.op0_register, True)
    if ins.op1_kind == OpKind.MEMORY:
        return [f"{d} = {_xsrc(L, ins, 1, bits)};"]
    s = L.x(ins.op1_register)
    if bits == 64:
        return [f"{d} = (xmm_t){{{s}[0], {L.x(ins.op0_register)}[1]}};"]
    return [f"{{ v4u32 a = (v4u32){L.x(ins.op0_register)}; a[0] = ((v4u32){s})[0]; {d} = (xmm_t)a; }}"]


@handles(M.MOVSD)
def _movsd(L, ins):
    return _movs_scalar(L, ins, 64)


@handles(M.MOVSS)
def _movss(L, ins):
    return _movs_scalar(L, ins, 32)


@handles(M.MOVQ, M.MOVD)
def _movq(L, ins):
    bits = 64 if ins.mnemonic == M.MOVQ else 32
    if _is_xmm(ins, 0):
        d = L.x(ins.op0_register, True)
        if _is_xmm(ins, 1):
            return [f"{d} = (xmm_t){{{L.x(ins.op1_register)}[0], 0}};"]
        if ins.op1_kind == OpKind.MEMORY:
            return [f"{d} = {_xsrc(L, ins, 1, bits)};"]
        return [f"{d} = (xmm_t){{(uint64_t){L.rd(ins, 1, bits)}, 0}};"]
    s = L.x(ins.op1_register)
    v = f"{s}[0]" if bits == 64 else f"(uint32_t){s}[0]"
    return [L.wr(ins, 0, v, bits)]


@handles(M.MOVHPD, M.MOVHPS)
def _movhpd(L, ins):
    if ins.op0_kind == OpKind.MEMORY:
        return [f"W64({L.addr(ins)}, {L.x(ins.op1_register)}[1]);"]
    d = L.x(ins.op0_register, True)
    return [f"{d} = (xmm_t){{{L.x(ins.op0_register)}[0], R64({L.addr(ins)})}};"]


@handles(M.MOVLPD, M.MOVLPS)
def _movlpd(L, ins):
    if ins.op0_kind == OpKind.MEMORY:
        return [f"W64({L.addr(ins)}, {L.x(ins.op1_register)}[0]);"]
    d = L.x(ins.op0_register, True)
    return [f"{d} = (xmm_t){{R64({L.addr(ins)}), {L.x(ins.op0_register)}[1]}};"]


@handles(M.MOVHLPS)
def _movhlps(L, ins):
    d = L.x(ins.op0_register, True)
    return [f"{d} = (xmm_t){{{L.x(ins.op1_register)}[1], {L.x(ins.op0_register)}[1]}};"]


@handles(M.MOVLHPS)
def _movlhps(L, ins):
    d = L.x(ins.op0_register, True)
    return [f"{d} = (xmm_t){{{L.x(ins.op0_register)}[0], {L.x(ins.op1_register)}[0]}};"]


def _bitwise(op, invert_first=False):
    def h(L, ins):
        d = L.x(ins.op0_register, True)
        a = L.x(ins.op0_register)
        b = _xsrc(L, ins, 1)
        if invert_first:
            return [f"{d} = ~{a} & {b};"]
        return [f"{d} = {a} {op} {b};"]
    return h


for _m, _op in ((M.XORPS, "^"), (M.XORPD, "^"), (M.PXOR, "^"), (M.ANDPS, "&"), (M.ANDPD, "&"), (M.PAND, "&"),
                (M.ORPS, "|"), (M.ORPD, "|"), (M.POR, "|")):
    HANDLERS[_m] = _bitwise(_op)
for _m in (M.ANDNPS, M.ANDNPD, M.PANDN):
    HANDLERS[_m] = _bitwise("&", invert_first=True)


def _scalar(op, ty, bits):
    vt = "v4f32" if ty == "float" else "v2f64"

    def h(L, ins):
        d = L.x(ins.op0_register, True)
        a = L.x(ins.op0_register)
        b = _xsrc(L, ins, 1, bits)
        if op in ("min", "max"):
            cmp = "<" if op == "min" else ">"
            e = f"(A[0] {cmp} B[0] ? A[0] : B[0])"
        elif op == "sqrt":
            e = f"__builtin_sqrt{'f' if ty == 'float' else ''}(B[0])"
        else:
            e = f"A[0] {op} B[0]"
        return [f"{{ {vt} A = ({vt}){a}, B = ({vt}){b}; A[0] = {e}; {d} = (xmm_t)A; }}"]
    return h


for _m, _op in ((M.ADDSS, "+"), (M.SUBSS, "-"), (M.MULSS, "*"), (M.DIVSS, "/"), (M.MINSS, "min"),
                (M.MAXSS, "max"), (M.SQRTSS, "sqrt")):
    HANDLERS[_m] = _scalar(_op, "float", 32)
for _m, _op in ((M.ADDSD, "+"), (M.SUBSD, "-"), (M.MULSD, "*"), (M.DIVSD, "/"), (M.MINSD, "min"),
                (M.MAXSD, "max"), (M.SQRTSD, "sqrt")):
    HANDLERS[_m] = _scalar(_op, "double", 64)


def _packed(op, vt):
    def h(L, ins):
        d = L.x(ins.op0_register, True)
        return [f"{d} = (xmm_t)(({vt}){L.x(ins.op0_register)} {op} ({vt}){_xsrc(L, ins, 1)});"]
    return h


for _m, _op, _vt in ((M.ADDPS, "+", "v4f32"), (M.SUBPS, "-", "v4f32"), (M.MULPS, "*", "v4f32"),
                     (M.DIVPS, "/", "v4f32"), (M.ADDPD, "+", "v2f64"), (M.SUBPD, "-", "v2f64"),
                     (M.MULPD, "*", "v2f64"), (M.DIVPD, "/", "v2f64"), (M.PADDB, "+", "v16u8"),
                     (M.PADDW, "+", "v8u16"), (M.PADDD, "+", "v4u32"), (M.PADDQ, "+", "v2u64"),
                     (M.PSUBB, "-", "v16u8"), (M.PSUBW, "-", "v8u16"), (M.PSUBD, "-", "v4u32"),
                     (M.PSUBQ, "-", "v2u64"), (M.PCMPEQB, "==", "v16u8"), (M.PCMPEQW, "==", "v8u16"),
                     (M.PCMPEQD, "==", "v4u32"), (M.PCMPEQQ, "==", "v2u64"), (M.PCMPGTB, ">", "v16i8"),
                     (M.PCMPGTW, ">", "v8i16"), (M.PCMPGTD, ">", "v4i32"), (M.PMULLD, "*", "v4u32"),
                     (M.PMULLW, "*", "v8u16")):
    HANDLERS[_m] = _packed(_op, _vt)


@handles(M.SQRTPS, M.SQRTPD)
def _sqrtp(L, ins):
    d = L.x(ins.op0_register, True)
    if ins.mnemonic == M.SQRTPS:
        lanes = " ".join(f"B[{i}] = __builtin_sqrtf(B[{i}]);" for i in range(4))
        return [f"{{ v4f32 B = (v4f32){_xsrc(L, ins, 1)}; {lanes} {d} = (xmm_t)B; }}"]
    return [f"{{ v2f64 B = (v2f64){_xsrc(L, ins, 1)}; B[0] = __builtin_sqrt(B[0]); B[1] = __builtin_sqrt(B[1]); "
            f"{d} = (xmm_t)B; }}"]


# CMPPS/CMPPD/CMPSS/CMPSD predicates (imm8 & 7; iced keeps one mnemonic and shows cmpltpd etc. only when formatting).
# Lanes become all ones or zero. EQ/LT/LE/ORD are false on NaN; NEQ/NLT/NLE/UNORD are true.
_FCMP_PRED = ["{a} == {b}", "{a} < {b}", "{a} <= {b}", "({a} != {a}) | ({b} != {b})",
              "{a} != {b}", "~({a} < {b})", "~({a} <= {b})", "({a} == {a}) & ({b} == {b})"]
_FCMP_SCALAR = ["{a} == {b}", "{a} < {b}", "{a} <= {b}", "__builtin_isunordered({a}, {b})",
                "!({a} == {b})", "!({a} < {b})", "!({a} <= {b})", "!__builtin_isunordered({a}, {b})"]


@handles(M.CMPPS, M.CMPPD, M.CMPSS, M.CMPSD)
def _cmpfp(L, ins):
    if ins.op_count != 3 or ins.op2_kind not in IMM_KINDS:
        raise Unsupported("string cmpsd")  # CMPSD also names the string compare (a7)
    pred = ins.immediate(2) & 7
    single = ins.mnemonic in (M.CMPPS, M.CMPSS)
    vt, ut, ones = ("v4f32", "v4u32", "0xffffffffu") if single else ("v2f64", "v2u64", "~0ull")
    d = L.x(ins.op0_register, True)
    a = L.x(ins.op0_register)
    if ins.mnemonic in (M.CMPPS, M.CMPPD):
        e = _FCMP_PRED[pred].format(a="A", b="B")
        return [f"{{ {vt} A = ({vt}){a}, B = ({vt}){_xsrc(L, ins, 1)}; {d} = (xmm_t)({e}); }}"]
    b = _xsrc(L, ins, 1, 32 if single else 64)
    e = _FCMP_SCALAR[pred].format(a="A[0]", b="B[0]")
    return [f"{{ {vt} A = ({vt}){a}, B = ({vt}){b}; {ut} R = ({ut}){a}; R[0] = ({e}) ? {ones} : 0; {d} = (xmm_t)R; }}"]


def _fcompare(ty, bits):
    def h(L, ins):
        vt = "v4f32" if ty == "float" else "v2f64"
        a = L.x(ins.op0_register)
        b = _xsrc(L, ins, 1, bits)
        L.fp = ("fcmp", 64)
        return [f"fda = (({vt}){a})[0]; fdb = (({vt}){b})[0];",
                "pf = __builtin_isunordered(fda, fdb); zf = pf || fda == fdb; cf = pf || fda < fdb; of = sf = 0;"]
    return h


HANDLERS[M.COMISS] = HANDLERS[M.UCOMISS] = _fcompare("float", 32)
HANDLERS[M.COMISD] = HANDLERS[M.UCOMISD] = _fcompare("double", 64)


@handles(M.CVTSI2SS, M.CVTSI2SD)
def _cvtsi2(L, ins):
    n = L.opsize(ins, 1)
    v = f"({STYPE[n]}){L.rd(ins, 1, n)}"
    d = L.x(ins.op0_register, True)
    a = L.x(ins.op0_register)
    if ins.mnemonic == M.CVTSI2SS:
        return [f"{{ v4f32 A = (v4f32){a}; A[0] = (float){v}; {d} = (xmm_t)A; }}"]
    return [f"{{ v2f64 A = (v2f64){a}; A[0] = (double){v}; {d} = (xmm_t)A; }}"]


@handles(M.CVTTSS2SI, M.CVTTSD2SI, M.CVTSS2SI, M.CVTSD2SI)
def _cvt2si(L, ins):
    n = L.opsize(ins, 0)
    single = ins.mnemonic in (M.CVTTSS2SI, M.CVTSS2SI)
    src = f"((v4f32){_xsrc(L, ins, 1, 32)})[0]" if single else f"((v2f64){_xsrc(L, ins, 1, 64)})[0]"
    if ins.mnemonic in (M.CVTSS2SI, M.CVTSD2SI):
        L.uses_mxcsr = True
        src = f"round_mode({src}, (c->mxcsr >> 13) & 3)"
    f = f"cvt_f64_i{n}"
    return [L.wr(ins, 0, f"({UTYPE[n]}){f}({src})", n)]


@handles(M.CVTSS2SD)
def _cvtss2sd(L, ins):
    d = L.x(ins.op0_register, True)
    return [f"{{ v2f64 A = (v2f64){L.x(ins.op0_register)}; A[0] = (double)((v4f32){_xsrc(L, ins, 1, 32)})[0]; "
            f"{d} = (xmm_t)A; }}"]


@handles(M.CVTSD2SS)
def _cvtsd2ss(L, ins):
    d = L.x(ins.op0_register, True)
    return [f"{{ v4f32 A = (v4f32){L.x(ins.op0_register)}; A[0] = (float)((v2f64){_xsrc(L, ins, 1, 64)})[0]; "
            f"{d} = (xmm_t)A; }}"]


@handles(M.CVTDQ2PS)
def _cvtdq2ps(L, ins):
    d = L.x(ins.op0_register, True)
    return [f"{d} = (xmm_t)__builtin_convertvector((v4i32){_xsrc(L, ins, 1)}, v4f32);"]


@handles(M.CVTDQ2PD)
def _cvtdq2pd(L, ins):
    d = L.x(ins.op0_register, True)
    return [f"{{ v4i32 s = (v4i32){_xsrc(L, ins, 1, 64)}; {d} = (xmm_t)(v2f64){{(double)s[0], (double)s[1]}}; }}"]


@handles(M.CVTPS2PD)
def _cvtps2pd(L, ins):
    d = L.x(ins.op0_register, True)
    return [f"{{ v4f32 s = (v4f32){_xsrc(L, ins, 1, 64)}; {d} = (xmm_t)(v2f64){{(double)s[0], (double)s[1]}}; }}"]


@handles(M.CVTPD2PS)
def _cvtpd2ps(L, ins):
    d = L.x(ins.op0_register, True)
    return [f"{{ v2f64 s = (v2f64){_xsrc(L, ins, 1)}; {d} = (xmm_t)(v4f32){{(float)s[0], (float)s[1], 0, 0}}; }}"]


@handles(M.CVTTPD2DQ, M.CVTPD2DQ)
def _cvttpd2dq(L, ins):
    d = L.x(ins.op0_register, True)
    rnd = "" if ins.mnemonic == M.CVTTPD2DQ else "round_mode"
    if rnd:
        L.uses_mxcsr = True
    e = (lambda i: f"cvt_f64_i32(s[{i}])") if not rnd else (lambda i: f"cvt_f64_i32(round_mode(s[{i}], (c->mxcsr >> 13) & 3))")
    return [f"{{ v2f64 s = (v2f64){_xsrc(L, ins, 1)}; {d} = (xmm_t)(v4i32){{{e(0)}, {e(1)}, 0, 0}}; }}"]


@handles(M.CVTTPS2DQ)
def _cvttps2dq(L, ins):
    d = L.x(ins.op0_register, True)
    return [f"{{ v4f32 s = (v4f32){_xsrc(L, ins, 1)}; {d} = (xmm_t)(v4i32){{cvt_f32_i32(s[0]), cvt_f32_i32(s[1]), "
            f"cvt_f32_i32(s[2]), cvt_f32_i32(s[3])}}; }}"]


@handles(M.ROUNDSS, M.ROUNDSD)
def _roundss(L, ins):
    imm = ins.immediate(2)
    d = L.x(ins.op0_register, True)
    mode = "((c->mxcsr >> 13) & 3)" if imm & 4 else str(imm & 3)
    if imm & 4:
        L.uses_mxcsr = True
    if ins.mnemonic == M.ROUNDSS:
        return [f"{{ v4f32 A = (v4f32){L.x(ins.op0_register)}; A[0] = round_modef(((v4f32){_xsrc(L, ins, 1, 32)})[0], {mode}); "
                f"{d} = (xmm_t)A; }}"]
    return [f"{{ v2f64 A = (v2f64){L.x(ins.op0_register)}; A[0] = round_mode(((v2f64){_xsrc(L, ins, 1, 64)})[0], {mode}); "
            f"{d} = (xmm_t)A; }}"]


@handles(M.SHUFPS)
def _shufps(L, ins):
    imm = ins.immediate(2)
    d = L.x(ins.op0_register, True)
    a, b = L.x(ins.op0_register), _xsrc(L, ins, 1)
    i0, i1, i2, i3 = imm & 3, (imm >> 2) & 3, 4 + ((imm >> 4) & 3), 4 + ((imm >> 6) & 3)
    return [f"{d} = (xmm_t)__builtin_shufflevector((v4u32){a}, (v4u32){b}, {i0}, {i1}, {i2}, {i3});"]


@handles(M.SHUFPD)
def _shufpd(L, ins):
    imm = ins.immediate(2)
    d = L.x(ins.op0_register, True)
    a, b = L.x(ins.op0_register), _xsrc(L, ins, 1)
    return [f"{d} = __builtin_shufflevector({a}, {b}, {imm & 1}, {2 + ((imm >> 1) & 1)});"]


@handles(M.PSHUFD)
def _pshufd(L, ins):
    imm = ins.immediate(2)
    d = L.x(ins.op0_register, True)
    s = _xsrc(L, ins, 1)
    idx = ", ".join(str((imm >> (2 * i)) & 3) for i in range(4))
    return [f"{{ v4u32 s = (v4u32){s}; {d} = (xmm_t)__builtin_shufflevector(s, s, {idx}); }}"]


@handles(M.PSHUFLW, M.PSHUFHW)
def _pshuflw(L, ins):
    imm = ins.immediate(2)
    d = L.x(ins.op0_register, True)
    s = _xsrc(L, ins, 1)
    sel = [str((imm >> (2 * i)) & 3) for i in range(4)]
    if ins.mnemonic == M.PSHUFLW:
        idx = sel + ["4", "5", "6", "7"]
    else:
        idx = ["0", "1", "2", "3"] + [str(4 + int(x)) for x in sel]
    return [f"{{ v8u16 s = (v8u16){s}; {d} = (xmm_t)__builtin_shufflevector(s, s, {', '.join(idx)}); }}"]


def _unpack(vt, lanes, high):
    def h(L, ins):
        d = L.x(ins.op0_register, True)
        a, b = L.x(ins.op0_register), _xsrc(L, ins, 1)
        half = lanes // 2
        base = half if high else 0
        idx = []
        for i in range(half):
            idx += [str(base + i), str(lanes + base + i)]
        return [f"{d} = (xmm_t)__builtin_shufflevector(({vt}){a}, ({vt}){b}, {', '.join(idx)});"]
    return h


for _m, _vt, _n, _hi in ((M.UNPCKLPS, "v4u32", 4, False), (M.UNPCKHPS, "v4u32", 4, True),
                         (M.UNPCKLPD, "v2u64", 2, False), (M.UNPCKHPD, "v2u64", 2, True),
                         (M.PUNPCKLBW, "v16u8", 16, False), (M.PUNPCKHBW, "v16u8", 16, True),
                         (M.PUNPCKLWD, "v8u16", 8, False), (M.PUNPCKHWD, "v8u16", 8, True),
                         (M.PUNPCKLDQ, "v4u32", 4, False), (M.PUNPCKHDQ, "v4u32", 4, True),
                         (M.PUNPCKLQDQ, "v2u64", 2, False), (M.PUNPCKHQDQ, "v2u64", 2, True)):
    HANDLERS[_m] = _unpack(_vt, _n, _hi)


@handles(M.PSRLDQ, M.PSLLDQ)
def _pbyteshift(L, ins):
    n = ins.immediate(1)
    d = L.x(ins.op0_register, True)
    a = L.x(ins.op0_register)
    return [f"{d} = pbyteshift({a}, {n if ins.mnemonic == M.PSRLDQ else -n});"]


def _pshift(fn):
    def h(L, ins):
        d = L.x(ins.op0_register, True)
        a = L.x(ins.op0_register)
        if ins.op1_kind in IMM_KINDS:
            cnt = str(ins.immediate(1) & 0xFF)
        else:
            cnt = f"({_xsrc(L, ins, 1)})[0]"
        return [f"{d} = {fn}({a}, {cnt});"]
    return h


for _m, _fn in ((M.PSRLQ, "psrlq"), (M.PSLLQ, "psllq"), (M.PSRLD, "psrld"), (M.PSLLD, "pslld"), (M.PSRAD, "psrad"),
                (M.PSRAW, "psraw"), (M.PSRLW, "psrlw"), (M.PSLLW, "psllw")):
    HANDLERS[_m] = _pshift(_fn)


@handles(M.PMOVMSKB)
def _pmovmskb(L, ins):
    return [L.wreg(ins.op0_register, f"movmskb({L.x(ins.op1_register)})")]


@handles(M.MOVMSKPD)
def _movmskpd(L, ins):
    s = L.x(ins.op1_register)
    return [L.wreg(ins.op0_register, f"(uint32_t)(({s}[0] >> 63) | (({s}[1] >> 63) << 1))")]


@handles(M.MOVMSKPS)
def _movmskps(L, ins):
    s = L.x(ins.op1_register)
    return [L.wreg(ins.op0_register,
                   f"(uint32_t)({{ v4u32 m = (v4u32){s}; (m[0] >> 31) | (m[1] >> 31) << 1 | (m[2] >> 31) << 2 | (m[3] >> 31) << 3; }})")]


@handles(M.PEXTRW)
def _pextrw(L, ins):
    imm = ins.immediate(2) & 7
    if ins.op0_kind == OpKind.MEMORY:
        return [f"W16({L.addr(ins)}, ((v8u16){L.x(ins.op1_register)})[{imm}]);"]
    return [L.wreg(ins.op0_register, f"(uint32_t)((v8u16){L.x(ins.op1_register)})[{imm}]")]


@handles(M.PINSRW)
def _pinsrw(L, ins):
    imm = ins.immediate(2) & 7
    d = L.x(ins.op0_register, True)
    v = L.rd(ins, 1, 16)
    return [f"{{ v8u16 a = (v8u16){L.x(ins.op0_register)}; a[{imm}] = (uint16_t){v}; {d} = (xmm_t)a; }}"]


@handles(M.PSHUFB)
def _pshufb(L, ins):
    d = L.x(ins.op0_register, True)
    return [f"{d} = pshufb({L.x(ins.op0_register)}, {_xsrc(L, ins, 1)});"]


@handles(M.PMOVSXDQ, M.PMOVZXDQ)
def _pmovxdq(L, ins):
    d = L.x(ins.op0_register, True)
    s = _xsrc(L, ins, 1, 64)
    if ins.mnemonic == M.PMOVSXDQ:
        return [f"{{ v4i32 s = (v4i32){s}; {d} = (xmm_t)(v2i64){{s[0], s[1]}}; }}"]
    return [f"{{ v4u32 s = (v4u32){s}; {d} = (xmm_t){{s[0], s[1]}}; }}"]


@handles(M.PTEST)
def _ptest(L, ins):
    a, b = L.x(ins.op0_register), _xsrc(L, ins, 1)
    L.fp = None
    return [f"{{ xmm_t A = {a}, B = {b}; xmm_t z = A & B, w = ~A & B; zf = !(z[0] | z[1]); cf = !(w[0] | w[1]); "
            f"of = sf = pf = 0; }}"]


@handles(M.STMXCSR)
def _stmxcsr(L, ins):
    L.uses_mxcsr = True
    return [f"W32({L.addr(ins)}, c->mxcsr);"]


@handles(M.LDMXCSR)
def _ldmxcsr(L, ins):
    L.uses_mxcsr = True
    return [f"c->mxcsr = R32({L.addr(ins)});"]


@handles(M.CPUID)
def _cpuid(L, ins):
    L.r_read.update({0, 1})
    L.r_written.update({0, 1, 2, 3})
    return ["SYNC_OUT(); t = lift_cpuid(c, (uint32_t)rax, (uint32_t)rcx);",
            "rax = (uint32_t)t; rbx = t >> 32; rcx = c->r[1]; rdx = c->r[2];"]
