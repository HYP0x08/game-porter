# pehost: run IL2CPP's Windows `GameAssembly.dll` on a Mac (Route 2A)

pehost maps an IL2CPP game's Windows x86-64 `GameAssembly.dll` and binds its imports to Mac stand-ins (KERNEL32,
baselib and others; Lantern Run's DLL has 209). On Apple Silicon only the DLL's lifted C runs ([`../lift`](../lift/README.md)); its machine code
is data.

[`gameport/il2cpp.py`](../../gameport/il2cpp.py) compiles it together with the lifted C into `GameAssembly.dylib`, which
Unity's Mac IL2CPP player loads in place of its own. `zsh setup.sh` in the repository root sets up what that needs; there
is nothing to build here by hand.

The same sources can also be built as test programs around `main.c`, which starts the DLL itself (`DllMain`,
`il2cpp_init`, some managed checks for the game it was written with, Lantern Run):

| | Converter (`PH_LIB=1`, arm64) | Native test program (arm64) | Bench (x86_64, Rosetta) |
|---|---|---|---|
| DLL code | lifted C | lifted C | its machine code, or lifted C per function (`PEHOST_LIFT`) |
| Who calls the DLL | Unity's Mac player, through the `il2cpp_*` exports | `main.c` | `main.c` |

This repository has no build script for the two test programs, because the checks in `main.c` need that game's files.

## Environment

| Variable | Effect |
|---|---|
| `PEHOST_TRACE=1` | log every stand-in call (native: every bridge call with its first four arguments and caller; dylib: also every `il2cpp_*` call and every call into Mac code) |
| `PEHOST_TRACE_ICALLS=1` | dylib: log each engine icall's signature when it is first called |
| `PEHOST_TRAPS=continue` | an unimplemented import returns 0 instead of stopping |
| `PEHOST_LIST_TRAPS=1` | list the imports bound to traps |
| `PEHOST_TRACE_EH=1` | log each frame the exception dispatcher and unwinder visit (bench) |
| `PEHOST_LIFT=all\|none\|N-M\|0xVA,...` | bench: which lifted functions replace the original code (default none) |
| `PEHOST_LIFT_EXCLUDE=0xVA,...` | bench: keep these native |
| `PEHOST_LIFT_REPORT=1` | count the lifted functions that ran (bench: also fallbacks and calls into unlifted code) |
| `PEHOST_TIMEOUT=N` | test programs: stop after N seconds (default 120) |
| `LIFT_TSO=0` | arm64 builds: plain loads and stores instead of x86 memory ordering |
| `PEHOST_DLL=path`, `PEHOST_SYMBOLS=file` | dylib: the Windows DLL (default: `GameAssembly.dll` beside the dylib); symbol map for reports |

## Sources

| File | Contents |
|---|---|
| `src/pehost.h` | Windows types, the stand-in registry (`WIN(dll, ret, name, params...)`), `GCALL`, shared declarations |
| `src/main.c` | Test programs: startup, `il2cpp_init`, the managed checks |
| `src/lib.c` | Dylib: lazy start on the first `il2cpp_*` call, player-thread adoption, guest stacks carved from player stacks, the hand-written exports (paths, icall registration) |
| `src/foreign.c` | arm64: DLL code calling Mac code; icall signatures from the DLL's metadata, libffi calls; integer calls for callbacks |
| `src/pe.c` | PE loader (relocation, imports, TLS), symbols from `tools/pdb_symbols.py` |
| `src/teb.c` | TEB/PEB, logging, last error, handles |
| `src/k32_*.c`, `baselib.c`, `other_dlls.c` | Stand-ins: memory, files, threads and suspension, sync, NLS, process |
| `src/seh.c`, `src/except.c` | `.pdata` lookup and virtual unwind; exception dispatch and unwind (bench) |
| `src/native_eh.c` | arm64: exception dispatch and unwind on the guest state, resuming lifted functions (`longjmp`) |
| `src/crash.c` | Crash reports and traps for unimplemented imports |
| `src/lift_host.c` | Bench: mixed-mode runtime (patched entries, shadow stacks, fallback to the original code) |
| `src/native.c` | arm64: dispatch, `GCALL`, synthetic CPUID, guest-state stand-ins (`RtlCaptureContext`), reports |
| `src/steam.c`, `src/steam_bridge.c` | arm64: the game's Steam calls to the Mac Steam library, with structs and callbacks repacked between Windows' and macOS's layouts |
| `tools/gen_bridges.py` | Writes the arm64 bridges from the `WIN()` declarations (stops on float, struct or variadic parameters) |
| `tools/gen_api.py` | Writes the dylib's `il2cpp_*` exports from Unity's `il2cpp-api-functions.h` |
| `tools/pdb_symbols.py` | Symbol map from `GameAssembly.pdb` |

## Native notes

- **Stacks and the collector.** A thread pehost starts gets one mapping: its guest stack directly above its host
  stack. A player thread (dylib) keeps its own stack: at its outermost call into the DLL the guest stack is carved
  below the player's frames and the lifted frames run below that. Either way a suspended thread's range, from the
  suspend handler's host sp up to the stack top, covers the lifted frames, the registers the signal saved, the
  guest frames and (player threads) the player's frames.
- **Pages.** Arm64 pages are 16 KB, Windows pages 4 KB: `VirtualProtect` keeps 4 KB bookkeeping and gives each host
  page the most permissive protection of its four Windows pages. Nothing is mapped executable.
- **Known folders.** The test programs set `PEHOST_HOME`, a scratch home with Windows' layout. Without it (a converted
  game) they map where a Mac Mono build would look: AppData to `~/.config`, LocalAppData to `~/.local/share`,
  Documents and the profile to `~`, ProgramData to `/usr/share`.
- **Thread exit.** When a player thread exits, `DllMain(THREAD_DETACH)` and the FLS callbacks run, as on Windows:
  il2cpp signals an attached thread's exit event from them, and `il2cpp_shutdown` waits for it.
- **Windows behaviour the game can see.** The class library is the Windows one: `Environment.NewLine` is `\r\n` and
  paths use `\` (the file stand-ins accept both separators and Mac paths).
