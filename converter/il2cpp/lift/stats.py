"""Discover functions and count the instruction forms the lifter must cover: python stats.py GameAssembly.dll"""
import collections
import sys
import time

from iced_x86 import Code, Mnemonic, OpKind

import cfg
import pe

CODE = {v: k for k, v in vars(Code).items() if not k.startswith("_")}
MNEM = {v: k for k, v in vars(Mnemonic).items() if not k.startswith("_")}

t = time.time()
img = pe.load(sys.argv[1])
prog = cfg.Program(img)
funcs = prog.find_entries()
n = sum(len(f.insns) for f in funcs.values())
print(f"{len(funcs)} functions, {n} instructions ({time.time() - t:.1f} s)")
print(f"switches {sum(len(f.switches) for f in funcs.values())}, unresolved indirect jumps/targets "
      f"{sum(len(f.unresolved) for f in funcs.values())}")
codes = collections.Counter()
mnems = collections.Counter()
for f in funcs.values():
    for ins in f.insns.values():
        codes[ins.code] += 1
        mnems[ins.mnemonic] += 1
print(f"{len(mnems)} mnemonics, {len(codes)} opcode forms")
for m, c in mnems.most_common():
    print(f"  {MNEM[m]:12} {c}")
unres = collections.Counter()
for f in funcs.values():
    for va in f.unresolved:
        ins = f.insns.get(va)
        unres[prog.img and (CODE[ins.code] if ins else "target-outside-code")] += 1
print("unresolved:", unres.most_common(10))
