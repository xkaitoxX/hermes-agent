"""Ghost mode is a prank: these tests pin down that it can only ever do harmless things.

The fake phone below behaves like the real one where it matters: a guarded touch
("dumpsys window | grep ... && input ...") is only carried out when the window in front matches,
and every command is recorded together with what was in front at that moment.
"""
from __future__ import annotations

import datetime as dt
import importlib.util
import json
import random
import re
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
HOME = "com.zte.mifavor.launcher/com.android.launcher3.uioverrides.QuickstepLauncher"
CALC = "com.google.android.calculator"
W, H = 1216, 2688
GUARD = re.compile(r"dumpsys window \| grep -m 1 mCurrentFocus \| grep -q -E '?([^' ]+)'? && (.+) \|\| echo GHOST_BLOCKED")
FLING = re.compile(r"input swipe (\d+) (\d+) (\d+) (\d+) (\d+)")


@pytest.fixture
def ghost(tmp_path, monkeypatch):
    sys.path.insert(0, str(ROOT / "skills" / "android" / "phone-control" / "scripts"))
    spec = importlib.util.spec_from_file_location("ghost_prank", ROOT / "skills" / "android" / "ghost-prank" / "scripts" / "ghost.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    monkeypatch.setattr(mod, "STATE_DIR", tmp_path)
    monkeypatch.setattr(mod, "PID_FILE", tmp_path / "ghost.pid")
    monkeypatch.setattr(mod, "STOP_FILE", tmp_path / "stop")
    monkeypatch.setattr(mod, "LOG_FILE", tmp_path / "ghost.log")
    monkeypatch.setattr(mod, "INTOUCH_SCHEDULE", tmp_path / "schedule.json")
    # sent: every touch that really reached the phone, as (command, window in front)
    sim = {"sent": [], "raw": [], "api": [], "front": HOME, "call": False, "locked": False, "awake": True,
           "opened": [], "after": None}
    clock = {"t": 1_000_000.0}                         # a fake clock: sleeping just moves it on
    monkeypatch.setattr(mod.time, "time", lambda: clock["t"])
    monkeypatch.setattr(mod.time, "sleep", lambda s: clock.__setitem__("t", clock["t"] + max(s, 0.001)))

    def shell(cmd, timeout=30):
        sim["raw"].append(cmd)
        if cmd.startswith("wm size"):
            return f"Physical size: {W}x{H}"
        if cmd.startswith("pm list packages"):
            return "package:" + CALC + "\n"
        m = GUARD.fullmatch(cmd)
        if m:
            pattern, inner = m.group(1).replace("\\.", "."), m.group(2)
            if not re.search(pattern, sim["front"]):
                return "GHOST_BLOCKED\n"
            sim["sent"].append((inner, sim["front"]))
            if inner == "input keyevent 3":
                sim["front"] = HOME
        else:
            sim["sent"].append((cmd, sim["front"]))
        if sim["after"]:
            sim["after"]()
        return ""
    monkeypatch.setattr(mod.phone, "shell", shell)
    monkeypatch.setattr(mod.phone, "in_call", lambda: sim["call"])
    monkeypatch.setattr(mod.phone, "screen_state", lambda: {"awake": sim["awake"], "locked": sim["locked"]})
    monkeypatch.setattr(mod.phone, "foreground", lambda: sim["front"])
    monkeypatch.setattr(mod.phone, "connect", lambda: "connected")
    monkeypatch.setattr(mod.phone, "open_app", lambda pkg: (sim["opened"].append(pkg), sim.__setitem__("front", pkg + "/.Calculator")))
    key6 = {"text": "6", "desc": "", "cls": "Button", "pkg": CALC, "clickable": True, "password": False,
            "bounds": [600, 1800, 800, 2000], "center": [700, 1900], "id": "", "checked": False,
            "enabled": True, "focused": False}
    monkeypatch.setattr(mod.phone, "dump_screen", lambda: [key6, dict(key6, text="=", center=[1000, 2300])])
    monkeypatch.setattr(mod, "_api", lambda *cmd, timeout=15: sim["api"].append(cmd))
    return mod, sim


def _touches(sim):
    return [(c, f) for c, f in sim["sent"] if c.startswith("input")]


def test_limits_are_what_the_owner_was_told(ghost):
    mod, _ = ghost
    assert mod.MAX_MINUTES == 10 and mod.MAX_DELAY_S == 600 and mod.SHIFT_GUARD_MIN >= 30


def test_plan_is_bounded_and_never_repeats_an_effect(ghost):
    mod, _ = ghost
    plan = mod.make_plan(2, seed=1)
    assert 8 <= len(plan) <= 40
    assert all(a[1] != b[1] for a, b in zip(plan, plan[1:]))
    assert len(mod.make_plan(999, seed=1)) == len(mod.make_plan(10, seed=1)) <= 120      # capped at 10 min
    assert len(mod.make_plan(float("inf"), seed=1)) == len(mod.make_plan(float("nan"), seed=1)) <= 5
    names = {n for _, n in mod.make_plan(10, seed=2, voice=True)}
    assert names <= {"flick", "panel", "torch", "buzz", "message", "whisper", "calculator"}
    assert "whisper" not in {n for _, n in mod.make_plan(10, seed=2)}                    # only with --voice
    assert "recents" not in names and "shade" not in names                                # nothing private on show


def test_a_full_haunting_only_does_harmless_things(ghost):
    mod, sim = ghost
    assert mod.haunt(10, voice=True, lines=["boo"], seed=3) == "finished"
    assert not any("input text" in c for c in sim["raw"])                                 # it never types
    exact = (r"input swipe \d+ \d+ \d+ \d+ \d+", r"input tap 700 1900", r"input keyevent 3",
             r"cmd statusbar expand-settings", r"cmd statusbar collapse", r"wm size", r"pm list packages calculator")
    for cmd, front in sim["sent"]:
        assert any(re.fullmatch(p, cmd) for p in exact), cmd                              # nothing else, ever
    flings = [(FLING.fullmatch(c), f) for c, f in sim["sent"] if c.startswith("input swipe")]
    assert flings
    for m, front in flings:
        x1, y1, x2, y2, ms = map(int, m.groups())
        assert front == HOME                                                              # only on the home screen
        assert y1 == y2 and 0.30 * H <= y1 <= 0.65 * H                                    # sideways, mid-screen
        assert abs(x2 - x1) >= 0.4 * W and min(x1, x2) >= 0.1 * W and max(x1, x2) <= 0.9 * W   # a fling, off the edges
        assert 100 <= ms <= 300                                                           # never a long press
    taps = [(c, f) for c, f in sim["sent"] if c.startswith("input tap")]
    assert taps and all(f.startswith(CALC + "/") for _, f in taps)                        # taps: calculator only
    assert all(f.startswith(CALC + "/") or f == HOME for c, f in sim["sent"] if c == "input keyevent 3")
    assert set(sim["opened"]) <= {CALC}                                                    # the only app it opens
    assert {c[0] for c in sim["api"]} <= {"termux-torch", "termux-vibrate", "termux-toast", "termux-tts-speak"}
    assert sim["api"][-1] == ("termux-torch", "off")
    assert sim["front"] == HOME                                                            # left on the home screen


def test_every_touch_command_is_guarded_on_the_phone(ghost):
    mod, sim = ghost
    mod.haunt(10, voice=False, lines=["boo"], seed=5)
    for cmd in sim["raw"]:
        if "input " in cmd:
            assert GUARD.fullmatch(cmd), cmd                                               # no bare touch exists
    with pytest.raises(mod.PhoneError):
        mod.touch("input text hello")                                                     # not a touch it may send
    with pytest.raises(mod.PhoneError):
        mod.touch("input keyevent 26")
    with pytest.raises(mod.PhoneError):
        mod.touch("input keyevent 3; rm -rf x")


def test_someone_opening_an_app_mid_effect_gets_no_touch_at_all(ghost):
    mod, sim = ghost
    count = {"n": 0}

    def friend_grabs_the_phone():
        count["n"] += 1
        if count["n"] == 6:
            sim["front"] = "com.google.android.gm/.ConversationListActivity"              # opens Gmail mid-run
    sim["after"] = friend_grabs_the_phone
    reason = mod.haunt(10, voice=False, lines=["boo"], seed=3)
    assert "took the phone back" in reason
    assert all(not f.startswith("com.google.android.gm") for c, f in _touches(sim))      # nothing reached Gmail
    assert sim["front"].startswith("com.google.android.gm")                               # and they were not kicked out


def test_it_stops_before_touching_when_an_app_is_already_in_front(ghost):
    mod, sim = ghost
    sim["front"] = "com.whatsapp/.Main"
    assert "another app" in mod.haunt(2, voice=False, lines=["boo"], seed=1)
    assert _touches(sim) == [] and sim["opened"] == []


@pytest.mark.parametrize("state,word", [({"call": True}, "call"), ({"locked": True}, "locked"), ({"awake": False}, "locked")])
def test_never_during_a_call_or_on_a_locked_or_dark_phone(ghost, state, word):
    mod, sim = ghost
    sim.update(state)
    assert word in mod.haunt(2, False, ["boo"], seed=1)
    assert sim["sent"] == [] and sim["opened"] == []                                       # not one command


def test_a_call_arriving_mid_run_ends_it_without_another_touch(ghost):
    mod, sim = ghost
    count = {"n": 0, "mark": None}

    def ring():
        count["n"] += 1
        if count["n"] == 4:
            sim["call"] = True
            count["mark"] = len(sim["sent"])                 # everything after this is "during the call"
    sim["after"] = ring
    assert "call" in mod.haunt(10, False, ["boo"], seed=3)
    assert count["mark"] is not None
    assert not [c for c, _ in sim["sent"][count["mark"]:] if c.startswith("input")]     # not one more touch


def test_never_near_a_shift(ghost):
    mod, sim = ghost
    soon = (dt.datetime.now() + dt.timedelta(minutes=20)).isoformat(timespec="minutes")
    mod.INTOUCH_SCHEDULE.write_text(json.dumps([{"start": soon}]))
    assert mod.near_a_shift() and "shift" in mod.haunt(2, False, ["boo"], seed=1)
    assert mod.main(["start"]) == 1 and sim["sent"] == []                                  # refuses to start at all
    later = (dt.datetime.now() + dt.timedelta(hours=3)).isoformat(timespec="minutes")
    mod.INTOUCH_SCHEDULE.write_text(json.dumps([{"start": later}]))
    assert mod.near_a_shift() is None


def test_stop_file_ends_it_even_during_the_start_delay(ghost):
    mod, sim = ghost
    mod.STOP_FILE.touch()
    assert mod.haunt(2, False, ["boo"], seed=1) == "stopped by you"
    args = mod.argparse.Namespace(minutes=2, delay=30, voice=False, say=None, seed=1)
    assert mod.run(args) == 0                                                              # stop already asked
    assert sim["sent"] == [] and "stopped by you" in mod.LOG_FILE.read_text()
    assert mod.STOP_FILE.exists()                                                          # run never clears it


def test_delay_and_minutes_are_clamped(ghost):
    mod, _ = ghost
    assert mod._clamp(36000, 0, mod.MAX_DELAY_S) == 600 and mod._clamp(float("inf"), 0, 600) == 0
    assert mod._clamp(-5, 0.2, 10) == 0.2 and mod._clamp("x", 0.2, 10) == 0.2


def test_calculator_taps_only_its_own_six_and_only_while_in_front(ghost):
    mod, sim = ghost
    mod.fx_calculator(random.Random(1), CALC)
    assert [c for c, f in sim["sent"] if c.startswith("input tap")] == ["input tap 700 1900"] * 3
    sim["sent"].clear()
    mod.phone.open_app = lambda pkg: sim.__setitem__("front", "com.other.app/.Main")       # something else came up
    with pytest.raises(mod.Stopped):
        mod.fx_calculator(random.Random(1), CALC)
    assert _touches(sim) == []
