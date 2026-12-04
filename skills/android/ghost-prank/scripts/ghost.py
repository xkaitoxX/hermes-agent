#!/usr/bin/env python3
"""Ghost mode: a harmless prank -- the phone "moves by itself" for a couple of minutes.

    ghost.py start [--minutes 2] [--delay 20] [--voice] [--say "text"]   start (after a delay)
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
  * unlock the phone, run during a call, or run near a work shift's book-on time;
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


# ---------------------------------------------------------------- start / stop
def running_pid() -> int | None:
    try:
        pid = int(PID_FILE.read_text())
        os.kill(pid, 0)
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
    try:
        _nap(delay)
        phone.ensure_connected()
        why = blocker()
        reason = why if why else haunt(args.minutes, args.voice, lines, args.seed)
    except Stopped as why:
        reason = str(why)
    except PhoneError as exc:
        reason = "cannot control the phone: " + (str(exc).splitlines() or [""])[0][:80]
    except Exception as exc:  # never die silently
        reason = f"error: {exc!r}"[:120]
    log(f"ghost gone: {reason}")
    try:
        if PID_FILE.read_text().strip() == str(os.getpid()):
            PID_FILE.unlink()
    except OSError:
        pass
    return 0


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
    sub.add_parser("stop")
    sub.add_parser("status")
    args = p.parse_args(argv)
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    if args.cmd == "plan":
        for wait, name in make_plan(args.minutes, args.seed, args.voice):
            print(f"wait {wait:>4} s, then: {name}")
        return 0
    if args.cmd == "stop":
        STOP_FILE.touch()  # (left in place: a ghost that is still starting up sees it too)
        print("stopping the ghost" if running_pid() else "no ghost is running (any that is starting will not begin)")
        return 0
    if args.cmd == "status":
        pid = running_pid()
        last = LOG_FILE.read_text().splitlines()[-3:] if LOG_FILE.exists() else []
        print(("ghost is running (pid %d)" % pid) if pid else "no ghost is running")
        print("\n".join(last))
        return 0
    if args.cmd == "run":
        return run(args)
    # start
    if running_pid():
        print("a ghost is already running; `ghost.py stop` first")
        return 1
    shift = near_a_shift()
    if shift:
        print(f"Not now: too close to your {shift} shift (auto book-on needs the phone).")
        return 1
    delay, minutes = _clamp(args.delay, 0, MAX_DELAY_S), _clamp(args.minutes, 0.2, MAX_MINUTES)
    STOP_FILE.unlink(missing_ok=True)
    cmd = [sys.executable, str(Path(__file__).resolve()), "run", f"--minutes={minutes}", f"--delay={delay}"]
    cmd += (["--voice"] if args.voice else []) + ([f"--say={args.say}"] if args.say else [])
    cmd += [f"--seed={args.seed}"] if args.seed is not None else []
    with open(STATE_DIR / "ghost.out", "a") as out:
        child = subprocess.Popen(cmd, stdout=out, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                                 start_new_session=True)
    time.sleep(1.5)
    if child.poll() is not None:
        print("The ghost could not start (see `ghost.py status`).")
        return 1
    begins = dt.datetime.now() + dt.timedelta(seconds=delay)
    print(f"The ghost wakes at {begins:%H:%M:%S} and stays {minutes:g} min. Leave the phone unlocked on its "
          "home screen. To stop it: open any app, or run `ghost.py stop`.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
