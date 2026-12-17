"""LZ4 block format: decoder, and a literal-only encoder (valid LZ4, never smaller than the input).

lz4_block decodes with macOS's Compression library (libcompression, COMPRESSION_LZ4_RAW) when it is there, ~100x
faster than the pure-Python decoder (_lz4_python), which it falls back to on other systems and for damaged input."""
import ctypes
import ctypes.util

_LZ4_RAW = 0x101  # COMPRESSION_LZ4_RAW: an LZ4 block without the frame


def _load_libcompression():
    try:
        lib = ctypes.CDLL(ctypes.util.find_library("compression") or "/usr/lib/libcompression.dylib")
        fn = lib.compression_decode_buffer
    except (OSError, AttributeError):
        return None
    fn.restype = ctypes.c_size_t
    fn.argtypes = [ctypes.c_void_p, ctypes.c_size_t, ctypes.c_char_p, ctypes.c_size_t, ctypes.c_void_p, ctypes.c_int]
    return fn


_decode_buffer = _load_libcompression()


def lz4_block(src, size):
    if _decode_buffer is not None and size:
        out = ctypes.create_string_buffer(size)
        if _decode_buffer(out, size, bytes(src), len(src), None, _LZ4_RAW) == size:
            return out.raw
    return _lz4_python(src, size)  # also gives the exact error for damaged input


def _lz4_python(src, size):
    out = bytearray()
    i = 0
    while i < len(src):
        token = src[i]; i += 1
        n = token >> 4
        if n == 15:
            while True:
                b = src[i]; i += 1; n += b
                if b != 255:
                    break
        out += src[i:i + n]; i += n
        if i >= len(src):
            break
        off = src[i] | (src[i + 1] << 8); i += 2
        m = token & 15
        if m == 15:
            while True:
                b = src[i]; i += 1; m += b
                if b != 255:
                    break
        m += 4
        start = len(out) - off
        if off == 0 or start < 0:
            raise ValueError(f"lz4 match offset {off} outside the {len(out)} bytes decoded so far")
        if off >= m:
            out += out[start:start + m]
        else:  # the match overlaps what it writes: the last `off` bytes repeat
            out += (out[start:] * (m // off + 1))[:m]
    if len(out) != size:
        raise ValueError(f"lz4 size {len(out)} != {size}")
    return bytes(out)


def lz4_literals(data):
    """A valid LZ4 block holding only literals (no matches): larger than real compression, always correct."""
    n = len(data)
    if n < 15:
        return bytes([n << 4]) + data
    out = bytearray([0xF0])
    rest = n - 15
    while rest >= 255:
        out.append(255)
        rest -= 255
    out.append(rest)
    return bytes(out) + data
