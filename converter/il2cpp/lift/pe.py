"""Minimal PE32+ reader for the lifter: the mapped image, sections, exports, imports, relocations and .pdata."""
import struct
from dataclasses import dataclass, field

UNW_FLAG_EHANDLER, UNW_FLAG_UHANDLER, UNW_FLAG_CHAININFO = 1, 2, 4


@dataclass
class Section:
    name: str
    rva: int
    vsize: int
    raw: int
    rawsize: int
    flags: int

    @property
    def executable(self):
        return bool(self.flags & 0x20000000)

    @property
    def writable(self):
        return bool(self.flags & 0x80000000)


@dataclass
class RuntimeFunction:
    begin: int  # RVA
    end: int
    unwind: int  # RVA of UNWIND_INFO
    flags: int = 0
    parent: int = -1  # begin RVA of the primary entry for chained fragments, else -1
    handler: int = 0  # language handler RVA (primary entries only)


@dataclass
class Image:
    path: str
    base: int
    size: int
    entry: int
    data: bytearray  # the image as mapped (SizeOfImage bytes, zero-filled gaps)
    sections: list
    dirs: list
    exports: dict = field(default_factory=dict)  # name -> rva
    imports: dict = field(default_factory=dict)  # IAT slot rva -> (dll, name or #ordinal)
    relocs: set = field(default_factory=set)  # RVAs of 64-bit absolute relocation targets
    functions: list = field(default_factory=list)  # RuntimeFunction, sorted by begin

    def u8(self, rva):
        return self.data[rva]

    def u32(self, rva):
        return struct.unpack_from("<I", self.data, rva)[0]

    def i32(self, rva):
        return struct.unpack_from("<i", self.data, rva)[0]

    def u64(self, rva):
        return struct.unpack_from("<Q", self.data, rva)[0]

    def section_of(self, rva):
        for s in self.sections:
            if s.rva <= rva < s.rva + max(s.vsize, s.rawsize):
                return s
        return None

    def is_code(self, rva):
        s = self.section_of(rva)
        return bool(s and s.executable)

    def cstr(self, rva):
        end = self.data.index(0, rva)
        return self.data[rva:end].decode("latin-1")


def load(path):
    raw = open(path, "rb").read()
    pe = struct.unpack_from("<I", raw, 0x3C)[0]
    if raw[pe:pe + 4] != b"PE\0\0":
        raise ValueError("not a PE file")
    nsec, = struct.unpack_from("<H", raw, pe + 6)
    optsize, = struct.unpack_from("<H", raw, pe + 20)
    opt = pe + 24
    if struct.unpack_from("<H", raw, opt)[0] != 0x20B:
        raise ValueError("not PE32+")
    entry, = struct.unpack_from("<I", raw, opt + 16)
    base, = struct.unpack_from("<Q", raw, opt + 24)
    size, = struct.unpack_from("<I", raw, opt + 56)
    hdrsize, = struct.unpack_from("<I", raw, opt + 60)
    ndirs, = struct.unpack_from("<I", raw, opt + 108)
    dirs = [struct.unpack_from("<II", raw, opt + 112 + 8 * i) for i in range(ndirs)]
    sections = []
    for i in range(nsec):
        o = opt + optsize + 40 * i
        name = raw[o:o + 8].rstrip(b"\0").decode("latin-1")
        vsize, rva, rawsize, rawptr = struct.unpack_from("<IIII", raw, o + 8)
        flags, = struct.unpack_from("<I", raw, o + 36)
        sections.append(Section(name, rva, vsize, rawptr, rawsize, flags))
    data = bytearray(size)
    data[:hdrsize] = raw[:hdrsize]
    for s in sections:
        n = min(s.rawsize, s.vsize) if s.vsize else s.rawsize
        data[s.rva:s.rva + n] = raw[s.raw:s.raw + n]
    img = Image(path, base, size, entry, data, sections, dirs)
    _exports(img)
    _imports(img)
    _relocs(img)
    _pdata(img)
    return img


def _exports(img):
    rva, size = img.dirs[0]
    if not rva:
        return
    nnames, funcs, names, ords = struct.unpack_from("<IIII", img.data, rva + 24)
    for i in range(nnames):
        name = img.cstr(img.u32(names + 4 * i))
        ordinal = struct.unpack_from("<H", img.data, ords + 2 * i)[0]
        img.exports[name] = img.u32(funcs + 4 * ordinal)


def _imports(img):
    rva, size = img.dirs[1]
    while rva and img.u32(rva + 12):
        dll = img.cstr(img.u32(rva + 12))
        lookup = img.u32(rva) or img.u32(rva + 16)
        iat = img.u32(rva + 16)
        i = 0
        while True:
            entry = img.u64(lookup + 8 * i)
            if not entry:
                break
            name = f"#{entry & 0xFFFF}" if entry >> 63 else img.cstr((entry & 0x7FFFFFFF) + 2)
            img.imports[iat + 8 * i] = (dll, name)
            i += 1
        rva += 20


def _relocs(img):
    rva, size = img.dirs[5]
    end = rva + size
    while rva < end:
        page, block = struct.unpack_from("<II", img.data, rva)
        if not block:
            break
        for i in range((block - 8) // 2):
            e, = struct.unpack_from("<H", img.data, rva + 8 + 2 * i)
            if e >> 12 == 10:  # IMAGE_REL_BASED_DIR64
                img.relocs.add(page + (e & 0xFFF))
        rva += block


def _pdata(img):
    rva, size = img.dirs[3]
    entries = {}
    for i in range(size // 12):
        b, e, u = struct.unpack_from("<III", img.data, rva + 12 * i)
        if not b:
            continue
        entries[b] = RuntimeFunction(b, e, u)
    for f in entries.values():
        f.flags = img.u8(f.unwind) >> 3
    for f in entries.values():
        info = f.unwind
        flags = f.flags
        count = img.u8(info + 2)
        tail = info + 4 + 2 * ((count + 1) & ~1)
        if flags & UNW_FLAG_CHAININFO:
            parent_begin = img.u32(tail)
            # Follow chains to the primary entry.
            seen = 0
            while parent_begin in entries and entries[parent_begin].flags & UNW_FLAG_CHAININFO and seen < 64:
                pinfo = entries[parent_begin].unwind
                pcount = img.u8(pinfo + 2)
                parent_begin = img.u32(pinfo + 4 + 2 * ((pcount + 1) & ~1))
                seen += 1
            f.parent = parent_begin
        elif flags & (UNW_FLAG_EHANDLER | UNW_FLAG_UHANDLER):
            f.handler = img.u32(tail)
    img.functions = sorted(entries.values(), key=lambda f: f.begin)
