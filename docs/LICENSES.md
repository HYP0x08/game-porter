# Licenses: what Game Porter contains, uses and leaves out

This covers everything the app (`app/`) and the converter (`converter/`) contain, use on the user's Mac, or copy into a converted game.

> This is an engineering inventory, not legal advice. Where a vendor's terms are summarized (Unity, Valve, Firelight), read their current texts before you rely on them.

## 1. Summary

| What | License or terms | In this repository | In the standalone `GamePorter.app` | In a converted game |
|---|---|---|---|---|
| Game Porter's own code | [MIT](../LICENSE) | yes | yes | the launcher, and for IL2CPP games the runtime (pehost) |
| Unity HLSLcc + bstrlib | MIT + BSD-3-Clause | no, `setup.sh` downloads and builds it | yes, compiled into `bin/hlslcc_cli` | no |
| iced-x86 1.22.0 | MIT | no, `setup.sh` installs it | yes, in `pydeps/` (optional, see §2) | no |
| Python 3.10+ | PSF-2.0 | no | no, the user installs it | no |
| macOS frameworks and tools, Command Line Tools | Apple's terms | no | no | no |
| Unity Editor and Mac player files | Unity's terms, proprietary | **never** | **never** | yes, from the user's own Unity install |
| Valve's Mac Steam library | Valve's terms, proprietary | **never** | **never** | Steam games: yes, from the user's download |
| FMOD's Mac libraries | FMOD EULA, proprietary | **never** | **never** | FMOD games: yes, from the user's download |
| Game files | their publishers' | **never** | **never** | yes: that is the game |

Converted games therefore contain other companies' files and **must stay private**.

## 2. What ships

**Game Porter's own code** is under the MIT License in [`LICENSE`](../LICENSE): the Swift app, the Python converter, the IL2CPP lifter and runtime, the small Unity project that makes the Mac video shader, the HLSLcc command-line driver (`converter/helpers/hlslcc_cli.cpp`), the Metal checker and the launcher.

**Third-party software** is listed with its full notices in [`THIRD_PARTY_NOTICES.txt`](../THIRD_PARTY_NOTICES.txt). The notices have to go with every copy, in source or binary form:

- **Unity HLSLcc**, commit `3ea1fcd6bd0ac445bc078de0bf32f0950188577b`. MIT, (c) 2012 James Jones, (c) 2014-2016 Unity Technologies. Translates Direct3D shader bytecode to Metal.
- **bstring library (bstrlib)**, part of HLSLcc (`src/cbstring/`). BSD-3-Clause, (c) 2002-2008 Paul Hsieh. Its source headers offer BSD-3-Clause or GPL 2.0; HLSLcc's `license.txt` and Game Porter use BSD-3-Clause. Don't use its name to endorse anything without permission.
- **iced-x86 1.22.0**, pinned by hash in `converter/il2cpp/lift/requirements.txt`. MIT, (c) 2018-present iced project and contributors. The x86 disassembler for IL2CPP games.

How they get into a build:

- **Development build** (`zsh app/build_app.sh`): the app holds only the Swift program and uses this checkout. It isn't meant to be passed on.
- **Standalone app** (`zsh app/build_app.sh --bundle`, and `zsh app/build_dmg.sh`, which packs it): `Contents/Resources/` gets `converter/`, `bin/` (`hlslcc_cli`, `metalcheck`, `gameport-launcher`), `LICENSE` and `THIRD_PARTY_NOTICES.txt`. iced-x86 goes into `pydeps/`, with its own license file, when `setup.sh` has installed it. Without it the app still converts Mono games.

The three programs link only to macOS's own libraries. The converter uses only Python's standard library; iced-x86 runs in a separate process.

## 3. What the user supplies

Nothing here is downloaded, included or passed on by Game Porter.

- **Unity Editor with Mac Build Support** (Unity Terms of Service and Editor Software Terms). The converter copies the Mac player template, Mono's or IL2CPP's support files and the engine's `Managed` DLLs of the game's exact Unity version into the converted game, and reads object layouts from the Editor. For games with built-in videos, the user's Unity also builds a tiny Mac app, and the converter takes Unity's video shader from it. The result is cached on that Mac (`video-shaders/`) and is Unity's property, so it isn't shared either.
- **Steamworks.NET `.unitypackage`**, for Steam games. The C# wrapper in it is MIT, (c) Riley Labrecque. The Mac library `libsteam_api.dylib` in it is **Valve's proprietary software**, which that license doesn't cover. It is copied only into the user's own converted game.
- **FMOD for Unity `.unitypackage`**, for FMOD games. **Firelight Technologies' proprietary software** under the FMOD End User Licence Agreement, whose text is in the package. The EULA covers passing FMOD on as part of a game, not as part of an engine or tool set, so it never belongs in Game Porter. It is copied only into the user's own converted game.
- **Apple's Command Line Tools**: `swiftc` and `clang` to build Game Porter, `clang` and the macOS SDK to compile an IL2CPP game's translated code, and `nm` to check Steam and FMOD libraries.
- **Python 3.10 or newer** (3.11 for IL2CPP games). If a later version includes Python itself, the PSF license and the notices of the libraries in that Python build have to ship with it.

## 4. Never commit or ship

- Any Unity file, including cached `unity_builtin_extra` files (`tools/video-shaders/`).
- Steam or FMOD packages and what was extracted from them (`tools/steamworks-net/`, `tools/fmod/`).
- Games, converted games, saves, and disk images made from a converted game. `app/build_dmg.sh` can wrap one for the user's own use and warns that it must stay private.
- `converter/local.json` (paths on one Mac), `tools/`, `app/build/`.

`.gitignore` covers `tools/*/`, `converter/local.json` and `app/build/`. `app/build_app.sh --bundle` copies only the files named in §2.

## 5. Open points before a public release

1. **Unity's terms.** Game Porter ships no Unity files and needs the user's own install, but it assembles a Mac player around a game's data outside the Editor's build pipeline. Whether Unity's terms allow a public tool to do that has not been verified.
2. **Signing.** The app is signed ad hoc. A build that opens on other Macs without a warning needs an Apple Developer ID certificate and notarization, including for the programs in `bin/` and `pydeps/`.
