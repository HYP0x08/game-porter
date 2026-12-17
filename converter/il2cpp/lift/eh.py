"""Where code resumes after an exception: catch continuations (FH4) and __except targets (SEH scope tables).

Execution reaches these addresses only through the unwinder (RtlUnwindEx / the catch-block callback), never by a jump
the control-flow walk can see, so the lifter makes each one a function entry: the native runtime resumes there by
calling it with the restored registers (see pehost/src/native_eh.c).

FH4 (MSVC's __CxxFrameHandler4) stores its tables compressed (vcruntime's ehdata4_export.h): a header byte, then
fields that are present only when the header says so. Unsigned numbers use a variable-length code whose low bits in
the first byte give the length; image-relative offsets are plain little-endian int32.
"""
import struct

_NEG_LEN = [1, 2, 1, 3, 1, 2, 1, 4, 1, 2, 1, 3, 1, 2, 1, 5]
_SHIFT = [25, 18, 25, 11, 25, 18, 25, 4, 25, 18, 25, 11, 25, 18, 25, 0]


class Reader:
    def __init__(self, data, pos):
        self.data, self.pos = data, pos

    def u8(self):
        v = self.data[self.pos]
        self.pos += 1
        return v

    def unsigned(self):  # FH4::ReadUnsigned
        lb = self.data[self.pos] & 0xF
        end = self.pos + _NEG_LEN[lb]
        v = struct.unpack_from("<I", self.data, end - 4)[0] >> _SHIFT[lb]
        self.pos = end
        return v

    def int32(self):  # FH4::ReadInt
        v = struct.unpack_from("<i", self.data, self.pos)[0]
        self.pos += 4
        return v


def handler_data(img, f):
    """RVA of the language-specific data after the handler RVA in f's UNWIND_INFO."""
    count = img.u8(f.unwind + 2)
    return f.unwind + 4 + 2 * ((count + 1) & ~1) + 4


def fh4_continuations(img, func_info, function_start):
    """Continuation RVAs named in one FH4 FuncInfo4 (catch handlers that carry them in metadata)."""
    r = Reader(img.data, func_info)
    header = r.u8()
    is_catch, separated, bbt, unwind_map, try_map = (header >> i & 1 for i in range(5))
    if bbt:
        r.unsigned()
    if unwind_map:
        r.int32()
    disp_try = r.int32() if try_map else 0
    out = set()
    if not disp_try:
        return out
    t = Reader(img.data, disp_try)
    for _ in range(t.unsigned()):
        t.unsigned(), t.unsigned(), t.unsigned()  # tryLow, tryHigh, catchHigh
        h = Reader(img.data, t.int32())  # dispHandlerArray
        for _ in range(h.unsigned()):
            hh = h.u8()
            adjectives, disp_type, disp_catch_obj, cont_is_rva = (hh >> i & 1 for i in range(4))
            cont_count = hh >> 4 & 3
            if adjectives:
                h.unsigned()
            if disp_type:
                h.int32()
            if disp_catch_obj:
                h.unsigned()
            h.int32()  # dispOfHandler
            for _ in range(cont_count):
                out.add(h.int32() if cont_is_rva else function_start + h.unsigned())
    return out


def seh_targets(img, data_rva):
    """__except targets in a __C_specific_handler scope table (JumpTarget != 0; 0 marks a __finally)."""
    out = set()
    count = img.u32(data_rva)
    if count > 4096:
        return out
    for i in range(count):
        begin, end, handler, target = struct.unpack_from("<IIII", img.data, data_rva + 4 + 16 * i)
        if target:
            out.add(target)
    return out


def _try(fn, *args):
    try:
        return fn(*args)
    except (struct.error, IndexError):
        return None


FH3_MAGIC = (0x19930520, 0x19930521, 0x19930522)


def classify(img):
    """Handler RVA -> "fh4", "fh3", "seh" or None (e.g. a GS-cookie check), from whether every function's handler
    data parses as that kind and names only code addresses. No symbols needed (shipped games have no PDB). FH3
    (__CxxFrameHandler3, __GSHandlerCheck_EH) starts with a magic number; its catch funclets return the continuation
    in rax (`lea rax, [rip+X]`), which the lifter already makes an entry."""
    by_handler = {}
    for f in img.functions:
        if f.handler:
            by_handler.setdefault(f.handler, []).append(f)
    code = lambda rva: img.is_code(rva)
    kinds = {}
    for h, funcs in by_handler.items():
        def fh4_ok(f):
            fi = img.u32(handler_data(img, f))
            sec = img.section_of(fi)
            if not fi or sec is None or sec.executable:
                return False
            conts = _try(fh4_continuations, img, fi, f.begin)
            return conts is not None and all(code(c) for c in conts)

        def seh_ok(f):
            d = handler_data(img, f)
            n = img.u32(d)
            if not 1 <= n <= 64:
                return False
            for i in range(n):
                b, e, hd, t = struct.unpack_from("<IIII", img.data, d + 4 + 16 * i)
                if not (code(b) and b < e and (code(t) or t == 0) and (hd <= 1 or code(hd))):
                    return False
            return True

        def fh3_ok(f):
            fi = img.u32(handler_data(img, f))
            return img.section_of(fi) is not None and img.u32(fi) in FH3_MAGIC

        if all(seh_ok(f) for f in funcs):
            kinds[h] = "seh"
        elif all(fh3_ok(f) for f in funcs):
            kinds[h] = "fh3"
        elif all(fh4_ok(f) for f in funcs):
            kinds[h] = "fh4"
        else:
            kinds[h] = None
    return kinds


def continuations(img):
    """Every resume address (RVA) the image's exception metadata names: {"fh4": set, "seh": set}, and the handler
    classification."""
    kinds = classify(img)
    by_kind = {"fh4": set(), "seh": set()}
    for f in img.functions:
        k = kinds.get(f.handler)
        if k == "fh4":
            by_kind["fh4"] |= fh4_continuations(img, img.u32(handler_data(img, f)), f.begin)
        elif k == "seh":
            by_kind["seh"] |= seh_targets(img, handler_data(img, f))
    return by_kind, kinds
