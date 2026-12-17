"""Function discovery and per-function instruction graphs for the lifter.

A function is an entry address. Its body is every instruction reachable from the entry without passing another
function's entry: jumps to another entry become tail calls. Entries come from .pdata (primary entries and funclets;
chained fragments belong to their parent), direct call targets, exports, the PE entry point, relocated pointers into
code (vtables, method tables) and lea-taken code addresses.
"""
import bisect
from dataclasses import dataclass, field

from iced_x86 import Decoder, FlowControl, Mnemonic, OpKind, RegisterInfo

import eh
from pe import UNW_FLAG_CHAININFO

# Switch tables: MSVC emits `mov r32, [rBASE + rIDX*4 + table_rva]; add r64, rBASE; jmp r64` with rBASE = __ImageBase,
# optionally behind `movzx r32, byte [rBASE + rIDX + index_rva]`, bounded by an earlier `cmp rIDX, N; ja default`.


@dataclass
class Switch:
    table: int  # RVA of the dword table of target RVAs
    targets: list  # target VAs, in table order (index -> target)
    index_table: int = 0  # RVA of the byte index table, if any
    index_count: int = 0


@dataclass
class Function:
    entry: int  # VA
    insns: dict = field(default_factory=dict)  # VA -> iced Instruction
    leaders: set = field(default_factory=set)  # VAs that are jump targets (need labels)
    tail_targets: set = field(default_factory=set)  # other functions' entries reached by jumps
    calls: set = field(default_factory=set)  # direct call targets
    switches: dict = field(default_factory=dict)  # VA of the indirect jmp -> Switch
    unresolved: list = field(default_factory=list)  # VAs of indirect jumps that are not recognized switches
    pdata: object = None  # the primary RuntimeFunction, if any


class Program:
    def __init__(self, img):
        self.img = img
        self.base = img.base
        self.code_sections = [s for s in img.sections if s.executable]
        self.decoders = {}
        self.entries = set()
        self.functions = {}
        # pdata ranges: begin RVA -> (end, primary begin RVA)
        self.ranges = []
        for f in img.functions:
            primary = f.parent if f.parent >= 0 else f.begin
            self.ranges.append((f.begin, f.end, primary))
        self.range_begins = [r[0] for r in self.ranges]
        # Exception metadata: which handlers catch (FH4/FH3/SEH), and where execution resumes after a catch.
        self.continuations, self.handler_kinds = eh.continuations(img)
        self.primary = {f.begin: f for f in img.functions}

    # ---- decoding ----
    def decode(self, va):
        rva = va - self.base
        for s in self.code_sections:
            if s.rva <= rva < s.rva + s.vsize:
                d = self.decoders.get(s.name)
                if d is None:
                    data = bytes(self.img.data[s.rva:s.rva + s.vsize])
                    d = self.decoders[s.name] = (Decoder(64, data, ip=self.base + s.rva), s.rva)
                dec, srva = d
                dec.position = rva - srva
                dec.ip = va
                return dec.decode()
        return None

    def pdata_range(self, va):
        """(begin, end, primary) RVA triple of the .pdata entry containing va, or None."""
        rva = va - self.base
        i = bisect.bisect_right(self.range_begins, rva) - 1
        if i >= 0 and self.ranges[i][0] <= rva < self.ranges[i][1]:
            return self.ranges[i]
        return None

    def catches(self, va):
        """True when the code at va belongs to a function whose handler can catch (it may be resumed after an
        exception: the native runtime needs a resume point in its lifted C)."""
        r = self.pdata_range(va)
        f = self.primary.get(r[2]) if r else None
        return bool(f and self.handler_kinds.get(f.handler) in ("fh4", "fh3", "seh"))

    def in_code(self, va):
        return self.img.is_code(va - self.base)

    # ---- entries ----
    def find_entries(self):
        img = self.img
        for f in img.functions:
            if not f.flags & UNW_FLAG_CHAININFO:
                self.entries.add(self.base + f.begin)
        for rva in img.exports.values():
            if img.is_code(rva):
                self.entries.add(self.base + rva)
        self.entries.add(self.base + img.entry)
        for kind in self.continuations.values():  # reached only through the unwinder
            for rva in kind:
                self.entries.add(self.base + rva)
        for rva in img.relocs:
            target = img.u64(rva) - self.base
            if 0 <= target < img.size and img.is_code(target) and not img.is_code(rva):
                self.entries.add(self.base + target)
        # Call targets and lea-taken code addresses: scan what we decode, to a fixed point.
        pending = sorted(self.entries)
        seen = set()
        owners = {}  # insn VA -> owner entry VA (int) or set of owner entry VAs (for O(1) split lookup)
        while pending:
            va = pending.pop()
            if va in seen:
                continue
            seen.add(va)
            old = self.functions.get(va)
            if old is not None:
                for a in old.insns:
                    if a != va:
                        cur = owners.get(a)
                        if cur == va:
                            del owners[a]
                        elif isinstance(cur, set):
                            cur.discard(va)
                            if not cur:
                                del owners[a]
            fn = self.build(va)
            self.functions[va] = fn
            for a in fn.insns:
                if a != va:
                    cur = owners.get(a)
                    if cur is None:
                        owners[a] = va
                    elif isinstance(cur, int):
                        if cur != va:
                            owners[a] = {cur, va}
                    else:
                        cur.add(va)
            for t in fn.calls | fn.tail_targets | getattr(fn, "code_refs", set()):
                if t not in seen and self.in_code(t):
                    if t not in self.entries:
                        self.entries.add(t)
                        # A new entry splits functions that reached it by fallthrough or jumps: rebuild them.
                        cur = owners.get(t)
                        if cur is not None:
                            for owner in ((cur,) if isinstance(cur, int) else list(cur)):
                                seen.discard(owner)
                                pending.append(owner)
                    pending.append(t)
        return self.functions

    # ---- one function ----
    def build(self, entry):
        fn = Function(entry)
        r = self.pdata_range(entry)
        if r and r[2] == r[0]:
            fn.pdata = self.primary.get(r[0])
        fn.code_refs = set()
        work = [entry]
        fn.leaders.add(entry)
        while work:
            va = work.pop()
            while va not in fn.insns:
                ins = self.decode(va)
                if ins is None or ins.code == 0:  # INVALID
                    fn.unresolved.append(va)
                    break
                fn.insns[va] = ins
                fc = ins.flow_control
                for i in range(ins.op_count):
                    if ins.op_kind(i) == OpKind.MEMORY and ins.is_ip_rel_memory_operand and \
                            ins.mnemonic == Mnemonic.LEA and self.in_code(ins.ip_rel_memory_address):
                        fn.code_refs.add(ins.ip_rel_memory_address)
                nxt = ins.next_ip
                if fc == FlowControl.NEXT:
                    va = self._continue(fn, nxt, work)
                    if va is None:
                        break
                elif fc == FlowControl.CALL:
                    fn.calls.add(ins.near_branch_target)
                    va = self._continue(fn, nxt, work)
                    if va is None:
                        break
                elif fc == FlowControl.INDIRECT_CALL:
                    va = self._continue(fn, nxt, work)
                    if va is None:
                        break
                elif fc == FlowControl.CONDITIONAL_BRANCH:
                    self._jump(fn, ins.near_branch_target, work)
                    va = self._continue(fn, nxt, work)
                    if va is None:
                        break
                elif fc == FlowControl.UNCONDITIONAL_BRANCH:
                    self._jump(fn, ins.near_branch_target, work)
                    break
                elif fc == FlowControl.INDIRECT_BRANCH:
                    sw = self.find_switch(fn, ins)
                    if sw:
                        fn.switches[va] = sw
                        for t in sw.targets:
                            self._jump(fn, t, work)
                    else:
                        fn.unresolved.append(va)
                    break
                else:  # RETURN, INTERRUPT (int3), EXCEPTION (ud2), XBEGIN...
                    break
        return fn

    def _continue(self, fn, nxt, work):
        """Fallthrough to nxt: stays in this function unless nxt is another entry (then it is a tail call)."""
        if nxt in self.entries and nxt != fn.entry:
            fn.tail_targets.add(nxt)
            fn.fallthrough_tails = getattr(fn, "fallthrough_tails", set()) | {nxt}
            return None
        return nxt

    def _jump(self, fn, target, work):
        if target in self.entries and target != fn.entry:
            fn.tail_targets.add(target)
            return
        if not self.in_code(target):
            fn.unresolved.append(target)
            return
        fn.leaders.add(target)
        if target not in fn.insns:
            work.append(target)

    # ---- switch tables ----
    def find_switch(self, fn, jmp):
        """Recognize MSVC's x64 jump-table sequence ending at `jmp reg`."""
        if jmp.op0_kind != OpKind.REGISTER:
            return None
        target_reg = full(jmp.op0_register)
        # Walk back through the straight-line predecessors (by address) of this block.
        prev = self._predecessors(fn, jmp.ip, 16)
        add = load = movzx = cmp = None
        base_reg = None
        index_regs = set()  # the table index and the registers it was copied from
        imms = (OpKind.IMMEDIATE8, OpKind.IMMEDIATE32, OpKind.IMMEDIATE8TO32, OpKind.IMMEDIATE8TO64,
                OpKind.IMMEDIATE32TO64)
        for ins in prev:
            m = ins.mnemonic
            if add is None and m == Mnemonic.ADD and ins.op0_kind == OpKind.REGISTER and \
                    full(ins.op0_register) == target_reg and ins.op1_kind == OpKind.REGISTER:
                add = ins
                base_reg = full(ins.op1_register)
            elif add is not None and load is None and m in (Mnemonic.MOV, Mnemonic.MOVSXD) and \
                    ins.op0_kind == OpKind.REGISTER and full(ins.op0_register) == target_reg and \
                    ins.op1_kind == OpKind.MEMORY and ins.memory_index_scale == 4 and \
                    full(ins.memory_base) == base_reg:
                load = ins
                index_regs.add(full(ins.memory_index))
            elif load is not None and movzx is None and cmp is None and m == Mnemonic.MOVZX and \
                    ins.op0_kind == OpKind.REGISTER and full(ins.op0_register) in index_regs and \
                    ins.op1_kind == OpKind.MEMORY and ins.memory_index_scale == 1 and \
                    base_reg in (full(ins.memory_base), full(ins.memory_index)):
                movzx = ins
                other = full(ins.memory_index) if full(ins.memory_base) == base_reg else full(ins.memory_base)
                index_regs = {other}
            elif load is not None and cmp is None and m in (Mnemonic.MOV, Mnemonic.MOVSXD, Mnemonic.MOVZX) and \
                    ins.op0_kind == OpKind.REGISTER and full(ins.op0_register) in index_regs and \
                    ins.op1_kind == OpKind.REGISTER:
                index_regs.add(full(ins.op1_register))
            elif load is not None and cmp is None and m == Mnemonic.CMP and ins.op0_kind == OpKind.REGISTER and \
                    ins.op1_kind in imms and full(ins.op0_register) in index_regs:
                cmp = ins
        if not (add and load):
            return None
        table = load.memory_displacement & 0xFFFFFFFF
        if movzx:
            if not cmp:
                return None
            count = (cmp.immediate(1) & 0xFFFFFFFF) + 1
            if count > 4096:
                return None
            index_table = movzx.memory_displacement & 0xFFFFFFFF
            n = max(self.img.data[index_table + i] for i in range(count)) + 1
            targets = [self.base + self.img.u32(table + 4 * i) for i in range(n)]
            return Switch(table, targets, index_table, count)
        if cmp:
            count = (cmp.immediate(1) & 0xFFFFFFFF) + 1
            if count > 4096:
                return None
            targets = [self.base + self.img.u32(table + 4 * i) for i in range(count)]
        else:
            # No bound check (e.g. memcpy's size classes, or bound check in an earlier block): take entries while
            # they point into this function's code (including chained .pdata fragments with the same primary entry).
            r = self.pdata_range(jmp.ip)
            primary = r[2] if r else None
            lo, hi = (self.base + r[0], self.base + r[1]) if r else (jmp.ip - 0x10000, jmp.ip + 0x10000)
            targets = []
            for i in range(1024):
                t = self.base + self.img.u32(table + 4 * i)
                if not self.in_code(t):
                    break
                if primary is not None:
                    tr = self.pdata_range(t)
                    if not tr or tr[2] != primary:
                        break
                elif not (lo <= t < hi):
                    break
                targets.append(t)
            if not targets:
                return None
        if not all(self.in_code(t) for t in targets):
            return None
        return Switch(table, targets)

    def _predecessors(self, fn, va, n):
        """Up to n decoded instructions before va in address order, stopping at a gap."""
        out = []
        addrs = sorted(a for a in fn.insns if a < va)
        cur = va
        for a in reversed(addrs):
            if fn.insns[a].next_ip != cur:
                break
            out.append(fn.insns[a])
            cur = a
            if len(out) == n:
                break
        return out


_FULL = {}


def full(reg):
    """The 64-bit register containing reg (EAX -> RAX)."""
    r = _FULL.get(reg)
    if r is None:
        r = _FULL[reg] = RegisterInfo(reg).full_register
    return r
