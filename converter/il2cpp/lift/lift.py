"""Lift a Windows x86-64 DLL to C: python lift.py GameAssembly.dll OUT_DIR [--per-file N] [--only VA,...]

Writes OUT_DIR/lifted.h, lifted_NNN.c (one C function per guest function) and lifted_table.c (entry table, which
entries can be patched on the Rosetta bench, fallback sites), plus lift_report.txt (coverage).
"""
import argparse
import collections
import os
import sys
import time

import cfg
import pe
import sem


def patchable(prog, fn, targets):
    """True when a 5-byte jmp can replace the entry: >= 5 bytes of this function's code, nothing jumps inside them."""
    entry = fn.entry
    covered = 0
    va = entry
    while covered < 5:
        ins = fn.insns.get(va)
        if ins is None:
            return False
        covered += ins.len
        va = ins.next_ip
    return not any(t in targets for t in range(entry + 1, entry + 5))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("dll")
    ap.add_argument("out")
    ap.add_argument("--per-file", type=int, default=400)
    args = ap.parse_args()
    t0 = time.time()
    img = pe.load(args.dll)
    prog = cfg.Program(img)
    funcs = prog.find_entries()
    entries = sorted(funcs)
    index_of = {va: i for i, va in enumerate(entries)}
    print(f"{len(entries)} functions, {sum(len(f.insns) for f in funcs.values())} instructions "
          f"({time.time() - t0:.1f} s)")
    targets = set()
    for f in funcs.values():
        targets |= f.leaders
    os.makedirs(args.out, exist_ok=True)
    reasons = collections.Counter()
    sites = []  # (va, reason)
    total_fallbacks = 0
    shards = []
    for s in range(0, len(entries), args.per_file):
        chunk = entries[s:s + args.per_file]
        parts = ['#include "lifted.h"\n']
        for va in chunk:
            L = sem.Lifter(prog, funcs[va], index_of)
            parts.append(L.emit())
            total_fallbacks += L.fallbacks
        text = "".join(parts)
        for line in text.splitlines():
            if line.startswith("  /* ") and "*/ { SYNC_OUT();" in line:
                reason = line[5:line.index(" */")]
                reasons[reason] += 1
        name = f"lifted_{s // args.per_file:03d}.c"
        path = os.path.join(args.out, name)
        old = open(path).read() if os.path.exists(path) else None
        if old != text:  # keep timestamps of unchanged shards (incremental builds)
            with open(path, "w") as fh:
                fh.write(text)
        shards.append(name)
    # Fallback site table: the VA of each unsupported instruction and why.
    for va in entries:
        fn = funcs[va]
        for a, ins in fn.insns.items():
            h = sem.HANDLERS.get(ins.mnemonic)
            if h is None or (ins.has_lock_prefix and ins.mnemonic not in sem.LOCKABLE):
                sites.append((a, sem._fmt.format(ins).split()[0] if ins else "?"))
    with open(os.path.join(args.out, "lifted.h"), "w") as fh:
        fh.write('#include "lift_rt.h"\n')
        for va in entries:
            fh.write(f"void F_{va:x}(cpu_t *restrict c);\n")
    with open(os.path.join(args.out, "lifted_table.c"), "w") as fh:
        fh.write('#include "lifted.h"\n')
        fh.write(f"const uint32_t lift_nfuncs = {len(entries)};\n")
        fh.write("const uint32_t lift_entry_rva[] = {\n")  # sorted; addresses are relative to the load base
        fh.write(",\n".join(f"0x{va - img.base:x}" for va in entries) + "};\n")
        fh.write("const lift_fn lift_entry_fn[] = {\n")
        fh.write(",\n".join(f"F_{va:x}" for va in entries) + "};\n")
        fh.write("const uint8_t lift_entry_patch[] = {\n")
        fh.write(",".join("1" if patchable(prog, funcs[va], targets) else "0" for va in entries) + "};\n")
        fh.write(f"uint8_t lift_on[{len(entries)}] = {{0}};\nuint64_t lift_counts[{len(entries)}] = {{0}};\n")
        sites.sort()
        fh.write(f"const uint32_t lift_nsites = {len(sites)};\n")
        fh.write("const uint32_t lift_site_rva[] = {" + ",".join(f"0x{a - img.base:x}" for a, _ in sites) + "};\n")
        fh.write("const char *const lift_site_why[] = {" + ",".join(f'"{r}"' for _, r in sites) + "};\n")
    ninsn = sum(len(f.insns) for f in funcs.values())
    report = [f"functions {len(entries)}", f"instructions {ninsn}",
              f"unsupported instruction sites {len(sites)} ({100 * len(sites) / ninsn:.3f}%)",
              f"patchable entries {sum(1 for va in entries if patchable(prog, funcs[va], targets))}",
              "top unsupported:"] + [f"  {c:6} {r}" for r, c in reasons.most_common(40)]
    with open(os.path.join(args.out, "lift_report.txt"), "w") as fh:
        fh.write("\n".join(report) + "\n")
    print("\n".join(report[:5]))
    print(f"wrote {len(shards)} files to {args.out} ({time.time() - t0:.1f} s)")


if __name__ == "__main__":
    sys.exit(main())
