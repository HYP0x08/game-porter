#!/usr/bin/env python3
"""Check a --progress-json stdout capture against the event contract (see gameport/convert.py).

Usage: check_events.py <stdout file> [expected exit code]
Every line must be one JSON event; progress stays within 0..1 and never goes back; exactly one "done", last.
A built app has exactly one "check" event per check (shaders, then boot), after the boot test stage and before
the warnings; other results have none. Prints the check events and the done event. Read only.
"""
import json
import sys

STAGES = {"inspect", "tools", "shaders", "graphics_api", "video", "adapters", "assemble", "shader_check",
          "boot_test", "report"}
DONE_KEYS = {"event", "result", "headline", "message", "app", "report_md", "report_json", "evidence", "attention",
             "existing_saves", "test_mode"}
CHECK_STATES = {"passed", "failed", "unavailable", "skipped"}
EXIT = {"built": 0, "unsupported": 1, "failed": 2}


def main():
    lines = open(sys.argv[1], encoding="utf-8").read().splitlines()
    events = [json.loads(line) for line in lines]  # raises on any non-JSON line
    last, checks, seen = 0.0, [], []
    for e in events[:-1]:
        assert e["event"] in ("stage", "warning", "check"), e
        if e["event"] == "stage":
            assert set(e) == {"event", "stage", "message", "progress"} and e["stage"] in STAGES, e
            assert e["message"], e
            assert last <= e["progress"] <= 1, e
            assert not checks or e["stage"] == "report", f"stage after the check events: {e}"
            last = e["progress"]
            seen.append(e["stage"])
        elif e["event"] == "check":
            assert set(e) == {"event", "name", "state", "message"} and e["state"] in CHECK_STATES, e
            assert e["message"], e
            assert "boot_test" in seen and "report" not in seen, f"check event out of place: {e}"
            checks.append(e)
        else:
            assert set(e) == {"event", "message"} and e["message"], e
    done = events[-1]
    assert done["event"] == "done" and set(done) == DONE_KEYS and done["result"] in EXIT, done
    assert (done["app"] is not None) == (done["result"] == "built"), done
    assert isinstance(done["attention"], bool) and isinstance(done["existing_saves"], list), done
    if done["result"] == "built":
        assert [c["name"] for c in checks] == ["shaders", "boot"], checks
        assert done["evidence"] == ("boot-tested" if checks[1]["state"] == "passed" else "built"), done
        assert done["attention"] == any(c["state"] == "failed" for c in checks), done
        assert {"shader_check", "boot_test"} <= set(seen), seen
    else:
        assert not checks and done["evidence"] is None and done["test_mode"] is None, done
        assert not done["attention"] and not done["existing_saves"], done
    if len(sys.argv) > 2:
        assert EXIT[done["result"]] == int(sys.argv[2]), f"exit {sys.argv[2]} but result {done['result']}"
    print(f"ok: {len(events)} events, {sum(e['event'] == 'warning' for e in events)} warnings")
    for c in checks:
        print(json.dumps(c))
    print(json.dumps(done))


if __name__ == "__main__":
    main()
