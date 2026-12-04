#!/usr/bin/env python3
"""Ghost mode: a harmless prank -- the phone "moves by itself" for a couple of minutes.

    ghost.py gesture on|off                                               secret trigger: volume buttons in turn, 4 presses
    ghost.py button                                                       put the trigger in the notifications
    ghost.py start [--minutes 2] [--delay 20] [--voice] [--say "text"]   start (after a delay)
    ghost.py allow-unlock on|off                                          may it unlock a locked phone?
    ghost.py stop                                                         stop now
    ghost.py status                                                       running? why did it stop?
    ghost.py plan [--minutes 2]                                           print what it would do

What the "ghost" may do (and nothing else): flick between home-screen pages, drop the quick-settings
panel and push it back, flicker the torch, buzz, show a spooky message on screen, whisper (only
with --voice), and type 666 on the calculator.

What it can never do, by construction:
  * type text anywhere, or tap anything except the calculator's own "6" key;
  * touch any other app: every touch is sent together with a check, on the phone itself, that the
    home screen (or the calculator it opened) is still the window in front -- so the moment a
    person opens any app, nothing more reaches it and the ghost stops;
  * show private content: it opens quick settings, not notifications, and never the recent apps;
  * unlock the phone -- unless the owner switched that on (`allow-unlock on`, lasts 12 hours) and
    armed the prank on an unlocked phone; then it unlocks with phone-control's own unlock and
    locks the phone again at the end;
  * run during a call, or near a work shift's book-on time;
  * run for more than 10 minutes, or wait more than 10 minutes to begin.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import math
import os
import random
import re
import shlex
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "phone-control" / "scripts"))
import phone  # noqa: E402  (sibling skill)
from phone import PhoneError  # noqa: E402

_STATE = Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local" / "state"))
STATE_DIR = _STATE / "ghost-prank"
PID_FILE = STATE_DIR / "ghost.pid"
STOP_FILE = STATE_DIR / "stop"
LOG_FILE = STATE_DIR / "ghost.log"
INTOUCH_SCHEDULE = _STATE / "intouch" / "schedule.json"
ALLOW_UNLOCK_FILE = STATE_DIR / "allow_unlock"   # the owner's own choice: `ghost.py allow-unlock on`
ALLOW_UNLOCK_HOURS = 12                          # ... which switches itself off again after this long
OPENED_FILE = STATE_DIR / "opened_by_ghost"      # exists from the ghost's unlock until the phone is locked again
BUTTON_FILE = STATE_DIR / "button.json"          # the trigger notification is wanted (re-posted after a restart)
GESTURE_FILE = STATE_DIR / "gesture.json"        # the volume-key trigger is wanted, and what it starts
LISTEN_PID = STATE_DIR / "listen.pid"
KEYGUARD = "isKeyguardShowing=true"              # what `dumpsys window` says while the phone is locked

MAX_MINUTES = 10
MAX_DELAY_S = 600
SHIFT_GUARD_MIN = 30   # keep clear of a shift start by this much either side (auto book-on needs the phone)
CALCULATORS = ("com.google.android.calculator", "com.zte.calculator", "cn.nubia.calculator2",
               "com.android.calculator2", "com.miui.calculator", "com.sec.android.app.popupcalculator")
LINES = ["I can see you", "Who is holding me?", "Put me down...", "It is cold in here", "Behind you",
         "Do not look at the screen", "I am still here", "Let me out"]
HOME_FOCUS = "[Ll]auncher"   # what the focused window's name contains on the home screen


class Stopped(Exception):
    """Raised inside an effect when the ghost must stop at once."""


def log(msg: str) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    with LOG_FILE.open("a") as fh:
        fh.write(f"{dt.datetime.now():%Y-%m-%d %H:%M:%S} {msg}\n")


# ---------------------------------------------------------------- when it may run
def near_a_shift(now: dt.datetime | None = None) -> str | None:
    """The start time of a saved work shift that is too close, else None."""
    now = now or dt.datetime.now()
    try:
        sched = json.loads(INTOUCH_SCHEDULE.read_text())
    except (OSError, ValueError):
        return None
    for s in sched if isinstance(sched, list) else []:
        try:
            start = dt.datetime.fromisoformat(s["start"])
        except (KeyError, ValueError, TypeError):
            continue
        if abs((start - now).total_seconds()) <= SHIFT_GUARD_MIN * 60:
            return f"{start:%H:%M}"
    return None


def _is_home(front: str) -> bool:
    return bool(re.search(HOME_FOCUS, front))


def blocker(allowed_pkg: str | None = None) -> str | None:
    """Why the ghost must not act right now (None = it may). Checked before every effect and
    between the steps inside one."""
    if STOP_FILE.exists():
        return "stopped by you"
    if phone.in_call():
        return "a phone call"
    st = phone.screen_state()
    if st["locked"] or not st["awake"]:
        return "the phone is locked or its screen is off (the ghost never unlocks it)"
    shift = near_a_shift()
    if shift:
        return f"too close to your {shift} shift"
    front = phone.foreground()
    pkg = front.split("/")[0]
    if _is_home(front) or (allowed_pkg and pkg == allowed_pkg):
        return None
    return f"another app is in front ({pkg[:40]}): someone took the phone back"


def _check(allowed_pkg: str | None = None) -> None:
    why = blocker(allowed_pkg)
    if why:
        raise Stopped(why)


def _nap(seconds: float) -> None:
    """Sleep, but notice `stop` within a fraction of a second."""
    end = time.time() + seconds
    while True:
        if STOP_FILE.exists():
            raise Stopped("stopped by you")
        left = end - time.time()
        if left <= 0:
            return
        time.sleep(min(0.2, left))


# ---------------------------------------------------------------- touching the phone
def touch(command: str, focus: str = HOME_FOCUS) -> None:
    """Send one touch command -- but only if, at that instant ON THE PHONE, the focused window still
    matches ``focus``. The check and the touch are one shell command, so there is no gap in which
    a person's freshly opened app could receive it."""
    if not re.fullmatch(r"input (swipe \d+ \d+ \d+ \d+ \d+|tap \d+ \d+|keyevent 3)", command):
        raise PhoneError(f"ghost: refused command {command!r}")
    out = phone.shell("dumpsys window | grep -m 1 mCurrentFocus | grep -q -E " + shlex.quote(focus)
                      + " && " + command + " || echo GHOST_BLOCKED")
    if "GHOST_BLOCKED" in out:
        raise Stopped("another app came to the front: someone took the phone back")


def _size() -> tuple[int, int]:
    m = re.search(r"(\d+)x(\d+)", phone.shell("wm size") or "")
    return (int(m.group(1)), int(m.group(2))) if m else (1080, 2400)


def _api(*cmd: str, timeout: float = 15) -> None:
    """A Termux:API command (torch, vibrate, toast, speech). Missing or failing: just skip it."""
    if not shutil.which(cmd[0]):
        return
    try:
        subprocess.run(list(cmd), capture_output=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        pass


# ---------------------------------------------------------------- the effects
def fx_flick_pages(rng: random.Random) -> None:
    """Home-screen pages slide left and right. Quick sideways flings in the middle of the screen
    only: a slow press could move an icon, and the edges are the system's back/app-switch gestures."""
    w, h = _size()
    y = int(h * rng.uniform(0.35, 0.6))
    for _ in range(rng.randint(2, 4)):
        _check()
        a, b = (0.80, 0.20) if rng.random() < 0.5 else (0.20, 0.80)
        touch(f"input swipe {int(w * a)} {y} {int(w * b)} {y} {rng.randint(120, 220)}")
        _nap(rng.uniform(0.5, 1.2))


def fx_panel(rng: random.Random) -> None:
    """The quick-settings panel drops and goes back up (no touch involved). Quick settings, not
    notifications: message previews are nobody's business."""
    phone.shell("cmd statusbar expand-settings")
    try:
        _nap(rng.uniform(1.2, 2.5))
    finally:
        phone.shell("cmd statusbar collapse")


def fx_torch(rng: random.Random) -> None:
    try:
        for _ in range(rng.randint(3, 6)):
            _api("termux-torch", "on")
            _nap(rng.uniform(0.08, 0.35))
            _api("termux-torch", "off")
            _nap(rng.uniform(0.1, 0.5))
    finally:
        _api("termux-torch", "off")


def fx_buzz(rng: random.Random) -> None:
    for _ in range(rng.randint(2, 4)):
        _api("termux-vibrate", "-f", "-d", str(rng.randint(150, 600)))
        _nap(rng.uniform(0.4, 0.9))


def fx_message(rng: random.Random, lines: list[str]) -> None:
    _api("termux-toast", "-g", "middle", "-b", "black", "-c", "red", "--", rng.choice(lines)[:80])


def fx_whisper(rng: random.Random, lines: list[str]) -> None:
    _api("termux-tts-speak", "-r", "0.6", "-p", "0.4", "--", rng.choice(lines)[:80], timeout=25)


def calculator_package() -> str | None:
    try:
        out = phone.shell("pm list packages calculator")
    except PhoneError:
        return None
    installed = {l.split(":", 1)[1].strip() for l in out.splitlines() if ":" in l}
    return next((p for p in CALCULATORS if p in installed), None)


def fx_calculator(rng: random.Random, pkg: str) -> None:
    """Opens the calculator and types 666. The only taps the ghost ever makes: on the calculator's
    own "6" key, each sent with an on-phone check that the calculator is the window in front."""
    _check()
    phone.open_app(pkg)
    _nap(2.0)
    focus = re.escape(pkg) + "/"
    try:
        for _ in range(3):
            _check(pkg)
            if phone.foreground().split("/")[0] != pkg:
                return
            key = next((e for e in phone.visible_elements(phone.dump_screen())
                        if e["pkg"] == pkg and e["clickable"] and (e["text"] or e["desc"]).strip() == "6"), None)
            if key is None:
                break
            touch(f"input tap {int(key['center'][0])} {int(key['center'][1])}", focus)
            _nap(rng.uniform(0.5, 1.1))
        _nap(rng.uniform(1.5, 3.0))
    finally:
        # Back to the home screen -- unless something (a call, a person, `stop`) ended the prank: then
        # the calculator is simply left open and nothing more is sent.
        if blocker(pkg) is None:
            touch("input keyevent 3", focus)  # HOME, and only if the calculator is still in front


def make_plan(minutes: float, seed: int | None = None, voice: bool = False, calculator: bool = True) -> list[tuple[float, str]]:
    """(seconds to wait, effect name) pairs filling ``minutes`` -- decided up front, so it can be
    shown and tested. No effect twice in a row."""
    rng = random.Random(seed)
    names = ["flick", "panel", "torch", "buzz", "message", "flick"]
    if voice:
        names.append("whisper")
    if calculator:
        names.append("calculator")
    plan: list[tuple[float, str]] = []
    total, last = 0.0, ""
    limit = _clamp(minutes, 0.2, MAX_MINUTES) * 60
    while total < limit:
        wait = rng.uniform(2.5, 7.5)
        name = rng.choice([n for n in names if n != last])
        plan.append((round(wait, 1), name))
        total += wait + 4
        last = name
    return plan


def _clamp(value: float, low: float, high: float) -> float:
    try:
        value = float(value)
    except (TypeError, ValueError):
        return low
    if not math.isfinite(value):
        return low
    return max(low, min(high, value))


def haunt(minutes: float, voice: bool, lines: list[str], seed: int | None = None) -> str:
    """Run the plan. Returns why it ended."""
    rng = random.Random(seed)
    calc = calculator_package()
    plan = make_plan(minutes, seed, voice, calculator=bool(calc))
    end = time.time() + _clamp(minutes, 0.2, MAX_MINUTES) * 60
    reason = "finished"
    try:
        for wait, name in plan:
            _nap(wait)
            if time.time() > end:
                break
            _check()
            log(f"effect: {name}")
            if name == "flick":
                fx_flick_pages(rng)
            elif name == "panel":
                fx_panel(rng)
            elif name == "torch":
                fx_torch(rng)
            elif name == "buzz":
                fx_buzz(rng)
            elif name == "message":
                fx_message(rng, lines)
            elif name == "whisper":
                fx_whisper(rng, lines)
            elif name == "calculator" and calc:
                fx_calculator(rng, calc)
    except Stopped as why:
        reason = str(why)
    except PhoneError as exc:
        reason = "lost control of the phone: " + (str(exc).splitlines() or [""])[0][:80]
        try:  # the panel may be hanging open: closing it touches nothing
            phone.connect()
            phone.shell("cmd statusbar collapse")
        except PhoneError:
            pass
    finally:
        _api("termux-torch", "off")
    return reason


# ---------------------------------------------------------------- a phone left lying locked
def key_if_locked(code: int) -> None:
    """Wake (224) or darken (223) the screen -- only while the phone is still locked, checked on
    the phone in the same command. Once someone has unlocked it, their screen is never touched."""
    if code not in (223, 224):
        raise PhoneError(f"ghost: refused key {code}")
    out = phone.shell(f"dumpsys window | grep -q {KEYGUARD} && input keyevent {code} || echo GHOST_BLOCKED")
    if "GHOST_BLOCKED" in out:
        raise Stopped("the phone was unlocked: someone took it back")


def _check_locked() -> None:
    if STOP_FILE.exists():
        raise Stopped("stopped by you")
    if phone.in_call():
        raise Stopped("a phone call")
    shift = near_a_shift()
    if shift:
        raise Stopped(f"too close to your {shift} shift")
    if not phone.screen_state()["locked"]:
        raise Stopped("the phone was unlocked: someone took it back")


def make_locked_plan(minutes: float, seed: int | None = None, voice: bool = False) -> list[tuple[float, str]]:
    rng = random.Random(seed)
    names = ["wake", "torch", "buzz", "blink", "wake"] + (["whisper"] if voice else [])
    plan: list[tuple[float, str]] = []
    total, last = 0.0, ""
    limit = _clamp(minutes, 0.2, MAX_MINUTES) * 60
    while total < limit:
        wait = rng.uniform(2.5, 7.5)
        name = rng.choice([n for n in names if n != last])
        plan.append((round(wait, 1), name))
        total += wait + 3
        last = name
    return plan


def haunt_locked(minutes: float, voice: bool, lines: list[str], seed: int | None = None) -> str:
    """The show on a phone that stays locked: its screen lights up and blinks by itself, the torch
    flickers, it buzzes and (with --voice) whispers. Nothing is unlocked, nothing is touched."""
    rng = random.Random(seed)
    end = time.time() + _clamp(minutes, 0.2, MAX_MINUTES) * 60
    reason = "finished"
    try:
        for wait, name in make_locked_plan(minutes, seed, voice):
            _nap(wait)
            if time.time() > end:
                break
            _check_locked()
            log(f"effect (locked): {name}")
            if name == "wake":
                key_if_locked(224)
            elif name == "blink":
                for _ in range(rng.randint(2, 3)):
                    key_if_locked(223)
                    _nap(rng.uniform(0.5, 1.0))
                    key_if_locked(224)
                    _nap(rng.uniform(0.5, 1.2))
            elif name == "torch":
                fx_torch(rng)
            elif name == "buzz":
                fx_buzz(rng)
            elif name == "whisper":
                fx_whisper(rng, lines)
    except Stopped as why:
        reason = str(why)
    except PhoneError as exc:
        reason = "lost control of the phone: " + (str(exc).splitlines() or [""])[0][:80]
    finally:
        _api("termux-torch", "off")
    return reason


OPENED_BY_GHOST = False  # True from the moment the ghost typed the PIN (the phone may be open)


def unlock_switch_on() -> bool:
    """The owner's `allow-unlock on`, which lasts ALLOW_UNLOCK_HOURS and then lapses by itself."""
    try:
        return time.time() - ALLOW_UNLOCK_FILE.stat().st_mtime < ALLOW_UNLOCK_HOURS * 3600
    except OSError:
        return False


def unlock_allowed() -> bool:
    return unlock_switch_on() and phone.pin_saved() and not phone.unlock_paused()


def _mark_opened() -> None:
    """Remember -- on disk, so it survives this process being killed -- that the ghost opened the
    phone. The intouch service locks it if the mark is ever left behind."""
    global OPENED_BY_GHOST
    OPENED_BY_GHOST = True
    try:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        OPENED_FILE.write_text(dt.datetime.now().isoformat(timespec="seconds"))
    except OSError:
        pass


def arrive(may_unlock: bool = False) -> str:
    """The delay is over. Decide what kind of show this is: 'full' | 'locked' | 'stop: <why>'.

    A phone lying locked is woken. It is unlocked ONLY if all of this holds: the owner switched
    unlocking on (`allow-unlock on`, which lapses after 12 hours), the prank was armed while the
    phone was unlocked (``may_unlock`` -- a press on the lock screen by someone else never opens
    it), a PIN is saved and automatic unlock is not paused. The unlock itself is phone-control's:
    one PIN entry with all its checks. Whatever the ghost unlocked, it locks again at the end."""
    if STOP_FILE.exists():
        return "stop: stopped by you"
    if phone.in_call():
        return "stop: a phone call"
    shift = near_a_shift()
    if shift:
        return f"stop: too close to your {shift} shift"
    st = phone.screen_state()
    if not st["locked"]:
        if not st["awake"]:
            phone.shell("input keyevent 224")
            _nap(1.0)
        why = blocker()
        return f"stop: {why}" if why else "full"
    key_if_locked(224)  # the screen lights up by itself
    _nap(1.5)
    if may_unlock and unlock_allowed():
        result = None
        try:
            result = phone.unlock()
        except PhoneError as exc:
            log("could not unlock for the show: " + (str(exc).splitlines() or [""])[0][:100])
            if getattr(phone, "SECRET_ENTERED", False):
                _mark_opened()  # the PIN went in: the phone may be open, so it is locked at the end
            if phone.unlock_paused():
                _api("termux-notification", "--id", "ghost-pin", "--title", "Saved PIN did not unlock the phone",
                     "--content", "Automatic unlock is paused (also for auto book-on) until you unlock by hand. "
                     "If you changed your PIN: phone.py set-unlock-pin", "--priority", "high")
        if result == "unlocked":
            _mark_opened()
            phone.shell("input keyevent 3")  # at once: whatever was open before the lock is not for show
            _nap(1.5)
            why = blocker()
            if why:
                return f"stop: {why}"
            log("the ghost unlocked the phone (allowed by you); it will lock it again at the end")
            return "full"
        if result == "already":  # someone unlocked it in the meantime: it is theirs, hands off
            return "stop: the phone was unlocked: someone took it back"
        if STOP_FILE.exists() or phone.in_call() or not phone.screen_state()["locked"]:
            return "stop: the phone is no longer just lying there"
    return "locked"


def lock_again() -> None:
    """The ghost opened the phone, so it closes it -- also when someone grabbed it mid-show, so an
    unlocked phone is never left in other hands. During a call it waits for the call to end (the
    power key can end a call). If it cannot confirm the lock, the owner is told."""
    locked = False
    try:
        for _ in range(300):  # up to 10 minutes of call
            if not phone.in_call():
                break
            time.sleep(2)
        if phone.screen_state()["locked"]:
            locked = True
        elif not phone.in_call():
            locked = bool(phone.lock()) or bool(phone.lock())
    except PhoneError as exc:
        log("could not lock the phone again: " + (str(exc).splitlines() or [""])[0][:100])
    if locked:
        log("locked the phone again")
        try:
            OPENED_FILE.unlink(missing_ok=True)
        except OSError:
            pass
    else:
        log("the phone could NOT be confirmed locked")
        _api("termux-notification", "--id", "ghost-lock", "--title", "Check your phone is locked",
             "--content", "The ghost prank unlocked it and could not lock it again.", "--priority", "high")


# ---------------------------------------------------------------- the trigger button
def post_button(title: str = "Timer", voice: bool = False, quiet: bool = False) -> bool:
    """A permanent notification with three buttons -- the discreet way to start the prank: tap
    "5 min", put the phone down, walk away. One short buzz confirms it is armed.

    It is posted at priority "high" on purpose: Termux:API has ONE notification channel for
    everything it shows, Android lets an app lower a channel's importance but never raise it
    again, and the intouch service's alerts ("NOT booked on") live on that channel."""
    if not shutil.which("termux-notification"):
        if not quiet:
            print("termux-notification is missing: pkg install termux-api (and the Termux:API app)")
        return False
    me = f"{shlex.quote(sys.executable)} {shlex.quote(str(Path(__file__).resolve()))}"
    extra = " --voice" if voice else ""
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    BUTTON_FILE.write_text(json.dumps({"title": title, "voice": voice}))
    _api("termux-notification", "--id", "ghost-trigger", "--title", title[:40], "--content", "5 min  ·  1 min  ·  stop",
         "--ongoing", "--alert-once", "--priority", "high",
         "--button1", "5 min", "--button1-action", f"{me} start --delay 300 --minutes 3 --buzz{extra}",
         "--button2", "1 min", "--button2-action", f"{me} start --delay 60 --minutes 3 --buzz{extra}",
         "--button3", "Stop", "--button3-action", f"{me} stop --buzz")
    if not quiet:
        print(f"The trigger is in your notifications, titled \"{title}\". Tap \"5 min\" or \"1 min\": one short "
              "buzz means it is armed, three quick buzzes mean it refused (call, shift, already running).")
    return True


def remove_button() -> None:
    BUTTON_FILE.unlink(missing_ok=True)
    _api("termux-notification-remove", "ghost-trigger")


# ---------------------------------------------------------------- the secret gesture
GESTURE_PRESSES = 4                            # four presses, a different volume button each time
GESTURE_GAP_S = 2.0                            # at most this long between two presses
BUZZ_MS = 200                                  # long enough to feel through a pocket
_VOLUME_KEY_RE = re.compile(r"KEY_VOLUME(UP|DOWN)\s+DOWN")


class Gesture:
    """Recognises the two volume buttons pressed in turn, four presses (down-up-down-up, or
    up-down-up-down: the first try by the owner showed that insisting on one order is too easy to
    get wrong). Nets to no volume change, is not something a hand does by accident -- turning the
    volume up or down presses the SAME button repeatedly, which starts the count again -- and works
    with the screen off or the phone in a pocket."""

    def __init__(self) -> None:
        self.seq: list[tuple[str, float]] = []

    def feed(self, key: str, when: float) -> bool:
        if self.seq and (when - self.seq[-1][1] > GESTURE_GAP_S or self.seq[-1][0] == key):
            self.seq = []          # a pause, or the same button twice: count again from this press
        self.seq.append((key, when))
        if len(self.seq) >= GESTURE_PRESSES:
            self.seq = []
            return True
        return False


def listener_pid() -> int | None:
    try:
        pid = int(LISTEN_PID.read_text())
        os.kill(pid, 0)
    except PermissionError:
        pass  # alive, but in another security context (started by the app, asked from an adb shell)
    except (OSError, ValueError):
        return None
    try:
        if b"ghost.py" not in Path(f"/proc/{pid}/cmdline").read_bytes():
            return None
    except OSError:
        pass
    return pid


def gesture_settings() -> dict | None:
    try:
        cfg = json.loads(GESTURE_FILE.read_text())
        return cfg if isinstance(cfg, dict) else None
    except (OSError, ValueError):
        return None


def arm_from_gesture(cfg: dict) -> None:
    cmd = [sys.executable, str(Path(__file__).resolve()), "start", f"--delay={_clamp(cfg.get('delay', 300), 0, MAX_DELAY_S)}",
           f"--minutes={_clamp(cfg.get('minutes', 3), 0.2, MAX_MINUTES)}", "--buzz"] + (["--voice"] if cfg.get("voice") else [])
    try:
        subprocess.run(cmd, capture_output=True, timeout=90)
    except (OSError, subprocess.SubprocessError) as exc:
        log(f"gesture: could not arm: {exc!r}"[:150])


def listen() -> int:
    """Wait for the gesture, for as long as it is switched on. Reads the phone's key events (only
    the volume keys are looked at; nothing is recorded) through the phone-control link, and
    reconnects by itself when that link drops."""
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    if listener_pid() not in (None, os.getpid()):
        return 0
    LISTEN_PID.write_text(str(os.getpid()))
    time.sleep(0.4)
    if listener_pid() != os.getpid():
        return 0  # another listener started in the same instant and holds the file: one is enough
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))  # so the event reader below is closed, not orphaned
    gesture = Gesture()
    log("gesture listener started")
    while gesture_settings() is not None:
        proc = None
        try:
            phone.ensure_connected()
            proc = subprocess.Popen([phone._adb_bin(), "-s", phone.SERIAL, "shell", "getevent", "-lq"],
                                    stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL, text=True)
            for line in proc.stdout:
                m = _VOLUME_KEY_RE.search(line)
                if not m:
                    continue
                cfg = gesture_settings()
                if cfg is None:
                    break
                if gesture.feed("plus" if m.group(1) == "UP" else "minus", time.time()):
                    log("gesture seen")
                    arm_from_gesture(cfg)
        except (PhoneError, OSError):
            pass
        finally:
            if proc is not None:
                try:
                    proc.kill()
                except OSError:
                    pass
        if gesture_settings() is not None:
            time.sleep(20)  # the link dropped: try again shortly
    try:
        if LISTEN_PID.read_text().strip() == str(os.getpid()):
            LISTEN_PID.unlink()
    except OSError:
        pass
    log("gesture listener stopped")
    return 0


def _buzz(times: int) -> None:
    for _ in range(times):
        _api("termux-vibrate", "-f", "-d", str(BUZZ_MS))
        time.sleep(BUZZ_MS / 1000 + 0.2)


# ---------------------------------------------------------------- start / stop
def running_pid() -> int | None:
    try:
        pid = int(PID_FILE.read_text())
        os.kill(pid, 0)
    except PermissionError:
        pass  # alive, but in another security context (started by the app, asked from an adb shell)
    except (OSError, ValueError):
        return None
    try:  # guard against a recycled pid
        if b"ghost.py" not in Path(f"/proc/{pid}/cmdline").read_bytes():
            return None
    except OSError:
        pass
    return pid


def run(args: argparse.Namespace) -> int:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    if running_pid() not in (None, os.getpid()):
        return 1  # one ghost at a time
    PID_FILE.write_text(str(os.getpid()))
    signal.signal(signal.SIGTERM, lambda *_: STOP_FILE.touch())
    lines = [args.say] if args.say else LINES
    delay = _clamp(args.delay, 0, MAX_DELAY_S)
    log(f"ghost armed: starts in {delay:.0f} s for {_clamp(args.minutes, 0.2, MAX_MINUTES):g} min")
    global OPENED_BY_GHOST
    OPENED_BY_GHOST = False
    try:
        _nap(delay)
        phone.ensure_connected()
        mode = arrive(bool(getattr(args, "may_unlock", False)))
        if mode == "full":
            reason = haunt(args.minutes, args.voice, lines, args.seed)
        elif mode == "locked":
            reason = haunt_locked(args.minutes, args.voice, lines, args.seed)
        else:
            reason = mode[6:]
    except Stopped as why:
        reason = str(why)
    except PhoneError as exc:
        reason = "cannot control the phone: " + (str(exc).splitlines() or [""])[0][:80]
    except Exception as exc:  # never die silently
        reason = f"error: {exc!r}"[:120]
    if OPENED_BY_GHOST:
        lock_again()
    log(f"ghost gone: {reason}")
    try:
        if PID_FILE.read_text().strip() == str(os.getpid()):
            PID_FILE.unlink()
    except OSError:
        pass
    return 0


def _spawn(cmd: list[str], alive=None, name: str = "launch") -> bool:
    """Start a ghost process in the background. Preferably inside the Termux app itself (its own
    service runs it), so that it survives whatever started it -- a notification button, an adb
    shell, a Hermes tool call. Falls back to a plain background process."""
    running_pid = alive or globals()["running_pid"]
    line = " ".join(shlex.quote(c) for c in cmd)
    launcher = STATE_DIR / f"{name}.sh"
    try:
        env = "".join(f"export {k}={shlex.quote(os.environ[k])}\n" for k in
                      ("XDG_STATE_HOME", "XDG_CACHE_HOME", "XDG_CONFIG_HOME", "PHONE_ADB_SERIAL") if os.environ.get(k))
        launcher.write_text("#!/data/data/com.termux/files/usr/bin/sh\n" + env
                            + f"exec {line} >> {shlex.quote(str(STATE_DIR / 'ghost.out'))} 2>&1\n")
        launcher.chmod(0o700)
        if shutil.which("am"):
            out = subprocess.run(["am", "startservice", "--user", "0", "-n", "com.termux/.app.TermuxService",
                                  "-a", "com.termux.service_execute", "-d", f"file://{launcher}",
                                  "--ez", "com.termux.execute.background", "true"],
                                 capture_output=True, text=True, timeout=30)
            if out.returncode == 0 and "Error" not in out.stdout + out.stderr:
                for _ in range(20):
                    time.sleep(0.25)
                    if running_pid():
                        return True
    except (OSError, subprocess.SubprocessError):
        pass
    if running_pid():
        return True
    with open(STATE_DIR / "ghost.out", "a") as out_file:
        child = subprocess.Popen(cmd, stdout=out_file, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                                 start_new_session=True)
    time.sleep(1.5)
    return child.poll() is None or bool(running_pid())


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="ghost.py", description=__doc__.split("\n")[0])
    sub = p.add_subparsers(dest="cmd", required=True)
    for name in ("start", "run", "plan"):
        a = sub.add_parser(name)
        a.add_argument("--minutes", type=float, default=2.0, help=f"how long (max {MAX_MINUTES})")
        a.add_argument("--delay", type=float, default=20.0, help=f"seconds before it begins (max {MAX_DELAY_S})")
        a.add_argument("--voice", action="store_true", help="also whisper out loud")
        a.add_argument("--say", help="your own message instead of the built-in ones")
        a.add_argument("--seed", type=int)
        a.add_argument("--buzz", action="store_true", help="confirm by vibration instead of text (for the button)")
        a.add_argument("--may-unlock", action="store_true", help=argparse.SUPPRESS)  # set by `start` only
    st = sub.add_parser("stop")
    st.add_argument("--buzz", action="store_true")
    sub.add_parser("status")
    b = sub.add_parser("button", help="put the discreet trigger (5 min / 1 min / Stop) in the notifications")
    b.add_argument("--off", action="store_true", help="remove it")
    b.add_argument("--title", default=None, help="what the notification is called (default: Timer)")
    b.add_argument("--voice", action="store_true", help="buttons start the prank with whispering")
    b.add_argument("--quiet", action="store_true")
    b.add_argument("--if-wanted", action="store_true", help="only re-post it if it was switched on before")
    g = sub.add_parser("gesture", help="secret trigger: the two volume buttons in turn, four presses. on | off")
    g.add_argument("state", nargs="?", choices=["on", "off"])
    g.add_argument("--delay", type=float, default=None, help="seconds from the gesture to the show (default 300)")
    g.add_argument("--minutes", type=float, default=None, help="how long the show lasts (default 3)")
    g.add_argument("--voice", action="store_true")
    g.add_argument("--if-wanted", action="store_true", help="only make sure the listener runs if it is switched on")
    sub.add_parser("listen")
    u = sub.add_parser("allow-unlock", help="may the ghost unlock a locked phone with your saved PIN? on | off")
    u.add_argument("state", choices=["on", "off"])
    args = p.parse_args(argv)
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    if args.cmd == "plan":
        for wait, name in make_plan(args.minutes, args.seed, args.voice):
            print(f"wait {wait:>4} s, then: {name}")
        return 0
    if args.cmd == "allow-unlock":
        if args.state == "on":
            ALLOW_UNLOCK_FILE.write_text(dt.datetime.now().isoformat(timespec="seconds"))
            print(f"On for the next {ALLOW_UNLOCK_HOURS} hours: if you arm the prank while the phone is unlocked "
                  "and it has locked by the time the delay ends, the ghost unlocks it with your saved PIN, does "
                  "the full show, and locks it again afterwards (also if someone grabs it)."
                  + ("" if phone.pin_saved() else " No PIN is saved yet: phone.py set-unlock-pin"))
        else:
            ALLOW_UNLOCK_FILE.unlink(missing_ok=True)
            print("Off: a locked phone stays locked; its screen only lights up, blinks, buzzes and flickers.")
        return 0
    if args.cmd == "listen":
        return listen()
    if args.cmd == "gesture":
        if args.state == "off":
            GESTURE_FILE.unlink(missing_ok=True)
            pid = listener_pid()
            if pid:
                try:
                    os.kill(pid, signal.SIGTERM)
                except OSError:
                    pass
            LISTEN_PID.unlink(missing_ok=True)
            print("gesture off")
            return 0
        if args.state == "on":
            old = gesture_settings() or {}
            GESTURE_FILE.write_text(json.dumps({
                "delay": _clamp(args.delay if args.delay is not None else old.get("delay", 300), 0, MAX_DELAY_S),
                "minutes": _clamp(args.minutes if args.minutes is not None else old.get("minutes", 3), 0.2, MAX_MINUTES),
                "voice": bool(args.voice or old.get("voice"))}))
        cfg = gesture_settings()
        if cfg is None:
            if not args.if_wanted:
                print("gesture is off  (ghost.py gesture on)")
            return 0
        me = [sys.executable, str(Path(__file__).resolve()), "listen"]
        if not listener_pid() and not _spawn(me, alive=listener_pid, name="listen"):
            print("could not start the gesture listener")
            return 1
        if not args.if_wanted:
            print(f"Gesture on: press the two volume buttons in turn, four presses -- DOWN, UP, DOWN, UP "
                  f"(or UP, DOWN, UP, DOWN), under two seconds apart. One buzz = armed; the show starts "
                  f"{cfg['delay']:g} s later and lasts {cfg['minutes']:g} min. It works with the screen off.")
        return 0
    if args.cmd == "button":
        if args.off:
            remove_button()
            print("trigger removed")
            return 0
        saved = {}
        try:
            saved = json.loads(BUTTON_FILE.read_text())
        except (OSError, ValueError):
            if args.if_wanted:
                return 0
        ok = post_button(args.title or saved.get("title") or "Timer", args.voice or bool(saved.get("voice")),
                         args.quiet)
        return 0 if ok else 1
    if args.cmd == "stop":
        STOP_FILE.touch()  # (left in place: a ghost that is still starting up sees it too)
        was = running_pid()
        if args.buzz:
            _buzz(2)
        print("stopping the ghost" if was else "no ghost is running (any that is starting will not begin)")
        return 0
    if args.cmd == "status":
        pid = running_pid()
        last = LOG_FILE.read_text().splitlines()[-3:] if LOG_FILE.exists() else []
        print(("ghost is running (pid %d)" % pid) if pid else "no ghost is running")
        print("gesture: " + ("on, listening" if listener_pid() else "on, listener NOT running" if gesture_settings()
                             else "off") + " | button: " + ("on" if BUTTON_FILE.exists() else "off"))
        print("locked phone: " + ("the ghost may unlock it (allow-unlock on)" if unlock_switch_on()
                                  else "stays locked (allow-unlock off)"))
        print("\n".join(last))
        return 0
    if args.cmd == "run":
        return run(args)
    # start
    refusal, unlocked_now = None, False
    if running_pid():
        refusal = "a ghost is already running; `ghost.py stop` first"
    else:
        shift = near_a_shift()
        if shift:
            refusal = f"Not now: too close to your {shift} shift (auto book-on needs the phone)."
    if not refusal:
        # Arming is something the owner does with the phone open in their hand. A press on the
        # lock screen (the button shows there too) arms nothing.
        try:
            phone.ensure_connected()
            st = phone.screen_state()
            unlocked_now = st["awake"] and not st["locked"]
            if phone.in_call():
                refusal = "Not during a phone call."
            # Armed on a locked phone (the pocket gesture, or anyone pressing the button on the
            # lock screen): allowed, but that run can never unlock anything -- see --may-unlock.
        except PhoneError as exc:
            refusal = "I can't control the phone right now: " + (str(exc).splitlines() or [""])[0][:80]
    if refusal:
        if args.buzz:
            _buzz(3)
        print(refusal)
        return 1
    delay, minutes = _clamp(args.delay, 0, MAX_DELAY_S), _clamp(args.minutes, 0.2, MAX_MINUTES)
    STOP_FILE.unlink(missing_ok=True)
    cmd = [sys.executable, str(Path(__file__).resolve()), "run", f"--minutes={minutes}", f"--delay={delay}"]
    cmd += (["--voice"] if args.voice else []) + ([f"--say={args.say}"] if args.say else [])
    cmd += [f"--seed={args.seed}"] if args.seed is not None else []
    cmd += ["--may-unlock"] if unlocked_now and unlock_switch_on() else []
    if unlocked_now:
        try:  # close the notification shade and go to the home screen, so that is what the phone locks on
            phone.shell("cmd statusbar collapse")
            phone.shell("input keyevent 3")
        except PhoneError:
            pass
    if not _spawn(cmd):
        if args.buzz:
            _buzz(3)
        print("The ghost could not start (see `ghost.py status`).")
        return 1
    if args.buzz:
        _buzz(1)
    begins = dt.datetime.now() + dt.timedelta(seconds=delay)
    locked = ("it will unlock the phone itself if it is locked" if unlock_switch_on()
              else "if the phone is locked by then it stays locked and only lights up, blinks and buzzes")
    print(f"The ghost wakes at {begins:%H:%M:%S} and stays {minutes:g} min; {locked}. "
          "To stop it: open any app, or run `ghost.py stop`.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
