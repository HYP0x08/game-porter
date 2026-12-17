# lift: x86-64 → C lifter for `GameAssembly.dll` (Route 2A)

Translates an IL2CPP game's Windows `GameAssembly.dll` into portable C, one C function per guest function. The
converter runs it for every IL2CPP game ([`gameport/il2cpp.py`](../../gameport/il2cpp.py)). The same C compiles for
x86_64 (pehost's test bench under Rosetta) and for arm64: `GameAssembly.dylib` inside the Mac UnityPlayer, with
[`../pehost`](../pehost/README.md) as its runtime. The numbers below are from Lantern Run, the game it was developed
on (Unity 6000.3, a 9 MB DLL).

## Run

The converter runs the lifter itself. Its environment is set up once by `zsh setup.sh` in the repository root, or by
`zsh converter/helpers/setup_il2cpp.sh` alone (iced-x86, pinned by hash in [`requirements.txt`](requirements.txt), into
`tools/il2cpp/venv`). By hand, from the repository root:

```sh
# writes <output folder>/{lifted.h, lifted_NNN.c, lifted_table.c, lift_report.txt}
tools/il2cpp/venv/bin/python converter/il2cpp/lift/lift.py "<Windows game>/GameAssembly.dll" "<output folder>"

# the instruction tests: lifted C against expected values and, with Rosetta, against the original x86 code
(cd converter/il2cpp/lift && ../../../tools/il2cpp/venv/bin/python -m unittest test_sem)
```

## Files

| File | What it does |
|---|---|
| `pe.py` | PE32+ reader: sections, exports, imports, base relocations, `.pdata` (chained entries resolved to their parent) |
| `cfg.py` | Function discovery and per-function control flow (see below) |
| `sem.py` | Instruction semantics: each x86-64 instruction as C statements |
| `lift.py` | Driver: writes the C files, the entry table and `lift_report.txt` |
| `eh.py` | Exception metadata: FH4 catch continuations, FH3, `__C_specific_handler` scope tables; which handler is which, without symbols |
| `rt/lift_rt.h` | What the generated C needs: `cpu_t`, memory macros, flag and SSE helpers, the runtime interface |
| `stats.py` | Discovery statistics |
| `test_sem.py` | Instruction tests (above) |

## Design

- **Functions.** Entries come from `.pdata` (primary entries and funclets), exports, the entry point, relocated pointers
  into code (vtables, method tables), direct call targets and `lea`-taken code addresses, iterated to a fixed point.
  A function's body is what recursive descent reaches from its entry; a jump to another entry is a tail call. This
  finds 28,997 functions (more than the 23,189 `.pdata` functions: funclets, call targets, table entries and the
  places exceptions resume at count).
- **Switch tables** (MSVC's `mov r32, [base + idx*4 + table]; add r64, base; jmp r64`, optionally behind a byte index
  table) are read as data: 269 tables, each a C `switch` over target labels.
- **Registers and flags.** `void F_<va>(cpu_t *restrict c)` keeps the guest registers in C locals and writes them back
  to `c` only around calls and returns. Flags are C locals: the Windows x64 ABI never passes flags across calls, and a
  condition is computed from the last flag-setting instruction where possible (`cmp a, b; jl` → `(int64_t)a < b`), so
  the compiler drops unused flag math.
- **Memory** is identity-mapped: guest pointers are host pointers. Every guest address the code names is relative to
  the load base (`IMG + rva`): on Apple Silicon the DLL's preferred base 0x180000000 lies in the dyld shared region,
  so pehost relocates the image.
- **Calls** push the guest return address on the guest stack like `call` does and check after the callee returns that
  it came back there (`c->rip`). `gs:` accesses read the guest TEB (`c->teb`).
- **Exceptions.** Where code resumes after an exception (FH4 catch continuations, `__except` targets) is read from
  the handler data (`eh.py`) and made a function entry. A function covered by a catching handler starts with a resume
  point (`LIFT_RESUME_POINT`, a `_setjmp`); the native unwinder `longjmp`s to it and continues at the continuation,
  whose `ret` ends that function's call. 3,099 functions have one.
- **Memory ordering.** Integer loads and stores other threads may see (all but rsp-based and `gs:` operands) are
  emitted as `RH`/`WH`. With `LIFT_TSO` (always on in the converter) they keep x86's TSO order on arm64:
  load-acquire `LDAPR` and store-release `STLR`; an access crossing a 16-byte boundary becomes a plain access with a
  fence. `lock`-prefixed instructions are sequentially consistent atomics.
- **CPUID** is masked to SSE2/SSE3, POPCNT and CMPXCHG16B, so the CRT and baselib take their SSE2 paths; the AVX/FMA
  variants keep no semantics.

`lift_report.txt` lists what has no semantics: 1.4% of instruction sites, 91% of them `int3` (padding and breaks after
calls that do not return), 310 `int 29h` (`__fastfail`), the rest AVX/FMA paths behind the CPUID mask. Reaching one
stops the native build with a report; the bench falls back to the original instruction.

## Not done yet

- TSO for 128-bit SSE accesses and `rep movs`/`stos` (plain; used for bulk copies).
- AVX/x87 semantics (unreachable with the CPUID mask) and `int3`/`__fastfail` as Windows exceptions.
