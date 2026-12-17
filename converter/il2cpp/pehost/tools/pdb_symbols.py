#!/usr/bin/env python3
"""Write a sorted symbol map (RVA, size, name) for a PE image from its PDB.

Used by pehost to name crash and trap addresses in GameAssembly.dll. Reads the PDB's MSF container, the DBI stream's
module list (S_GPROC32 / S_LPROC32 records give function starts and sizes, including static functions) and the public
symbol records (S_PUB32). Segment numbers map to the PE's own section table.

    python3 pdb_symbols.py GameAssembly.dll GameAssembly.pdb out.syms

Output lines: "<rva hex> <size hex> <name>", sorted by RVA, one per function (procedures win over publics at the
same RVA). MSVC-decorated names are shortened to "Scope::Name" (no full demangler on macOS).
"""

from __future__ import annotations

import struct
import sys
from pathlib import Path

MSF_MAGIC = b"Microsoft C/C++ MSF 7.00\r\n\x1aDS\x00\x00\x00"
S_PUB32 = 0x110E
S_LPROC32 = 0x110F
S_GPROC32 = 0x1110
S_LPROC32_ID = 0x1146
S_GPROC32_ID = 0x1147


class Msf:
    def __init__(self, data: bytes) -> None:
        if data[: len(MSF_MAGIC)] != MSF_MAGIC:
            raise ValueError("not an MSF 7.0 PDB")
        self.data = data
        self.block_size, _fpm, _nblocks, dir_bytes, _unk, block_map = struct.unpack_from("<6I", data, 32)
        n_dir_blocks = -(-dir_bytes // self.block_size)
        dir_block_ids = struct.unpack_from(f"<{n_dir_blocks}I", data, block_map * self.block_size)
        directory = b"".join(self._block(b) for b in dir_block_ids)[:dir_bytes]
        n_streams = struct.unpack_from("<I", directory, 0)[0]
        sizes = struct.unpack_from(f"<{n_streams}I", directory, 4)
        pos = 4 + 4 * n_streams
        self.streams: list[tuple[int, tuple[int, ...]]] = []
        for size in sizes:
            if size == 0xFFFFFFFF:
                self.streams.append((0, ()))
                continue
            n = -(-size // self.block_size)
            self.streams.append((size, struct.unpack_from(f"<{n}I", directory, pos)))
            pos += 4 * n

    def _block(self, index: int) -> bytes:
        return self.data[index * self.block_size : (index + 1) * self.block_size]

    def stream(self, index: int) -> bytes:
        size, blocks = self.streams[index]
        return b"".join(self._block(b) for b in blocks)[:size]


def pe_sections(pe: bytes) -> list[int]:
    """Virtual addresses of the PE's sections, in order (PDB segment n = entry n-1)."""
    pe_off = struct.unpack_from("<I", pe, 0x3C)[0]
    n_sections, opt_size = struct.unpack_from("<H12xH", pe, pe_off + 6)
    sec = pe_off + 24 + opt_size
    return [struct.unpack_from("<I", pe, sec + 40 * i + 12)[0] for i in range(n_sections)]


def short_name(name: str) -> str:
    """'?Name@Scope@@YAXXZ' -> 'Scope::Name'; other names unchanged."""
    if not name.startswith("?") or name.startswith("??"):
        return name
    body = name[1:].split("@@", 1)[0]
    parts = [p for p in body.split("@") if p]
    return "::".join(reversed(parts)) if parts else name


def _records(data: bytes, start: int, end: int):
    pos = start
    while pos + 4 <= end:
        length, kind = struct.unpack_from("<HH", data, pos)
        if length < 2:
            break
        yield kind, pos + 4, pos + 2 + length
        pos += 2 + length


def _cstr(data: bytes, pos: int) -> str:
    end = data.index(b"\x00", pos)
    return data[pos:end].decode("utf-8", "replace")


def read_symbols(pe: bytes, pdb: bytes) -> list[tuple[int, int, str]]:
    msf = Msf(pdb)
    sections = pe_sections(pe)
    dbi = msf.stream(3)
    (_sig, _ver, _age, _gsi, _build, _psi, _dllver, sym_record_stream, _rbld, mod_info_size) = struct.unpack_from(
        "<iIIHHHHHHi", dbi, 0
    )

    def rva(segment: int, offset: int) -> int | None:
        if 1 <= segment <= len(sections):
            return sections[segment - 1] + offset
        return None

    procs: dict[int, tuple[int, str]] = {}
    pos, end = 64, 64 + mod_info_size
    while pos + 64 <= end:
        mod_stream, sym_bytes = struct.unpack_from("<HI", dbi, pos + 34)
        name_pos = pos + 64
        mod_name_end = dbi.index(b"\x00", name_pos)
        obj_name_end = dbi.index(b"\x00", mod_name_end + 1)
        pos = (obj_name_end + 1 + 3) & ~3
        if mod_stream == 0xFFFF or sym_bytes <= 4:
            continue
        data = msf.stream(mod_stream)
        for kind, body, _rec_end in _records(data, 4, min(sym_bytes, len(data))):
            if kind in (S_GPROC32, S_LPROC32, S_GPROC32_ID, S_LPROC32_ID):
                code_size, = struct.unpack_from("<I", data, body + 12)
                offset, segment = struct.unpack_from("<IH", data, body + 28)
                start = rva(segment, offset)
                if start is not None:
                    procs.setdefault(start, (code_size, _cstr(data, body + 35)))

    publics: dict[int, str] = {}
    if sym_record_stream != 0xFFFF:
        data = msf.stream(sym_record_stream)
        for kind, body, _rec_end in _records(data, 0, len(data)):
            if kind == S_PUB32:
                _flags, offset, segment = struct.unpack_from("<IIH", data, body)
                start = rva(segment, offset)
                if start is not None:
                    publics.setdefault(start, _cstr(data, body + 10))

    out = {start: (size, short_name(name)) for start, (size, name) in procs.items()}
    for start, name in publics.items():
        out.setdefault(start, (0, short_name(name)))
    return sorted((start, size, name) for start, (size, name) in out.items())


def main(argv: list[str]) -> int:
    if len(argv) != 4:
        print(__doc__.strip().splitlines()[0], file=sys.stderr)
        print("usage: pdb_symbols.py IMAGE.dll IMAGE.pdb OUT.syms", file=sys.stderr)
        return 2
    symbols = read_symbols(Path(argv[1]).read_bytes(), Path(argv[2]).read_bytes())
    out = Path(argv[3])
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text("".join(f"{start:x} {size:x} {name}\n" for start, size, name in symbols))
    sized = sum(1 for _, size, _ in symbols if size)
    print(f"{len(symbols)} symbols ({sized} with sizes) -> {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
