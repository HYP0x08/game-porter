#!/usr/bin/env python3
"""Rewrite public-HLSLcc (2020) Metal output into the Unity 6 conventions seen in real Unity 6 Mac builds.

Usage: python3 -m gameport.fixups <in.metal> <out.metal>
- Fragment output remap: macro table XLT_REMAP_O -> function constant rp_output_remap_mask (index 1).
- Vertex position gets [[ position, invariant ]].
- The fma fallback macro is dropped (Unity 6 output has none; Apple GPUs have fma).
Also works around a 2020 HLSLcc bug: 16-bit integer vectors assigned through a 32-bit constructor,
e.g. `u_xlatu16_4.xzw = uint3(...)`, which Metal rejects; the constructor is made 16-bit (`ushort3`).
"""
import re
import sys


def fix(src):
    src = src.replace("\n#if !(__HAVE_FMA__)\n#define fma(a,b,c) ((a) * (b) + (c))\n#endif\n\n", "")
    used = sorted({int(n) for n in re.findall(r"color\(xlt_remap_o\[(\d+)\]\)", src)})
    remap = "constant uint32_t rp_output_remap_mask [[ function_constant(1) ]];\n" + "".join(
        f"constant const uint rp_output_remap_{n} = (rp_output_remap_mask >> {4 * n}) & 0xF;\n" for n in used)
    src = src.replace("#ifndef XLT_REMAP_O\n\t#define XLT_REMAP_O {0, 1, 2, 3, 4, 5, 6, 7}\n#endif\n"
                      "constexpr constant uint xlt_remap_o[] = XLT_REMAP_O;\n", remap)
    src = re.sub(r"color\(xlt_remap_o\[(\d+)\]\)", r"color(rp_output_remap_\1)", src)
    # only the vertex output struct member; a fragment's [[ position ]] input parameter must stay as is
    src = re.sub(r"(struct Mtl_VertexOut\n\{.*?)\[\[ position \]\]", r"\1[[ position, invariant ]]", src, count=1, flags=re.S)
    src = re.sub(r"^(\s*u_xlatu16_\d+(?:\.[xyzw]+)?\s*=\s*)uint([234])\(", r"\1ushort\2(", src, flags=re.M)
    src = re.sub(r"^(\s*u_xlati16_\d+(?:\.[xyzw]+)?\s*=\s*)int([234])\(", r"\1short\2(", src, flags=re.M)
    return src


if __name__ == "__main__":
    open(sys.argv[2], "w").write(fix(open(sys.argv[1]).read()))
