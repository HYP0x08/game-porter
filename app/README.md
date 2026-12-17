# Game Porter: the Mac app

A small SwiftUI window around the converter in [`converter/`](../converter/README.md). You choose a Windows game folder and an output folder, then press Convert. The app runs `python3 -m gameport.convert <game> <output> --progress-json`, shows its progress, then shows the result: what was done, how the checks on this Mac went, what's missing and next steps. The conversion and the checks are all done by the Python converter.

## Build

```
zsh setup.sh                    # once: the converter's helper programs
zsh app/build_app.sh            # development build
zsh app/build_app.sh --bundle   # standalone app
```

Both write `app/build/GamePorter.app` (git-ignored), which is arm64 only and needs macOS 13 or later. Only the Command Line Tools are needed; Xcode is not. The script compiles `app/GamePorter/*.swift` with `swiftc` and signs the app ad hoc.

| | Development build | Standalone app (`--bundle`) |
|---|---|---|
| Converter | this checkout's `converter/`, so changes to it count at once. `Info.plist` key `GamePortConverterPath` holds its path; if the checkout moves, the app looks for `converter/` near its own location | a copy in `Contents/Resources/converter/` |
| Helper programs | `tools/` (the Metal checker and the launcher are rebuilt every time) | `Contents/Resources/bin/`, and iced-x86 for IL2CPP games in `Contents/Resources/pydeps/` (left out with a note if `setup.sh` didn't set it up) |
| Settings, packages, caches | `converter/local.json` and `tools/` | `~/Library/Application Support/Game Porter/` |
| Works without this checkout | no | yes, from any folder |

- The standalone app holds no path of the Mac it was built on, and nothing from Unity, Valve or Firelight. It carries `LICENSE` and `THIRD_PARTY_NOTICES.txt`. Every program inside is signed before the app, and the script ends with `codesign --verify --deep --strict`.
- Python isn't included: the Mac it runs on needs Python 3.10 or newer (3.11 for IL2CPP games), and the Unity version of each game.
- The app is signed ad hoc, not notarized by Apple. On another Mac, macOS blocks it the first time: System Settings > Privacy & Security > Open Anyway. If macOS then still blocks a program inside it, clear the download flag: `xattr -dr com.apple.quarantine /Applications/GamePorter.app`.
- `@State` is not used on purpose. In current SDKs it is a macro, and its plugin ships only with Xcode, not the Command Line Tools.

### DMG packaging

```
zsh app/build_dmg.sh [--rebuild]
zsh app/build_dmg.sh <input.app|input.zip> [output.dmg]
```

- With no arguments, packages the standalone `app/build/GamePorter.app` (building it first if it is missing or is a development build, or always with `--rebuild`) alongside an `/Applications` symlink into a compressed `UDZO` image at `app/build/GamePorter.dmg`.
- Can also wrap any existing `.app` bundle or `.zip` archive into a `.dmg` (defaulting to `<input-stem>.dmg` beside the input), with an `/Applications` symlink.
- Zip archives are unpacked with `ditto -x -k` into a temporary folder that is always cleaned up on exit. Then:
  - macOS metadata is left out: `__MACOSX` folders, `._*` files and `.DS_Store` (the script prints how many items it skipped);
  - a single folder at the top (other than a `.app` or a bare `Contents/`) is unwrapped, again if it holds just one folder, so the real contents sit at the top of the DMG;
  - everything else is packed, nothing is dropped. No `/Applications` symlink is added if the zip already has an `Applications` item at its top (a warning says so);
  - the zip must contain a `.app` somewhere, or the script fails. A zip made without `--keepParent` (a bare `Contents/` folder at the top) fails with a hint to re-create it with `ditto -c -k --keepParent <name>.app <name>.zip`;
  - the volume is named after the `.app` when exactly one sits at the top, otherwise after the zip.
- An app that looks like a converted game (`Contents/PlugIns/steam_api64.bundle` or `steam_api.bundle`, `Contents/Frameworks/UnityPlayer.dylib`, or a `Contents/Resources/Data` folder) gets a one-line warning: the DMG contains third-party game files and should stay private. The DMG is still built.
- The new image is checked with `hdiutil verify` before it replaces an existing DMG, so a failed check leaves the old DMG untouched.
- Tests: `zsh app/tests/test_build_dmg.sh`. The four `wrap-*` tests need the real `hdiutil create` and `attach`, which some sandboxes block; the other tests run anywhere (three of them use a stand-in `hdiutil`).

## Run

Open `app/build/GamePorter.app` from Finder, or run `open app/build/GamePorter.app` in Terminal.

1. Choose the **Windows game** folder: the one with the game's `.exe` and its `*_Data` folder. You can also drag the folder (or the `.exe`) into the window. The app then checks what the game needs (see [Requirements](#requirements)).
2. Choose where to **save** the Mac app.
3. **Test-start the game after converting** is on by default. The converter then starts the game once, protected (its own home folder and a sandbox profile, so it can't change your saves), until its first scene has loaded. A window opens for a few seconds. Turned off, the app passes `--no-boot-test`.
4. Press **Convert**. The first conversion of a game with videos for a given Unity version also runs that Unity once, without a window, to make the Mac video effect (under a minute for Hollow Knight; the progress line counts the minutes). Cancel stops the converter, and Unity with it. The app first asks the converter to stop cleanly (SIGINT), then forces it after 5 s (SIGTERM).
5. The result screen offers **Open Game**, **Show Report** and **Show in Finder**. **Details** shows the converter's own messages.

The app remembers both folders and the checkbox between launches. It needs Python 3.10 or newer at `/opt/homebrew/bin/python3`, `/usr/local/bin/python3` or `/usr/bin/python3`. Those fixed paths are used because apps opened from Finder have no shell `PATH`.

### Requirements

As soon as a game is chosen, and again when the app opens, the app runs `python3 -m gameport.preflight <game> --json` and lists what the game needs: what blocks the conversion first, then warnings, then what is ready. Windows helpers that a Mac doesn't need are folded away. Choosing another folder stops a check that is still running.

- **Missing** packages and tools say what to get. **Download…** opens the page. **Add FMOD Package…** and **Add Steamworks.NET Package…** take the downloaded file, which the converter checks and copies to `tools/`, or the standalone app's data folder (`--install-package`), and then the game is checked again. Use **Re-check** after installing Unity or copying files yourself.
- **Convert** is available once nothing blocks the conversion. If only packages or plug-ins do, a checkbox offers to convert without them (`--allow-missing-packages`). It is off again for each newly chosen game. It isn't offered when Unity or a converter tool is missing, or when the game can't be converted at all.
- With a converter from before `preflight.py` nothing is checked, and Convert works as before.

### Result screen

- The icon is a green check when the app was built and no check failed, and an orange warning when it was built but a check failed. An unsupported game also gets an orange warning, and a failure a red one.
- **Checks on this Mac**, after What we did, lists each check the converter reported: the shader check and the test start. Each one is marked passed (✓), failed (⚠), or unavailable or skipped (–), with the converter's explanation. A converter from before M4 reports no checks, and then the section isn't shown.
- **Open Game**: when the converter reports existing saves this copy may use (`existing_saves`: the real game's saves, unless its test start showed that it saves in its own folder), Open Game first asks "<Game> already has saves on this Mac", naming the paths:
  - **Play in Test Mode** (the default) runs the converter's protected launcher, `<Name>-test-mode/Play <Name> in test mode.command`, with `/bin/zsh`. The game gets its own empty saves, and the launcher writes its log to `<Name>-test-mode/logs/`.
  - **Play With My Saves** opens the app as usual, so it loads and changes those saves.
  - **Cancel**.

  If the converter found saves but made no launcher, only Play With My Saves and Cancel are offered, and Return does nothing. With no saves found, Open Game just opens the app.

## Headless mode

The same executable converts without a window, which is useful for testing and scripts:

```
app/build/GamePorter.app/Contents/MacOS/GamePorter --headless [--no-boot-test] [--allow-missing-packages] <Windows game folder> <output folder>
```

- It prints every converter event as it arrives, with a timestamp, and then the result.
- The result includes the evidence state (`evidence boot-tested` or `evidence built`, plus "needs attention" when a check failed), the checks on this Mac, the existing saves found and the test-mode launcher. A converter from before M4 reports none of these, so they aren't printed.
- `--no-boot-test` is passed on to the converter, which then skips the test start. `--allow-missing-packages` is passed on too: the converter then leaves out packages that are missing or have no Mac version, instead of stopping.
- It exits with the converter's exit code: 0 built (even if a check failed), 1 unsupported, 2 failed.
- Other exit codes: 128 + signal if the converter was stopped, 2 if the converter could not be started, 64 for bad arguments.
- Ctrl-C cancels the same way the Cancel button does.
- `GAMEPORT_CONVERTER_PATH=<folder>` makes it use a different converter folder (the tests use this).

## Tests

```
zsh app/tests/run_tests.sh
GAMEPORT_TEST_GAME="<Windows game folder>" zsh app/tests/run_tests.sh   # also converts that game
```

The script builds the app itself, first the development build, then the standalone one, which is what `app/build/` ends up with.

- **Contract tests**: headless runs against `tests/stub_converter/`, which follows the `--progress-json` contract. `GAMEPORT_STUB` selects what the stub does:
  - built, with a `done` event from before M4 (no checks, none of the new fields)
  - built without a summary
  - unsupported
  - failed
  - a crash with no `done` event
  - cancel
  - cancel of a converter that ignores SIGINT
  - `boot-tested`: both checks pass
  - `check-failed`: the test start fails, so the app is built but needs attention
  - `existing-saves`: both checks unavailable, as in a sandbox without a GPU, and the real game has saves on this Mac

  The M4 modes also follow `--no-boot-test` and write a test-mode launcher that only records that it ran. The stub writes the arguments it got to `<output>/stub.argv`. The tests also check that events arrive live, the exit codes, the order of the result sections, and the error messages for a missing converter and for bad arguments.
- **Window test**: `tests/UISnapshots.swift` is built from the app's sources and drives the window's model through stub runs without a window server, cancel included. It checks:
  - the checks, evidence and icon for each mode;
  - that the checkbox is on by default, passes `--no-boot-test` when off, and is remembered;
  - the Open Game decision and the saves question, including its buttons and default;
  - that Play in Test Mode really starts the stub's launcher;
  - the requirements: each kind of answer from the stub's `gameport.preflight` (`GAMEPORT_PREFLIGHT_STUB`), when Convert is available, converting anyway, adding a good and a bad package, changing the folder during a check, and an older converter.

  It saves each screen, and the saves question, as a PNG in `app/build/snapshots/`. Clicking through the real alert and the open panels needs a window, so that part isn't tested.
- **Standalone app**: builds it with `--bundle` and checks its signature and that it names neither this checkout nor the home folder. Then a copy in a temporary folder runs with an empty environment: a conversion through the app, its data folder, and that every program and file the converter finds is inside the copy. At the end the copy must still be signed, so nothing was written into it.
- **Real conversion**: converts the game in `GAMEPORT_TEST_GAME` with both builds, without the test start, so the tests never start a real game. Skipped when there is none.
