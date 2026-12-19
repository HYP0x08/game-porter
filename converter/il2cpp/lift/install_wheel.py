"""Install the pinned iced-x86 wheel into an environment without pip (setup_il2cpp.sh's fallback).

    python3 install_wheel.py REQUIREMENTS SITE_PACKAGES [WHEEL]

For when pip can't run: e.g. on macOS 27 pip's vendored truststore crashes at import, because
platform.mac_ver() gives an empty version there ("invalid literal for int() with base 10: ''"), which also makes
`python -m venv` fail to put pip into a new environment. A wheel is a zip file, so the pinned wheel is checked
against requirements.txt's sha256 and unpacked into SITE_PACKAGES, which is what pip would do for this pure-binary,
dependency-free package. WHEEL: the wheel already downloaded; else it is found on PyPI by its hash and downloaded
with curl (the system's certificates).
"""
import hashlib
import json
import re
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

PYPI = "https://pypi.org/pypi/{name}/{version}/json"


def pinned(requirements):
    """(name, version, sha256) of the requirements file's one pinned line."""
    for line in Path(requirements).read_text().splitlines():
        m = re.match(r"\s*([A-Za-z0-9_.-]+)==([^\s]+)\s+--hash=sha256:([0-9a-f]{64})", line)
        if m:
            return m.groups()
    sys.exit(f"install_wheel: no pinned requirement with a sha256 in {requirements}")


def sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def curl(url, dst):
    subprocess.run(["curl", "-fsSL", "--retry", "2", "-o", str(dst), url], check=True)


def download(name, version, want, folder):
    listing = Path(folder) / "pypi.json"
    curl(PYPI.format(name=name, version=version), listing)
    files = json.loads(listing.read_text())["urls"]
    match = next((f for f in files if f["digests"]["sha256"] == want), None)
    if match is None:
        sys.exit(f"install_wheel: PyPI has no file of {name} {version} with the pinned hash")
    wheel = Path(folder) / match["filename"]
    curl(match["url"], wheel)
    return wheel


def main():
    requirements, site, given = sys.argv[1], Path(sys.argv[2]), (sys.argv[3] if len(sys.argv) > 3 else None)
    name, version, want = pinned(requirements)
    with tempfile.TemporaryDirectory() as tmp:
        wheel = Path(given) if given else download(name, version, want, tmp)
        if sha256(wheel) != want:
            sys.exit(f"install_wheel: {wheel.name} is not the pinned {name} wheel (sha256 differs)")
        site.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(wheel) as z:
            for member in z.namelist():  # nothing may land outside site-packages
                if member.startswith("/") or ".." in Path(member).parts:
                    sys.exit(f"install_wheel: {wheel.name} has an unsafe path: {member}")
            z.extractall(site)
    print(f"install_wheel: {name} {version} unpacked into {site}")


if __name__ == "__main__":
    main()
