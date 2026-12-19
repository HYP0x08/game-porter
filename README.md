# Game Porter

Game Porter turns Windows Unity games you own into native Apple Silicon Mac apps. No Rosetta, no Wine, and no Unity project needed.

You choose a Windows game folder and press **Convert**. A minute or so later there is a Mac `.app`, and a plain-language report of what was done, what was checked and what is missing.

## How it works

It takes 64-bit Windows games made with Unity 2020.2 or newer, with either of Unity's scripting backends:

1. **Runtime swap.** The game's data goes, unchanged where possible, into the Mac player of the exact same Unity version, taken from your own Unity install.
2. **Shader translation.** Every Direct3D 11 shader (DXBC) becomes Metal, with Unity's open-source HLSLcc.
3. **Game code.** Mono games keep their .NET code as it is. For IL2CPP games, the Windows x86-64 machine code is translated to C and compiled for Apple Silicon ([how that works](docs/il2cpp-route-2a.html)).
4. **Steam and FMOD.** The Mac versions of the game's Steam and FMOD libraries are added from packages you download. FMOD works for Mono games only so far.

Around that:

- **Preflight checklist:** what the game needs, and what is missing, before anything is converted.
- **GPU shader check:** every translated shader is compiled on your Mac's graphics chip.
- **Sandboxed test mode:** the game is test-started once with its own home folder, no internet and no access to your saves. You can keep playing it that way, too.

## How this was built

Built from October to December 2026 in a private repo, then published here as one clean commit.

- **AI use:** Claude co-wrote much of the code (it is co-author on 22 of the 33 private commits).
- **Main decision (IL2CPP games):** recovering the original C# code was tested first, but only 5.5% of the test game's code came back intact. So Game Porter translates the Windows machine code instead.
- **References:** the translator follows the design of [MarbleKnightsRecompiled](https://github.com/YuutaTsubasa/MarbleKnightsRecompiled) and the memory-ordering approach of [bo3mac](https://github.com/mawlicious/bo3mac).
## Tested games

| Game | Unity | Backend | Notes |
|---|---|---|---|
| Hollow Knight | 6000.0.61f1 | Mono | Plays, including cutscenes |
| Handshakes | 2020.3.25f1 | Mono | Plays |
| Lantern Run (test game) | 6000.3.24f1 | Mono and IL2CPP | Both pass its 69-check playthrough |
| Mullet Mad Jack Demo | 2022.3.38f1 | Mono | Packed data, Steam and FMOD; passes the shader check and the test start |
| Vampire Survivors | 6000.0.62f1 | IL2CPP | Plays, with Steam; first commercial IL2CPP game |

Other games may work, or may be missing something. The report says what. IL2CPP support is experimental.

**Not supported:** Unity 2020.1 and older, Unity 6000.6 (a newer file format), 32-bit games, games with only Direct3D 12 shaders, and plug-ins without a Mac version, such as Wwise, anti-cheat and Epic Online Services.

## Requirements

- An Apple Silicon Mac with macOS 13 or newer.
- Python 3.10 or newer, or 3.11 or newer for IL2CPP games: `brew install python`, or from [python.org](https://www.python.org/downloads/). If pip can't run (on macOS 27 its bundled truststore crashes), `setup_il2cpp.sh` installs the pinned iced-x86 wheel without it.
- Apple's Command Line Tools: `xcode-select --install`.
- Nothing from Unity to install by hand: the Mac player of the game's exact Unity version is downloaded from Unity when needed (see below). A Unity install from [Unity Hub](https://unity.com/download) with *Mac Build Support (Mono)* or *(IL2CPP)* is still used when it is there, and games with built-in videos need one (with an activated license, Personal is enough) for their Mac video shader.
- For Steam games, a [Steamworks.NET](https://github.com/rlabrecque/Steamworks.NET/releases) `.unitypackage`. For FMOD games, an [FMOD for Unity](https://www.fmod.com/download) `.unitypackage`. The checklist names the version and adds the file for you.

### Without the Unity Editor

When this Mac has no Unity install of the game's exact version, the conversion downloads what it needs, once per
Unity version, and keeps it in `tools/` (the standalone app: `~/Library/Application Support/Game Porter/`):

- **The Mac player**: only *Mac Build Support (Mono)* or *(IL2CPP)*, about 0.7 GB, not the Editor. Unity's public
  Release API gives the version's package and its MD5; the package comes from Unity's download server, is checked
  and expanded with `pkgutil` (nothing is installed) into `unity-players/<version>/`.
- **The object layouts** (a few MB) from [TypeTreeDumps](https://github.com/AssetRipper/TypeTreeDumps).
- **For IL2CPP games, the list of IL2CPP API functions** (a few KB) from
  [Il2CppVersions](https://github.com/nneonneo/Il2CppVersions). When the exact version isn't there yet, the newest
  earlier release of the same major.minor is used, and only if it declares every `il2cpp_*` function the game's
  `GameAssembly.dll` exports.

The checklist says what will be downloaded and how big it is. Already have the package (e.g. downloaded in a web
browser with **Download…**)? **Use Downloaded Package…** takes the
`UnitySetup-Mac-<Mono|IL2CPP>-Support-for-Editor-<version>.pkg` file instead: it is checked against Unity's size and
MD5 (when Unity can be reached) and expanded the same way; the file itself is left as it is. Nothing from Unity or these projects is shipped with
Game Porter. `"unity_download": false` in `local.json` turns the player and API downloads off (the checklist then
asks for Unity Hub, as before), `"typetree_dumps_download": false` the layout download. `"unity_players":
{"<version>": "<folder>"}` uses a Mac Build Support package you expanded yourself.

What is missing without the Editor: the Mac .NET class libraries of Mono games (the game keeps its own Windows
ones, which most games don't notice; the report warns), and making the Mac video shader for games with built-in
videos. Every conversion still round-trips the game's own objects with the layouts before converting anything, so
a wrong layout file stops the conversion instead of breaking the game.

## Quick start

Build from source:

```sh
zsh setup.sh                      # once; about a minute, needs internet
zsh app/build_app.sh              # app/build/GamePorter.app, which uses this checkout
open app/build/GamePorter.app
```

Or make a standalone app that works from any folder, such as `/Applications`:

```sh
zsh app/build_dmg.sh --rebuild    # app/build/GamePorter.dmg
```

It is signed ad hoc, not notarized by Apple. On another Mac, macOS blocks it the first time: allow it in System Settings > Privacy & Security ([details](app/README.md#build)).

### In the app

1. Drop the Windows game folder (the one with the `.exe` and the `*_Data` folder) on the window.
2. Add what the checklist asks for, then press **Re-check**.
3. Choose where to save, and press **Convert**.
4. Press **Open Game**, or read the report.

### On the command line

```sh
cd converter
python3 -m gameport.preflight "<Windows game folder>"                         # what does it need?
python3 -m gameport.preflight --install-package steam "<file.unitypackage>"   # add a package (steam or fmod)
python3 -m gameport.convert "<Windows game folder>" "<output folder>"
```

The Windows game folder is only read, never changed.

## Repository

| Path | What it is |
|---|---|
| [`app/`](app/README.md) | The SwiftUI app, its build and DMG scripts, and their tests |
| [`converter/`](converter/README.md) | The converter (Python standard library only), the IL2CPP translator and the helper programs |
| [`docs/`](docs/) | [How IL2CPP translation works](docs/il2cpp-route-2a.html) and [licenses of everything involved](docs/LICENSES.md) |
| `tools/` | Made by `setup.sh`, not tracked: built helper programs, your Steam and FMOD packages, caches |

Tests:

```sh
PYTHONPATH=converter python3 -m unittest discover -s converter/tests
zsh app/tests/run_tests.sh
```

## Privacy and legal

- Everything happens on your Mac. Game Porter uploads nothing.
- **Keep converted games private.** They contain the game's content and Unity's player, and may contain Valve's and Firelight's libraries. Don't share or upload them.
- Game Porter includes no files from Unity, Valve, Firelight Technologies (FMOD) or any game. Those come from your own installs and downloads, under their owners' terms.
- It never bypasses DRM or anti-cheat. Use it only with games you own, and check that their terms and Unity's allow it.
- Game Porter isn't affiliated with or endorsed by Unity Technologies, Valve, Firelight Technologies or any game's publisher.

Game Porter is under the [MIT License](LICENSE). The software it includes is listed in [THIRD_PARTY_NOTICES.txt](THIRD_PARTY_NOTICES.txt).
