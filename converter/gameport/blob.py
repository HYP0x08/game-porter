"""Unity program blob entries: versions and layout helpers shared by the translator and the Metal writer."""
import struct

VERSION = 202012090        # Unity 6000.x program/parameter entries
VERSION_2020 = 201806140   # Unity 2020.3 program entries (parameters follow the input map, no version)


def entry_version(entry):
    return struct.unpack_from("<I", entry, 0)[0]


def split_program(entry):
    """-> (keyword bytes, code, tail) of a Unity program entry. 2020.3 entries have two keyword lists
    (global, local); 6000.x entries one."""
    p = 24
    for _ in range(2 if entry_version(entry) == VERSION_2020 else 1):
        (nkw,) = struct.unpack_from("<I", entry, p)
        p += 4
        for _ in range(nkw):
            (n,) = struct.unpack_from("<I", entry, p)
            p += 4 + ((n + 3) & ~3)
    keywords = entry[24:p]
    (codelen,) = struct.unpack_from("<I", entry, p)
    code = entry[p + 4:p + 4 + codelen]
    tail = entry[(p + 4 + codelen + 3) & ~3:]
    return keywords, code, tail


def entry_param_bytes(entry):
    """2020.3: the parameter record stored after the input map, returned with a version prefix so
    parse_params/canonical_params can read it like a 6000.x record."""
    _kw, _code, tail = split_program(entry)
    _mask, n = struct.unpack_from("<II", tail, 0)
    return struct.pack("<I", VERSION) + tail[8 + 8 * n:]
