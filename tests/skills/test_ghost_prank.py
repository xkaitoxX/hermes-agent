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
            if cmd == "input keyevent 3":                    # the one bare HOME: right after its own unlock
                sim["front"] = HOME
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


# ---------------------------------------------------------------- triggered, then left lying locked
KEY_GUARD = re.compile(r"dumpsys window \| grep -q isKeyguardShowing=true && input keyevent (223|224) \|\| echo GHOST_BLOCKED")


@pytest.fixture
def lying_locked(ghost, monkeypatch):
    """The phone was put down and has locked itself; the fake understands the lock-screen key guard."""
    mod, sim = ghost
    sim.update(locked=True, awake=False, unlocks=0, locks=0, keys=[])
    plain = mod.phone.shell

    def shell(cmd, timeout=30):
        m = KEY_GUARD.fullmatch(cmd)
        if m:
            sim["raw"].append(cmd)
            if not sim["locked"]:
                return "GHOST_BLOCKED\n"
            sim["keys"].append(int(m.group(1)))
            sim["awake"] = m.group(1) == "224"
            if sim["after"]:
                sim["after"]()
            return ""
        return plain(cmd, timeout)

    def unlock():
        sim["unlocks"] += 1
        sim["locked"], sim["awake"] = False, True
        sim["front"] = "com.whatsapp/.Conversation"            # what was open before the lock
        return "unlocked"

    def lock():
        sim["locks"] += 1
        sim["locked"], sim["awake"] = True, False
        return True
    monkeypatch.setattr(mod.phone, "shell", shell)
    monkeypatch.setattr(mod.phone, "unlock", unlock)
    monkeypatch.setattr(mod.phone, "lock", lock)
    monkeypatch.setattr(mod.phone, "pin_saved", lambda: True)
    monkeypatch.setattr(mod.phone, "unlock_paused", lambda: False)
    monkeypatch.setattr(mod.phone, "ensure_connected", lambda: None)
    monkeypatch.setattr(mod, "ALLOW_UNLOCK_FILE", mod.STATE_DIR / "allow_unlock")
    monkeypatch.setattr(mod, "OPENED_FILE", mod.STATE_DIR / "opened_by_ghost")
    monkeypatch.setattr(mod, "BUTTON_FILE", mod.STATE_DIR / "button.json")
    monkeypatch.setattr(mod, "OPENED_BY_GHOST", False)
    return mod, sim


def _run(mod, minutes=1, delay=300, voice=False, armed_unlocked=True):
    """armed_unlocked: the prank was armed with the phone open in the owner's hand (what `start` records)."""
    return mod.run(mod.argparse.Namespace(minutes=minutes, delay=delay, voice=voice, say=None, seed=4,
                                          may_unlock=armed_unlocked))


def test_locked_phone_without_permission_is_never_unlocked(lying_locked):
    mod, sim = lying_locked
    assert _run(mod) == 0
    assert sim["unlocks"] == 0 and sim["locked"] is True                    # still locked at the end
    assert sim["keys"] and sim["keys"][0] == 224 and set(sim["keys"]) <= {223, 224}   # it lit up by itself
    assert _touches(sim) == [] and sim["opened"] == []                      # no touch, no app
    assert {c[0] for c in sim["api"]} <= {"termux-torch", "termux-vibrate", "termux-tts-speak"}
    assert "ghost gone: finished" in mod.LOG_FILE.read_text()


def test_with_permission_it_unlocks_once_does_the_show_and_locks_again(lying_locked):
    mod, sim = lying_locked
    mod.ALLOW_UNLOCK_FILE.touch()
    assert _run(mod) == 0
    assert sim["unlocks"] == 1 and sim["locks"] == 1 and sim["locked"] is True
    assert [c for c, f in sim["sent"] if c.startswith("input swipe")]       # the full show ran
    assert all(not f.startswith("com.whatsapp") for c, f in sim["sent"] if c.startswith(("input swipe", "input tap")))


def test_someone_grabbing_the_unlocked_phone_gets_it_locked(lying_locked):
    mod, sim = lying_locked
    mod.ALLOW_UNLOCK_FILE.touch()
    count = {"n": 0}

    def friend():
        count["n"] += 1
        if count["n"] == 8:
            sim["front"] = "com.google.android.apps.photos/.Home"           # opens the gallery
    sim["after"] = friend
    assert _run(mod, minutes=5) == 0
    assert "took the phone back" in mod.LOG_FILE.read_text()
    assert sim["locks"] == 1 and sim["locked"] is True                      # not left open in their hands
    assert all(not f.startswith("com.google.android.apps.photos") for c, f in _touches(sim))


def test_no_unlock_during_a_call_or_near_a_shift_or_when_paused(lying_locked, monkeypatch):
    mod, sim = lying_locked
    mod.ALLOW_UNLOCK_FILE.touch()
    sim["call"] = True
    _run(mod)
    assert sim["unlocks"] == 0 and sim["keys"] == []                        # not even the screen
    sim["call"] = False
    soon = (dt.datetime.now() + dt.timedelta(minutes=10)).isoformat(timespec="minutes")
    mod.INTOUCH_SCHEDULE.write_text(json.dumps([{"start": soon}]))
    _run(mod)
    assert sim["unlocks"] == 0 and sim["keys"] == []
    mod.INTOUCH_SCHEDULE.unlink()
    monkeypatch.setattr(mod.phone, "unlock_paused", lambda: True)
    _run(mod)
    assert sim["unlocks"] == 0 and sim["locked"] is True                    # falls back to the locked show


def test_owner_unlocking_during_the_locked_show_ends_it_untouched(lying_locked):
    mod, sim = lying_locked
    count = {"n": 0}

    def owner():
        count["n"] += 1
        if count["n"] == 3:
            sim["locked"], sim["awake"] = False, True                        # fingerprint
    sim["after"] = owner
    _run(mod, minutes=5)
    assert "someone took it back" in mod.LOG_FILE.read_text()
    assert _touches(sim) == [] and sim["locks"] == 0                        # their phone, their screen
    with pytest.raises(mod.PhoneError):
        mod.key_if_locked(26)                                               # only wake/darken exist


def test_stop_during_the_five_minute_wait_means_nothing_happens(lying_locked):
    mod, sim = lying_locked
    mod.ALLOW_UNLOCK_FILE.touch()
    mod.STOP_FILE.touch()
    _run(mod)
    assert sim["unlocks"] == 0 and sim["keys"] == [] and sim["sent"] == []


def test_trigger_button_offers_five_minutes_one_minute_and_stop(lying_locked, monkeypatch):
    mod, sim = lying_locked
    monkeypatch.setattr(mod.shutil, "which", lambda name: "/bin/" + name)
    assert mod.main(["button", "--title", "Timer"]) == 0
    note = next(c for c in sim["api"] if c[0] == "termux-notification")
    args = dict(zip(note[1::1], note[2::1]))
    assert args["--title"] == "Timer" and "--ongoing" in note
    assert "start --delay 300" in args["--button1-action"] and "start --delay 60" in args["--button2-action"]
    assert args["--priority"] == "high"      # NOT lower: it shares one channel with the book-on alerts
    assert "may-unlock" not in " ".join(note)                               # a button can never grant that
    assert args["--button3-action"].endswith("stop --buzz")
    assert "ghost" not in (args["--title"] + args["--content"]).lower()     # nothing on screen gives it away
    assert json.loads(mod.BUTTON_FILE.read_text())["title"] == "Timer"
    sim["api"].clear()
    mod.BUTTON_FILE.unlink()
    assert mod.main(["button", "--if-wanted", "--quiet"]) == 0 and sim["api"] == []   # not wanted: not posted


def test_allow_unlock_is_the_owners_switch(lying_locked, capsys):
    mod, _ = lying_locked
    assert not mod.unlock_allowed()
    mod.main(["allow-unlock", "on"])
    assert mod.unlock_allowed() and "locks it again" in capsys.readouterr().out
    mod.main(["allow-unlock", "off"])
    assert not mod.unlock_allowed()


# ---------------------------------------------------------------- review fixes
def test_switch_on_but_armed_from_the_lock_screen_never_unlocks(lying_locked):
    # Anyone can press a notification button on a locked phone. That must never open it.
    mod, sim = lying_locked
    mod.ALLOW_UNLOCK_FILE.touch()
    _run(mod, armed_unlocked=False)
    assert sim["unlocks"] == 0 and sim["locked"] is True


def test_arming_on_a_locked_phone_never_grants_unlocking(lying_locked, monkeypatch, capsys):
    mod, sim = lying_locked
    spawned = []
    monkeypatch.setattr(mod, "_spawn", lambda cmd, alive=None, name="launch": (spawned.append(cmd), True)[1])
    mod.ALLOW_UNLOCK_FILE.touch()                                            # even with the switch on
    assert mod.main(["start", "--delay", "300", "--buzz"]) == 0              # the pocket gesture: armed ...
    assert "--may-unlock" not in spawned[0]                                   # ... but it can never unlock
    assert sim["sent"] == []                                                  # and nothing was sent to a locked phone
    assert sim["api"].count(("termux-vibrate", "-f", "-d", str(mod.BUZZ_MS))) == 1       # one buzz = armed
    sim.update(locked=False, awake=True, call=True)
    spawned.clear()
    sim["api"].clear()
    assert mod.main(["start", "--buzz"]) == 1 and spawned == []              # never during a call
    assert sim["api"].count(("termux-vibrate", "-f", "-d", str(mod.BUZZ_MS))) == 3       # three buzzes = refused
    sim["call"] = False
    assert mod.main(["start", "--delay", "300"]) == 0 and "--may-unlock" in spawned[0]   # armed with the phone open
    assert ("cmd statusbar collapse", mod_home()) in sim["sent"] and sim["front"] == mod_home()
    mod.ALLOW_UNLOCK_FILE.unlink()
    spawned.clear()
    assert mod.main(["start"]) == 0 and "--may-unlock" not in spawned[0]     # switch off: never


def mod_home():
    return HOME


def test_start_refuses_when_the_phone_cannot_be_controlled(lying_locked, monkeypatch, capsys):
    mod, sim = lying_locked
    monkeypatch.setattr(mod.phone, "ensure_connected", lambda: (_ for _ in ()).throw(mod.PhoneError("adb: device offline")))
    assert mod.main(["start", "--buzz"]) == 1
    assert "can't control the phone" in capsys.readouterr().out


def test_allow_unlock_lapses_by_itself(lying_locked, monkeypatch):
    mod, _ = lying_locked
    mod.main(["allow-unlock", "on"])
    assert mod.unlock_switch_on()
    old = mod.time.time() - 13 * 3600
    mod.os.utime(mod.ALLOW_UNLOCK_FILE, (old, old))
    assert not mod.unlock_switch_on() and not mod.unlock_allowed()


def test_owner_unlocking_just_as_it_wakes_keeps_his_phone(lying_locked, monkeypatch):
    mod, sim = lying_locked
    mod.ALLOW_UNLOCK_FILE.touch()

    def already():
        sim["locked"], sim["awake"], sim["front"] = False, True, "com.whatsapp/.Conversation"
        return "already"                                                    # he unlocked it himself
    monkeypatch.setattr(mod.phone, "unlock", already)
    _run(mod)
    assert "someone took it back" in mod.LOG_FILE.read_text()
    assert _touches(sim) == [] and sim["locks"] == 0 and sim["front"].startswith("com.whatsapp")
    assert not mod.OPENED_FILE.exists()


def test_pin_typed_but_unlock_errored_still_gets_locked(lying_locked, monkeypatch):
    mod, sim = lying_locked
    mod.ALLOW_UNLOCK_FILE.touch()

    def typed_then_link_dropped():
        sim["unlocks"] += 1
        sim["locked"], sim["awake"] = False, True                            # it did open
        mod.phone.SECRET_ENTERED = True
        raise mod.PhoneError("adb: device offline")
    monkeypatch.setattr(mod.phone, "unlock", typed_then_link_dropped)
    _run(mod)
    assert sim["locks"] == 1 and sim["locked"] is True and not mod.OPENED_FILE.exists()
    monkeypatch.setattr(mod.phone, "SECRET_ENTERED", False)


def test_lock_that_does_not_take_is_reported_not_claimed(lying_locked, monkeypatch):
    mod, sim = lying_locked
    mod.ALLOW_UNLOCK_FILE.touch()
    monkeypatch.setattr(mod.phone, "lock", lambda: False)                    # power key did not register
    _run(mod)
    assert "could NOT be confirmed locked" in mod.LOG_FILE.read_text()
    assert "locked the phone again" not in mod.LOG_FILE.read_text()
    assert any(c[0] == "termux-notification" and "Check your phone is locked" in c for c in sim["api"])
    assert mod.OPENED_FILE.exists()                                          # left for the service to close


def test_call_during_an_unlocked_show_is_waited_out_then_locked(lying_locked):
    mod, sim = lying_locked
    mod.ALLOW_UNLOCK_FILE.touch()
    count = {"n": 0, "polls": 0}

    def ring():
        count["n"] += 1
        if count["n"] == 8:
            sim["call"] = True
    sim["after"] = ring
    real_in_call = mod.phone.in_call

    def in_call():
        if sim["call"]:
            count["polls"] += 1
            if count["polls"] > 6:
                sim["call"] = False                                           # the call ends
        return real_in_call()
    mod.phone.in_call = in_call
    _run(mod, minutes=5)
    assert "a phone call" in mod.LOG_FILE.read_text()
    assert sim["locks"] == 1 and sim["locked"] is True                      # locked once the call was over


def test_home_is_pressed_at_once_after_the_ghosts_unlock(lying_locked):
    mod, sim = lying_locked
    mod.ALLOW_UNLOCK_FILE.touch()
    _run(mod)
    i = sim["sent"].index(("input keyevent 3", "com.whatsapp/.Conversation"))
    assert not [c for c, f in sim["sent"][:i] if f.startswith("com.whatsapp")]   # nothing before it in that app


# ---------------------------------------------------------------- the secret gesture
def test_gesture_is_down_up_down_up_pressed_briskly(ghost):
    mod, _ = ghost
    g = mod.Gesture()
    assert [g.feed(k, t) for k, t in zip(("minus", "plus", "minus", "plus"), (0, 0.4, 0.8, 1.2))] == [False, False, False, True]
    assert [g.feed(k, t) for k, t in zip(("minus", "plus", "minus", "plus"), (10, 10.4, 12.5, 12.9))] == [False] * 4   # a pause
    g = mod.Gesture()
    assert not any(g.feed("minus", t) for t in (0, 0.2, 0.4, 0.6, 0.8))                  # turning the volume down
    g = mod.Gesture()
    assert not any(g.feed(k, t) for k, t in zip(("plus", "minus", "plus", "plus"), (0, 0.3, 0.6, 0.9)))
    g = mod.Gesture()                                                                    # extra presses before it still count
    assert [g.feed(k, t) for k, t in zip(("minus", "minus", "plus", "minus", "plus"), (0, 0.3, 0.6, 0.9, 1.2))][-1] is True
    g = mod.Gesture()                                                                    # starting with the upper button works too
    assert [g.feed(k, t) for k, t in zip(("plus", "minus", "plus", "minus"), (0, 0.5, 1.0, 1.5))] == [False, False, False, True]
    g = mod.Gesture()                                                                    # unhurried: 1.8 s between presses
    assert [g.feed(k, t) for k, t in zip(("minus", "plus", "minus", "plus"), (0, 1.8, 3.6, 5.4))][-1] is True
    g = mod.Gesture()     # what the owner really pressed on 4 Dec: down, down ... down, up -- and then three ups
    assert not any(g.feed(k, t) for k, t in zip(("minus", "minus", "minus", "plus"), (0, 0.9, 6.4, 7.1)))
    assert not any(g.feed("plus", t) for t in (100, 100.5, 101.3))
    g = mod.Gesture()     # one match does not leave half a gesture behind
    assert [g.feed(k, t) for k, t in zip(("minus", "plus", "minus", "plus", "minus", "plus"), (0, .4, .8, 1.2, 1.6, 2.0))].count(True) == 1


def test_only_volume_key_presses_are_read_from_the_event_stream(ghost):
    mod, _ = ghost
    rx = mod._VOLUME_KEY_RE
    assert rx.search("/dev/input/event3: EV_KEY       KEY_VOLUMEDOWN       DOWN").group(1) == "DOWN"
    assert rx.search("/dev/input/event0: EV_KEY       KEY_VOLUMEUP         DOWN").group(1) == "UP"
    assert not rx.search("/dev/input/event3: EV_KEY       KEY_VOLUMEDOWN       UP")      # the release
    assert not rx.search("/dev/input/event6: EV_KEY       KEY_POWER            DOWN")
    assert not rx.search("/dev/input/event2: EV_ABS       ABS_MT_POSITION_X    0000021c")   # touches are ignored


def test_gesture_arms_with_the_owners_settings_and_listener_follows_the_switch(lying_locked, monkeypatch, capsys):
    mod, sim = lying_locked
    monkeypatch.setattr(mod, "GESTURE_FILE", mod.STATE_DIR / "gesture.json")
    monkeypatch.setattr(mod, "LISTEN_PID", mod.STATE_DIR / "listen.pid")
    spawned = []
    monkeypatch.setattr(mod, "_spawn", lambda cmd, alive=None, name="launch": (spawned.append((cmd, name)), True)[1])
    assert mod.main(["gesture", "--if-wanted"]) == 0 and spawned == []                  # off: nothing runs
    assert mod.main(["gesture", "on", "--delay", "300", "--minutes", "3"]) == 0
    assert spawned and spawned[0][0][-1] == "listen" and spawned[0][1] == "listen"
    assert "DOWN, UP, DOWN, UP" in capsys.readouterr().out
    assert mod.gesture_settings() == {"delay": 300.0, "minutes": 3.0, "voice": False}
    ran = []
    monkeypatch.setattr(mod.subprocess, "run", lambda cmd, **k: ran.append(cmd))
    mod.arm_from_gesture(mod.gesture_settings())
    assert ran and ran[0][2:] == ["start", "--delay=300.0", "--minutes=3.0", "--buzz"]
    assert "--may-unlock" not in ran[0]                                                   # only `start` decides that
    mod.main(["gesture", "on", "--delay", "99999"])
    assert mod.gesture_settings()["delay"] == 600                                         # capped at 10 minutes
    assert mod.main(["gesture", "off"]) == 0 and mod.gesture_settings() is None


def test_listener_reads_the_stream_arms_once_and_stops_when_switched_off(lying_locked, monkeypatch):
    mod, sim = lying_locked
    monkeypatch.setattr(mod, "GESTURE_FILE", mod.STATE_DIR / "gesture.json")
    monkeypatch.setattr(mod, "LISTEN_PID", mod.STATE_DIR / "listen.pid")
    mod.GESTURE_FILE.write_text(json.dumps({"delay": 300, "minutes": 3, "voice": False}))
    lines = ["/dev/input/event3: EV_KEY       KEY_VOLUMEDOWN       DOWN", "/dev/input/event3: EV_KEY       KEY_VOLUMEDOWN       UP",
             "/dev/input/event0: EV_KEY       KEY_VOLUMEUP         DOWN", "/dev/input/event0: EV_KEY       KEY_VOLUMEUP         UP",
             "/dev/input/event3: EV_KEY       KEY_VOLUMEDOWN       DOWN", "/dev/input/event0: EV_KEY       KEY_VOLUMEUP         DOWN",
             "/dev/input/event2: EV_ABS       ABS_MT_POSITION_X    0000021c"]
    armed = []

    def arm(cfg):
        armed.append(cfg)
        mod.GESTURE_FILE.unlink()                                                         # owner switches it off

    class Stream:
        stdout = iter(lines)

        def kill(self):
            pass
    monkeypatch.setattr(mod, "arm_from_gesture", arm)
    monkeypatch.setattr(mod.phone, "_adb_bin", lambda: "adb")
    monkeypatch.setattr(mod.subprocess, "Popen", lambda *a, **k: Stream())
    assert mod.listen() == 0
    assert len(armed) == 1 and not mod.LISTEN_PID.exists()
    assert "gesture seen" in mod.LOG_FILE.read_text()


def test_a_process_in_another_security_context_still_counts_as_running(lying_locked, monkeypatch):
    # Seen on the phone: asked from an adb shell, a listener started by the Termux app answers the
    # liveness check with "permission denied" -- which once started three listeners.
    mod, _ = lying_locked
    monkeypatch.setattr(mod, "LISTEN_PID", mod.STATE_DIR / "listen.pid")
    mod.LISTEN_PID.write_text("4242")
    mod.PID_FILE.write_text("4243")

    def denied(pid, sig):
        raise PermissionError(1, "Operation not permitted")
    monkeypatch.setattr(mod.os, "kill", denied)
    assert mod.listener_pid() == 4242 and mod.running_pid() == 4243

    def gone(pid, sig):
        raise ProcessLookupError(3, "No such process")
    monkeypatch.setattr(mod.os, "kill", gone)
    assert mod.listener_pid() is None and mod.running_pid() is None
