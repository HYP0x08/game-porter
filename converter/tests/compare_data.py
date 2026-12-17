#!/usr/bin/env python3
"""Compare two Mac apps' Contents/Resources/Data folders file by file (SHA-256).

Usage: compare_data.py <reference .app> <candidate .app>
Prints identical / differing / only-in-one counts and lists every non-identical file. Read only.
"""
import hashlib
import sys
from pathlib import Path


def digests(app):
    data = Path(app) / "Contents/Resources/Data"
    out = {}
    for f in sorted(data.rglob("*")):
        if f.is_file() and f.name != ".DS_Store":
            h = hashlib.sha256()
            with open(f, "rb") as fh:
                for chunk in iter(lambda: fh.read(1 << 20), b""):
                    h.update(chunk)
            out[f.relative_to(data).as_posix()] = h.hexdigest()
    return out


def main():
    ref, cand = digests(sys.argv[1]), digests(sys.argv[2])
    same = [k for k in ref if cand.get(k) == ref[k]]
    diff = [k for k in ref if k in cand and cand[k] != ref[k]]
    only_ref = sorted(set(ref) - set(cand))
    only_cand = sorted(set(cand) - set(ref))
    print(f"identical {len(same)}, differing {len(diff)}, only in reference {len(only_ref)}, only in candidate {len(only_cand)}")
    for k in diff:
        print("  differs:", k)
    for k in only_ref:
        print("  only in reference:", k)
    for k in only_cand:
        print("  only in candidate:", k)
    return 0 if not (diff or only_ref or only_cand) else 1


if __name__ == "__main__":
    sys.exit(main())
