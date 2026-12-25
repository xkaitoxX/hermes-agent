"""Automatic unlock in the phone-control skill: PIN / password / pattern, verified, one try only."""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "skills" / "android" / "phone-control" / "scripts"))
import phone  # noqa: E402

PIN_PAD = [{"desc": "PIN area", "text": "", "cls": "EditText", "id": "", "pkg": "com.android.systemui",
            "bounds": [0, 1505, 1216, 1583]}] + [
    {"desc": d, "text": "", "cls": "ViewGroup", "id": "", "pkg": "com.android.systemui", "bounds": [0, 0, 10, 10]}
    for d in "1234567890"]
PATTERN_VIEW = [{"desc": "", "text": "", "cls": "com.android.internal.widget.LockPatternView",
                 "id": "com.android.systemui:id/lockPatternView", "pkg": "com.android.systemui",
                 "bounds": [100, 1200, 1000, 2100]}]


@pytest.fixture
def fake_phone(tmp_path, monkeypatch):
    monkeypatch.setattr(phone, "PIN_FILE", tmp_path / "unlock-pin")
    monkeypatch.setattr(phone, "UNLOCK_BLOCK_FILE", tmp_path / "unlock_blocked")
    monkeypatch.setattr(phone, "STATE_DIR", tmp_path)
    monkeypatch.setattr(phone.time, "sleep", lambda s: None)
    sim = {"locked": True, "screen": PIN_PAD, "accept": None, "shell": [], "call": 0,
           "focus": "mCurrentFocus=Window{4560a6f u0 NotificationShade}"}

    def shell(cmd, timeout=30):
        sim["shell"].append(cmd)
        if cmd.startswith("wm size"):
            return "Physical size: 1216x2688"
        if "telephony.registry" in cmd:
            return f"  mCallState={sim['call']}\n"
        if "mCurrentFocus" in cmd:
            return sim["focus"]
        if sim["accept"] and sim["accept"] in cmd:
            sim["locked"] = False
        return ""

    monkeypatch.setattr(phone, "shell", shell)
    monkeypatch.setattr(phone, "screen_state", lambda: {"awake": True, "locked": sim["locked"]})
    monkeypatch.setattr(phone, "dump_screen", lambda: sim["screen"])
    return sim


def test_already_unlocked_types_nothing(fake_phone):
    fake_phone["locked"] = False
    assert phone.unlock() == "already"
    assert not any("input text" in c for c in fake_phone["shell"])


def test_pin_unlocks_once_and_is_verified(fake_phone):
    phone.PIN_FILE.write_text("4826")
    fake_phone["accept"] = "keyevent 66"
    assert phone.unlock() == "unlocked"
    assert sum("input text" in c for c in fake_phone["shell"]) == 1


WRONG_PIN = [{"desc": "", "text": "Wrong PIN", "cls": "TextView", "id": "", "pkg": "com.android.systemui",
               "bounds": [0, 900, 1216, 960]}]


def test_wrong_pin_pauses_further_unlocks(fake_phone):
    phone.PIN_FILE.write_text("0000")
    fake_phone["screen"] = PIN_PAD + WRONG_PIN  # Android says the PIN was wrong
    with pytest.raises(phone.PhoneError, match="paused"):
        phone.unlock()
    assert phone.unlock_paused()
    typed = sum("input text" in c for c in fake_phone["shell"])
    with pytest.raises(phone.PhoneError, match="paused"):
        phone.unlock()
    assert sum("input text" in c for c in fake_phone["shell"]) == typed  # no second PIN entry
    phone.resume_unlock()  # the user unlocked by hand
    assert not phone.unlock_paused()


def test_unlock_that_did_not_register_does_not_pause(fake_phone):
    # Touches blocked (pocket mode): no wrong-PIN message, so Android counted nothing.
    phone.PIN_FILE.write_text("4826")
    with pytest.raises(phone.PhoneError, match="no wrong-PIN message"):
        phone.unlock()
    assert not phone.unlock_paused()


def test_no_saved_secret_says_how_to_set_it(fake_phone):
    with pytest.raises(phone.PhoneError, match="set-unlock"):
        phone.unlock()


def test_pattern_is_drawn_on_the_right_dots(fake_phone):
    phone.PIN_FILE.write_text("pattern:14789")
    fake_phone["screen"] = PATTERN_VIEW
    fake_phone["accept"] = "motionevent UP"
    assert phone.unlock() == "unlocked"
    drawn = next(c for c in fake_phone["shell"] if "motionevent DOWN" in c)
    assert drawn.startswith("input motionevent DOWN 250 1350")      # dot 1 = top-left centre
    assert drawn.endswith("input motionevent UP 850 1950")          # dot 9 = bottom-right centre


def test_pin_saved_but_pattern_screen_enters_nothing(fake_phone):
    phone.PIN_FILE.write_text("4826")
    fake_phone["screen"] = PATTERN_VIEW
    with pytest.raises(phone.PhoneError, match="asks for a pattern"):
        phone.unlock()
    assert not any("input text" in c or "motionevent" in c for c in fake_phone["shell"])


def _entered_anything(sim) -> bool:
    return any("input text" in c or "motionevent" in c or "keyevent 66" in c for c in sim["shell"])


def test_no_unlock_during_a_call(fake_phone):
    phone.PIN_FILE.write_text("482915")
    fake_phone["call"] = 2  # off-hook
    with pytest.raises(phone.PhoneError, match="call"):
        phone.unlock()
    assert not _entered_anything(fake_phone)
    assert not phone.UNLOCK_BLOCK_FILE.exists()  # a call is not a failed unlock


def test_call_screen_in_front_enters_nothing(fake_phone):
    # The bouncer looked fine, but by typing time the in-call screen is the focused window.
    phone.PIN_FILE.write_text("482915")
    fake_phone["focus"] = "mCurrentFocus=Window{1 u0 com.google.android.dialer/com.android.dialer.incall.activity.ui.InCallActivity}"
    with pytest.raises(phone.PhoneError, match="nothing was entered"):
        phone.unlock()
    assert not _entered_anything(fake_phone)


def test_pattern_points_grid():
    assert phone._pattern_points("159", [0, 0, 300, 300]) == [(50, 50), (150, 150), (250, 250)]


# ---- 4 Dec 2026: a REDMAGIC phone on charge shows its charging animation over the lock screen
CHARGE = "mCurrentFocus=Window{1944baf u0 cn.nubia.redmagickyi/cn.nubia.redmagickyi.redmagicapp.PowerChargeActivity}"
SHADE = "mCurrentFocus=Window{17c9ce5 u0 NotificationShade}"


def test_charging_animation_over_the_lock_screen_does_not_stop_the_unlock(fake_phone):
    phone.PIN_FILE.write_text("482915")
    fake_phone["screen"] = []                                 # no PIN pad yet
    fake_phone["focus"] = CHARGE
    real_shell = phone.shell

    def shell(cmd, timeout=30):
        if cmd == "wm dismiss-keyguard":                      # Android brings the PIN pad up
            fake_phone["screen"] = PIN_PAD
            fake_phone["focus"] = SHADE
        return real_shell(cmd, timeout)
    phone.shell = shell
    try:
        fake_phone["accept"] = "keyevent 66"
        assert phone.unlock() == "unlocked"
    finally:
        phone.shell = real_shell
    assert sum("input text" in c for c in fake_phone["shell"]) == 1
    assert not any("input swipe" in c for c in fake_phone["shell"])   # no touch was needed


def test_alarm_over_the_lock_screen_is_never_swiped(fake_phone):
    phone.PIN_FILE.write_text("482915")
    fake_phone["screen"] = []
    fake_phone["focus"] = "mCurrentFocus=Window{1 u0 com.google.android.deskclock/com.android.deskclock.alarms.AlarmActivity}"
    with pytest.raises(phone.PhoneError, match="Could not bring up"):
        phone.unlock()
    assert not any("input swipe" in c for c in fake_phone["shell"]) and not _entered_anything(fake_phone)


@pytest.mark.parametrize("front", [
    "mCurrentFocus=Window{1 u0 com.whatsapp/com.whatsapp.voipcalling.VoipActivityV2}",       # a ringing VoIP call
    "mCurrentFocus=Window{1 u0 org.thoughtcrime.securesms/.WebRtcCallActivity}",
    "mCurrentFocus=Window{1 u0 com.android.camera/.Camera}",
    "mCurrentFocus=null",
])
def test_nothing_over_the_lock_screen_is_ever_swiped(fake_phone, front):
    phone.PIN_FILE.write_text("482915")
    fake_phone["screen"] = []
    fake_phone["focus"] = front
    with pytest.raises(phone.PhoneError):
        phone.unlock()
    assert not any("input swipe" in c for c in fake_phone["shell"]) and not _entered_anything(fake_phone)


def test_plain_lock_screen_is_still_swiped_when_nothing_else_works(fake_phone):
    phone.PIN_FILE.write_text("482915")
    fake_phone["screen"] = []                                 # the pad never comes; focus is the lock screen
    with pytest.raises(phone.PhoneError, match="Could not bring up"):
        phone.unlock()
    assert sum("input swipe" in c for c in fake_phone["shell"]) == 2 and not _entered_anything(fake_phone)


def test_pin_is_typed_in_the_same_command_that_checks_the_lock_screen(fake_phone):
    phone.PIN_FILE.write_text("482915")
    fake_phone["accept"] = "keyevent 66"
    assert phone.unlock() == "unlocked"
    typed = [c for c in fake_phone["shell"] if "input text" in c]
    assert len(typed) == 1
    assert typed[0].startswith("if dumpsys window | grep -m 1 mCurrentFocus | grep -q -E 'NotificationShade")
    assert "mCallState=[12]" in typed[0] and typed[0].endswith("else echo NOT_LOCKSCREEN; fi")


def test_last_moment_change_of_window_means_nothing_was_typed(fake_phone):
    phone.PIN_FILE.write_text("482915")
    real_shell = phone.shell
    phone.shell = lambda cmd, timeout=30: "NOT_LOCKSCREEN\n" if "input text" in cmd else real_shell(cmd, timeout)
    try:
        with pytest.raises(phone.PhoneError, match="nothing was entered"):
            phone.unlock()
    finally:
        phone.shell = real_shell
    assert phone.SECRET_ENTERED is False and not phone.unlock_paused()


def test_two_unread_misses_in_a_row_pause_auto_unlock(fake_phone):
    # The saved PIN is out of date and its "wrong PIN" message cannot be read (charging animation
    # in front): the second try must be the last.
    phone.PIN_FILE.write_text("482915")
    with pytest.raises(phone.PhoneError, match="no wrong-PIN message"):
        phone.unlock()
    assert not phone.unlock_paused()
    with pytest.raises(phone.PhoneError, match="entered twice"):
        phone.unlock()
    assert phone.unlock_paused()
    typed = sum("input text" in c for c in fake_phone["shell"])
    with pytest.raises(phone.PhoneError, match="paused"):
        phone.unlock()
    assert sum("input text" in c for c in fake_phone["shell"]) == typed == 2


def test_a_good_unlock_clears_the_miss_count(fake_phone):
    phone.PIN_FILE.write_text("482915")
    with pytest.raises(phone.PhoneError):
        phone.unlock()                                        # one unread miss
    fake_phone["accept"] = "keyevent 66"
    assert phone.unlock() == "unlocked"
    fake_phone["locked"], fake_phone["accept"] = True, None
    with pytest.raises(phone.PhoneError, match="no wrong-PIN message"):
        phone.unlock()                                        # counts as the first again
    assert not phone.unlock_paused()


def test_pad_up_but_charging_animation_in_front_asks_for_the_pad_again(fake_phone):
    phone.PIN_FILE.write_text("482915")
    fake_phone["focus"] = CHARGE                              # pad is in the dump, but not in front
    real_shell = phone.shell

    def shell(cmd, timeout=30):
        if cmd == "wm dismiss-keyguard":
            fake_phone["focus"] = SHADE
        return real_shell(cmd, timeout)
    phone.shell = shell
    try:
        fake_phone["accept"] = "keyevent 66"
        assert phone.unlock() == "unlocked"
    finally:
        phone.shell = real_shell


def test_secret_entered_flag_marks_the_point_of_no_retry(fake_phone):
    phone.PIN_FILE.write_text("482915")
    with pytest.raises(phone.PhoneError):
        phone.unlock()                                        # typed, did not unlock
    assert phone.SECRET_ENTERED is True
    fake_phone["locked"] = False
    assert phone.unlock() == "already" and phone.SECRET_ENTERED is False


# ---- opening an app ------------------------------------------------------------------------------
LAUNCHERS = ("{n} activities found:\n  Activity #0:\n    priority=0 preferredOrder=0 match=0x108000 "
             "specificIndex=-1 isDefault=false\n    com.example.app/crc64abc.SplashActivity\n")
STARTED = "Starting: Intent { act=android.intent.action.MAIN cat=[android.intent.category.LAUNCHER] cmp=%s }\n"


def _launching(monkeypatch, listing, started=STARTED % "com.example.app/crc64abc.SplashActivity"):
    ran = []

    def shell(cmd, timeout=30):
        ran.append(cmd)
        return listing if cmd.startswith("cmd package") else started
    monkeypatch.setattr(phone, "shell", shell)
    return ran


def test_open_app_starts_the_launcher_activity_and_never_uses_monkey(monkeypatch):
    # `monkey -p <pkg> 1` switched the owner's Auto-rotate ON every time (measured 24 Dec 2026).
    ran = _launching(monkeypatch, LAUNCHERS.format(n=1))
    phone.open_app("com.example.app")
    assert not any("monkey" in c for c in ran)
    assert ran == ["cmd package query-activities --brief -a android.intent.action.MAIN "
                   "-c android.intent.category.LAUNCHER com.example.app",
                   # exactly what a home-screen icon sends: a running app comes forward where it was
                   "am start -a android.intent.action.MAIN -c android.intent.category.LAUNCHER "
                   "-f 0x10200000 -n com.example.app/crc64abc.SplashActivity"]


def test_open_app_takes_the_first_icon_of_an_app_that_has_two(monkeypatch):
    two = LAUNCHERS.format(n=2) + ("  Activity #1:\n    priority=0 preferredOrder=0 match=0x108000 specificIndex=-1 "
                                    "isDefault=false\n    com.example.app/.SecondIcon\n")
    ran = _launching(monkeypatch, two)
    phone.open_app("com.example.app")
    assert ran[-1].endswith(" -n com.example.app/crc64abc.SplashActivity")


@pytest.mark.parametrize("answer", ["No activities found\n", "", "1 activities found:\n    com.example.application/.Main\n"])
def test_open_app_of_something_not_installed_says_so_and_starts_nothing(monkeypatch, answer):
    ran = _launching(monkeypatch, answer)
    with pytest.raises(phone.PhoneError, match="not installed"):
        phone.open_app("com.example.app")
    assert len(ran) == 1 and "am start" not in ran[0]


def test_open_app_reports_a_start_that_android_refused(monkeypatch):
    _launching(monkeypatch, LAUNCHERS.format(n=1),
               "Starting: Intent { ... }\nError type 3\nError: Activity class {com.example.app/.Main} does not exist.\n")
    with pytest.raises(phone.PhoneError, match="does not exist"):
        phone.open_app("com.example.app")


def test_open_app_is_not_fooled_by_an_activity_with_error_in_its_name(monkeypatch):
    listing = "1 activities found:\n  Activity #0:\n    priority=0\n    com.example.app/.ErrorReportActivity\n"
    _launching(monkeypatch, listing, STARTED % "com.example.app/.ErrorReportActivity")
    phone.open_app("com.example.app")


@pytest.mark.parametrize("power, want", [
    ("  mWakefulness=Awake\n  mLastSleepTime=264267987 (333244 ms ago)\n", {"awake": True, "asleep_s": None}),
    ("  mWakefulness=Dozing\n  mLastSleepTime=264267987 (333244 ms ago)\n", {"awake": False, "asleep_s": 333.244}),
    ("  mWakefulness=Asleep\n  mLastSleepTime=1 (90 ms ago)\n", {"awake": False, "asleep_s": 0.09}),
    ("  mWakefulness=Asleep\n", {"awake": False, "asleep_s": None}),
    ("  mWakefulness=Dreaming\n  mLastSleepTime=1 (900000 ms ago)\n", {"awake": True, "asleep_s": None}),
])
def test_rest_state_reads_whether_the_screen_is_off_and_for_how_long(monkeypatch, power, want):
    asked = []
    monkeypatch.setattr(phone, "shell", lambda cmd, timeout=30: asked.append(cmd) or power)
    assert phone.rest_state() == want
    assert asked[0].startswith("dumpsys power") and "mWakefulness=|mLastSleepTime=" in asked[0]


def test_rest_state_that_cannot_be_read_is_an_error_not_a_guess(monkeypatch):
    monkeypatch.setattr(phone, "shell", lambda cmd, timeout=30: "")
    with pytest.raises(phone.PhoneError):
        phone.rest_state()


def test_the_input_guard_is_asked_before_anything_that_touches_the_screen(monkeypatch):
    sent, asked = [], []
    monkeypatch.setattr(phone, "adb", lambda *a, **k: (sent.append(a[1]), "")[1])
    monkeypatch.setattr(phone, "INPUT_GUARD", lambda: asked.append(1))
    touching = ["input tap 5 5", "input keyevent 3", "input swipe 1 2 3 4 200", "wm dismiss-keyguard",
                "am start -a android.intent.action.MAIN -n a/.B", "input text abc"]
    looking = ["dumpsys power | grep mWakefulness=", "wm size", "cmd package resolve-activity --brief x",
               "am startservice -n com.termux/.app.RunCommandService", "dumpsys input_method | grep mInputShown"]
    for cmd in touching + looking:
        phone.shell(cmd)
    assert len(asked) == len(touching) and sent == touching + looking

    def stop():
        raise RuntimeError("hands off")
    monkeypatch.setattr(phone, "INPUT_GUARD", stop)
    sent.clear()
    with pytest.raises(RuntimeError):
        phone.shell("input tap 5 5")
    assert sent == []                                                          # refused before it was sent
    phone.shell("dumpsys power | grep mWakefulness=")
    monkeypatch.setattr(phone, "INPUT_GUARD", None)
    phone.shell("input tap 5 5")
    assert sent == ["dumpsys power | grep mWakefulness=", "input tap 5 5"]


def _guarded(fake_phone, monkeypatch, guard):
    """fake_phone, with what the real phone.shell() does first: ask the guard before touching the screen."""
    plain = phone.shell
    seen = []

    def shell(cmd, timeout=30):
        if phone.INPUT_GUARD is not None and phone._TOUCHES_SCREEN.match(cmd):
            phone.INPUT_GUARD()
        seen.append((cmd, phone.INPUT_GUARD))
        return plain(cmd, timeout)
    monkeypatch.setattr(phone, "shell", shell)
    monkeypatch.setattr(phone, "INPUT_GUARD", guard)
    return seen


class _Hand(Exception):
    pass


def test_unlock_asks_the_guard_until_the_pin_and_then_finishes_undisturbed(fake_phone, monkeypatch):
    phone.PIN_FILE.write_text("4826")
    fake_phone["accept"] = "keyevent 66"
    asked = []
    guard = lambda: asked.append(len(fake_phone["shell"]))  # noqa: E731
    seen = _guarded(fake_phone, monkeypatch, guard)
    assert phone.unlock() == "unlocked"
    pin_at = next(i for i, (c, _) in enumerate(seen) if "input text" in c)
    assert asked and all(g is None for _, g in seen[pin_at:])                 # PIN, ENTER, verdict: nobody asked
    assert any("keyevent 66" in c for c, _ in seen[pin_at:])
    assert all(g is guard for _, g in seen[:pin_at])
    assert phone.INPUT_GUARD is guard                                          # asking again afterwards


def test_a_hand_at_the_last_moment_means_the_pin_is_never_typed(fake_phone, monkeypatch):
    phone.PIN_FILE.write_text("4826")
    fake_phone["accept"] = "keyevent 66"
    calls = []

    def guard():                                                               # the hand arrives once the pad is up
        calls.append(1)
        if any("mCurrentFocus" in c for c in fake_phone["shell"]):
            raise _Hand()
    _guarded(fake_phone, monkeypatch, guard)
    with pytest.raises(_Hand):
        phone.unlock()
    assert not any("input text" in c for c in fake_phone["shell"]) and phone.SECRET_ENTERED is False
    assert fake_phone["locked"] and phone.INPUT_GUARD is guard and calls


def test_the_guard_is_back_after_an_unlock_that_failed(fake_phone, monkeypatch):
    phone.PIN_FILE.write_text("0000")
    fake_phone["screen"] = PIN_PAD + WRONG_PIN
    guard = lambda: None  # noqa: E731
    _guarded(fake_phone, monkeypatch, guard)
    with pytest.raises(phone.PhoneError, match="paused"):
        phone.unlock()
    assert phone.INPUT_GUARD is guard
