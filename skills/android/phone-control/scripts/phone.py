#!/usr/bin/env python3
"""phone.py -- let an agent see and operate this Android phone through adb (stdlib only).

Runs inside Termux on the phone itself. adb talks to the phone's own adb daemon over
localhost (``adb tcpip 5555`` once per boot, then ``adb connect 127.0.0.1:5555``), so no
PC is needed once that is set up. See SKILL.md.

The screen is read as TEXT (Android's accessibility tree via ``uiautomator dump``), so a
text-only model can drive apps: ``screen`` prints numbered elements, ``tap N`` taps one.

Commands
  status                      adb link, screen on/locked, foreground app
  connect                     (re)connect adb to this phone over localhost
  screen [--all] [--json]     numbered list of on-screen elements (saved for `tap N`)
  tap N | tap --text T | tap --desc T | tap-xy X Y
  type TEXT                   type into the focused field
  key back|home|enter|recents|wake|tab|delete|search
  swipe up|down|left|right
  open PACKAGE                launch an app;  apps [FILTER]  list installed packages
  wait --text T [--timeout S] wait until text appears on screen
  current                     foreground package/activity

Safety: taps on elements whose text matches the block list (logout, delete, uninstall,
factory reset, payment words...) are refused unless --force is given. Edit
~/.config/phone-control/blocklist.txt to change it. Passwords and PINs must never be typed
by an agent: `type` refuses when the focused field is a password field.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
import xml.etree.ElementTree as ET
from pathlib import Path

SERIAL = os.environ.get("PHONE_ADB_SERIAL", "127.0.0.1:5555")
STATE_DIR = Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache")) / "phone-control"
CONFIG_DIR = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "phone-control"
LAST_SCREEN = STATE_DIR / "last_screen.json"
PIN_FILE = CONFIG_DIR / "unlock-pin"              # written only by `set-unlock-pin` (the user types it)
UNLOCK_BLOCK_FILE = STATE_DIR / "unlock_blocked"  # present after a failed unlock: no more tries
DEFAULT_BLOCKLIST = [
    r"\blog ?out\b", r"\bsign ?out\b", r"\bdelete\b", r"\buninstall\b", r"\bfactory reset\b",
    r"\berase\b", r"\bremove account\b", r"\bpay now\b", r"\bbuy\b", r"\bpurchase\b",
    r"\btransfer\b", r"\bsend money\b", r"\bconfirm payment\b",
    # shift apps: booking on must never end a shift or file a request
    r"\brequest holiday\b", r"\bend shift\b", r"\bfinish shift\b", r"\bbook ?off\b", r"\bclock ?out\b",
    r"\bsign ?off\b", r"\bpin ?(out|off)\b", r"\bbook ?out\b", r"\bcheck ?out\b", r"\bcancel shift\b",
    r"\bsos\b", r"\bemergency\b", r"\bcheck call\b", r"^call\b",
]
KEYS = {
    "back": 4, "home": 3, "enter": 66, "recents": 187, "wake": 224, "tab": 61,
    "delete": 67, "search": 84, "menu": 82, "sleep": 223,
}


class PhoneError(RuntimeError):
    pass


# ---------------------------------------------------------------- adb plumbing
def _adb_bin() -> str:
    adb = shutil.which("adb")
    if not adb:
        raise PhoneError("adb not found. In Termux run: pkg install android-tools")
    return adb


def adb(*args: str, timeout: float = 30, check: bool = True, serial: bool = True) -> str:
    cmd = [_adb_bin()] + (["-s", SERIAL] if serial else []) + list(args)
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout,
                              stdin=subprocess.DEVNULL)  # adb shell would otherwise swallow our caller's stdin
    except subprocess.TimeoutExpired as exc:
        raise PhoneError(f"adb timed out: {_shown(args)}") from exc
    if check and proc.returncode != 0:
        msg = proc.stderr.strip()
        if not msg and re.search(r"error|adb:|offline|closed", proc.stdout, re.IGNORECASE):
            msg = proc.stdout.strip()  # (ordinary command output is not an error message)
        if "input text" in " ".join(args) or "motionevent" in " ".join(args):
            msg = ""  # the shell may echo the command line: never pass typed text on
        if "device" in msg and ("not found" in msg or "offline" in msg or "unauthorized" in msg):
            msg += "\nThe adb link to this phone is down. Run: phone.py connect  (see SKILL.md 'Setup')"
        raise PhoneError(msg or f"adb {_shown(args)} failed (exit {proc.returncode})")
    return proc.stdout


def _shown(args: tuple[str, ...]) -> str:
    """The adb arguments for an error message -- without anything that was being typed."""
    joined = " ".join(args)
    if "input text" in joined or "motionevent" in joined:  # a typed secret / a drawn unlock pattern
        return "shell input <hidden>"
    return joined[:200]


# A job that must give way to the owner (a routine schedule read) puts a function here. It is
# called before every command that touches the screen and stops the job by raising. None = off.
INPUT_GUARD = None
_TOUCHES_SCREEN = re.compile(r"\s*(input\s|am start\b|wm dismiss-keyguard)")


def shell(cmd: str, timeout: float = 30) -> str:
    if INPUT_GUARD is not None and _TOUCHES_SCREEN.match(cmd):
        INPUT_GUARD()
    return adb("shell", cmd, timeout=timeout)


def screencap_rgba() -> tuple[int, int, bytes]:
    """The screen as raw RGBA pixels: (width, height, data). For colour cues that are not in the
    accessibility tree (e.g. coloured dots on a calendar)."""
    cmd = [_adb_bin()] + (["-s", SERIAL] if SERIAL else []) + ["exec-out", "screencap"]
    try:
        raw = subprocess.run(cmd, capture_output=True, timeout=40).stdout
    except subprocess.TimeoutExpired as exc:
        raise PhoneError("screencap timed out") from exc
    if len(raw) < 16:
        raise PhoneError("screencap returned nothing")
    w, h = int.from_bytes(raw[0:4], "little"), int.from_bytes(raw[4:8], "little")
    header = len(raw) - w * h * 4
    if header not in (12, 16):
        raise PhoneError(f"unexpected screencap format ({len(raw)} bytes for {w}x{h})")
    return w, h, raw[header:]


def count_colour(img: tuple[int, int, bytes], box: tuple[int, int, int, int], rgb: tuple[int, int, int],
                 tol: int = 22) -> int:
    """Pixels inside ``box`` (x1, y1, x2, y2) within ``tol`` of colour ``rgb``."""
    w, h, data = img
    x1, y1, x2, y2 = max(0, box[0]), max(0, box[1]), min(w, box[2]), min(h, box[3])
    n = 0
    for y in range(y1, y2):
        row = y * w * 4
        for x in range(x1, x2):
            i = row + x * 4
            if abs(data[i] - rgb[0]) <= tol and abs(data[i + 1] - rgb[1]) <= tol and abs(data[i + 2] - rgb[2]) <= tol:
                n += 1
    return n


def connect() -> str:
    out = ""
    for _round in range(2):
        out = adb("connect", SERIAL, serial=False, check=False, timeout=15)
        for _ in range(6):  # "offline" / "authorizing" for a moment after adbd restarts
            devices = adb("devices", serial=False, check=False)
            line = next((l for l in devices.splitlines() if l.startswith(SERIAL)), "")
            if line.endswith("device"):
                return f"connected to {SERIAL}"
            if "unauthorized" in line:
                raise PhoneError("Phone shows 'Allow USB debugging?' -- tap 'Always allow' then 'Allow', and retry.")
            if not line:
                break
            time.sleep(0.5)
        adb("disconnect", SERIAL, serial=False, check=False)  # a stale transport: start over
        time.sleep(0.5)
    raise PhoneError(
        f"Could not connect to {SERIAL} ({out.strip()}).\n"
        "adb over localhost is off (it resets on every reboot). Re-enable it: see SKILL.md 'Setup'."
    )


def ensure_connected() -> None:
    devices = adb("devices", serial=False, check=False)
    line = next((l for l in devices.splitlines() if l.startswith(SERIAL)), "")
    if not line.endswith("device"):
        connect()


# ---------------------------------------------------------------- screen model
def _bounds(raw: str) -> tuple[int, int, int, int]:
    nums = [int(n) for n in re.findall(r"-?\d+", raw or "")]
    return tuple(nums) if len(nums) == 4 else (0, 0, 0, 0)  # type: ignore[return-value]


def dump_screen() -> list[dict]:
    """Return every node of the current UI tree as dicts (index order = document order)."""
    xml = ""
    for _ in range(3):
        xml = adb("exec-out", "uiautomator", "dump", "/dev/tty", timeout=40, check=False)
        start = xml.find("<?xml")
        if start >= 0:
            xml = xml[start:]
            end = xml.rfind("</hierarchy>")
            xml = xml[: end + len("</hierarchy>")] if end >= 0 else xml
            break
        time.sleep(1.0)  # "could not get idle state" while animating -- retry
    else:
        raise PhoneError("Could not read the screen (uiautomator dump failed). Is the screen on and unlocked?")
    root = ET.fromstring(xml)
    nodes = []
    for el in root.iter("node"):
        a = el.attrib
        x1, y1, x2, y2 = _bounds(a.get("bounds", ""))
        nodes.append({
            "text": a.get("text", ""), "desc": a.get("content-desc", ""),
            "id": a.get("resource-id", ""), "cls": a.get("class", "").rsplit(".", 1)[-1],
            "pkg": a.get("package", ""), "clickable": a.get("clickable") == "true",
            "checked": a.get("checked") == "true", "enabled": a.get("enabled") != "false",
            "password": a.get("password") == "true", "focused": a.get("focused") == "true",
            "bounds": [x1, y1, x2, y2], "center": [(x1 + x2) // 2, (y1 + y2) // 2],
        })
    return nodes


def visible_elements(nodes: list[dict], show_all: bool = False) -> list[dict]:
    out = []
    for n in nodes:
        x1, y1, x2, y2 = n["bounds"]
        if x2 <= x1 or y2 <= y1:
            continue
        meaningful = n["text"] or n["desc"] or n["clickable"] or "EditText" in n["cls"]
        if show_all or meaningful:
            out.append(n)
    for i, n in enumerate(out):
        n["i"] = i
    return out


def mask_login_inputs(elems: list[dict]) -> list[dict]:
    """On a screen that looks like a login (a password box, or the word "password" anywhere), hide
    what the input boxes hold: some apps (InTouch) expose a typed password as plain text."""
    words = " ".join((e["text"] + " " + e["desc"] + " " + e["id"]) for e in elems).lower()
    if not (any(e["password"] for e in elems) or "password" in words or "passcode" in words):
        return elems
    out = []
    for e in elems:
        if ("EditText" in e["cls"] or e["password"]) and e["text"]:
            e = {**e, "text": f"<{len(e['text'])} characters hidden: login screen>"}
        out.append(e)
    return out


def describe(n: dict) -> str:
    label = n["text"] or n["desc"] or (n["id"].split("/")[-1] if n["id"] else "")
    label = re.sub(r"\s+", " ", label).strip()
    if len(label) > 160:
        label = label[:157] + "..."
    flags = []
    if n["clickable"]:
        flags.append("tap")
    if "EditText" in n["cls"]:
        flags.append("input")
    if n["password"]:
        flags.append("PASSWORD")
    if n["checked"]:
        flags.append("checked")
    if not n["enabled"]:
        flags.append("disabled")
    if n["focused"]:
        flags.append("focused")
    return f"[{n['i']}] {n['cls']} \"{label}\" {'(' + ', '.join(flags) + ')' if flags else ''} @{n['center'][0]},{n['center'][1]}"


def save_screen(elems: list[dict]) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    LAST_SCREEN.write_text(json.dumps({"t": time.time(), "elements": elems}))


def load_screen() -> list[dict]:
    try:
        data = json.loads(LAST_SCREEN.read_text())
    except (OSError, ValueError) as exc:
        raise PhoneError("No saved screen -- run `phone.py screen` first.") from exc
    if time.time() - data.get("t", 0) > 600:
        raise PhoneError("Saved screen is older than 10 minutes -- run `phone.py screen` again.")
    return data["elements"]


def blocklist() -> list[str]:
    path = CONFIG_DIR / "blocklist.txt"
    try:
        return [l.strip() for l in path.read_text().splitlines() if l.strip() and not l.startswith("#")]
    except OSError:
        return DEFAULT_BLOCKLIST


def check_allowed(label: str, force: bool) -> None:
    if force:
        return
    for pattern in blocklist():
        if re.search(pattern, label, re.IGNORECASE):
            raise PhoneError(f"Refused: '{label}' matches the safety block list ({pattern}). "
                             "Ask the user; only they can approve this (--force).")


def find_by(elems: list[dict], text: str | None, desc: str | None) -> dict:
    needle = (text or desc or "").lower()
    key = "text" if text else "desc"
    exact = [e for e in elems if e[key].strip().lower() == needle]
    partial = [e for e in elems if needle in e[key].lower()]
    hits = exact or partial
    if not hits:
        raise PhoneError(f"No element with {key} matching '{text or desc}' on screen.")
    clickable = [e for e in hits if e["clickable"]]
    return (clickable or hits)[0]


def foreground() -> str:
    out = shell("dumpsys window | grep -E 'mCurrentFocus|mFocusedApp' | head -2")
    m = re.search(r"u0 ([\w.]+)/([\w.$]+)", out)
    return f"{m.group(1)}/{m.group(2)}" if m else out.strip()


def keyboard_shown() -> bool:
    """True while the on-screen keyboard is up (BACK then only hides it)."""
    try:
        return "mInputShown=true" in shell("dumpsys input_method | grep -m 1 mInputShown")
    except PhoneError:
        return False


def screen_state() -> dict:
    power = shell("dumpsys power | grep -E 'mWakefulness=|Display Power' | head -2")
    keyguard = shell("dumpsys window | grep -E 'isKeyguardShowing|mDreamingLockscreen|KeyguardShowing' | head -3")
    return {
        "awake": "Awake" in power or "state=ON" in power,
        "locked": bool(re.search(r"(isKeyguardShowing|KeyguardShowing)\s*=?\s*true", keyguard)),
    }


def rest_state() -> dict:
    """Is the phone lying unused? ``awake``: the screen is on (lock screen included; an always-on
    display is not). ``asleep_s``: seconds since the screen last went off, None when it is on or
    the phone does not say. Android counts that time in uptime, which stands still in deep sleep,
    so it can only come out too short -- never too long. Raises PhoneError when the state cannot
    be read at all: the caller must then assume the phone is in use."""
    out = shell("dumpsys power | grep -E 'mWakefulness=|mLastSleepTime=' | head -4")
    wake = re.search(r"mWakefulness=(\w+)", out)
    if not wake:
        raise PhoneError("Could not read whether the screen is on (dumpsys power).")
    down = wake.group(1) in ("Asleep", "Dozing")
    slept = re.search(r"mLastSleepTime=\d+ \((\d+) ms ago\)", out)
    return {"awake": not down, "asleep_s": int(slept.group(1)) / 1000 if down and slept else None}


# ---------------------------------------------------------------- lock screen
def in_call() -> bool:
    """True while a phone call is ringing or active. Nothing may type or tap then: key presses
    on the in-call screen can be sent into the call as keypad tones."""
    out = shell("dumpsys telephony.registry | grep -m 4 mCallState=")
    return any(v != "0" for v in re.findall(r"mCallState=(\d+)", out))


SECRET_ENTERED = False  # True from the moment unlock() types the PIN / draws the pattern


def lockscreen_in_front() -> bool:
    """The focused window is SystemUI's lock screen / bouncer (shown as NotificationShade)."""
    out = shell("dumpsys window | grep -m 1 mCurrentFocus")
    return any(k in out for k in ("NotificationShade", "com.android.systemui", "Keyguard", "Bouncer"))


def pin_saved() -> bool:
    return PIN_FILE.exists()


def _read_pin() -> str | None:
    """The saved secret: 'pattern:<digits 1-9>' for a pattern, otherwise a PIN or password."""
    try:
        pin = PIN_FILE.read_text().strip()
    except OSError:
        return None
    return pin or None


def _pattern_points(seq: str, bounds: list[int]) -> list[tuple[int, int]]:
    """Centres of the 3x3 pattern dots (1 = top-left ... 9 = bottom-right) inside ``bounds``."""
    x1, y1, x2, y2 = bounds
    cw, ch = (x2 - x1) / 3, (y2 - y1) / 3
    pts = []
    for d in seq:
        i = int(d) - 1
        pts.append((int(x1 + cw * (i % 3) + cw / 2), int(y1 + ch * (i // 3) + ch / 2)))
    return pts


def _draw_pattern(seq: str, bounds: list[int]) -> None:
    pts = _pattern_points(seq, bounds)
    cmds = [f"input motionevent DOWN {pts[0][0]} {pts[0][1]}"]
    for (ax, ay), (bx, by) in zip(pts, pts[1:]):
        for k in range(1, 6):  # interpolate so every dot on the way registers
            cmds.append(f"input motionevent MOVE {int(ax + (bx - ax) * k / 5)} {int(ay + (by - ay) * k / 5)}")
    cmds.append(f"input motionevent UP {pts[-1][0]} {pts[-1][1]}")
    shell("; ".join(cmds))


def _bouncer(nodes: list[dict]) -> tuple[str | None, list[int] | None]:
    """Which secret the lock screen is asking for right now: ('pattern', bounds) | ('pin', None) |
    ('password', None) | (None, None) when no entry pad is showing."""
    sysui = [n for n in nodes if n["pkg"].startswith("com.android.systemui") or not n["pkg"]]
    patt = next((n for n in sysui if "pattern" in (n["cls"] + n["id"] + n["desc"]).lower()
                 and n["bounds"][2] - n["bounds"][0] > 200), None)
    if patt is not None:
        return "pattern", patt["bounds"]
    descs = {n["desc"].lower() for n in sysui}
    ids = " ".join(n["id"].lower() for n in sysui)
    if "pin area" in descs or {"1", "2", "3"} <= {n["desc"] or n["text"] for n in sysui} \
            or "pinentry" in ids or "keyguard_pin_view" in ids:
        return "pin", None
    if any("EditText" in n["cls"] for n in sysui):
        return "password", None
    return None, None


def _lock_screen_clue(nodes: list[dict]) -> str:
    """Why the PIN pad may not have come up -- for the log. Never screen text itself (a lock screen
    shows private notifications): only the window in front, a count and a couple of known signs."""
    try:
        focus = shell("dumpsys window | grep -m 1 mCurrentFocus")
    except PhoneError:
        focus = ""
    m = re.search(r"u0 ([^}\s]+)", focus)
    words = " ".join((n["text"] + " " + n["desc"] + " " + n["id"]) for n in nodes).lower()
    try:
        st = screen_state()
    except PhoneError:
        st = {"awake": None}
    clue = []
    if st["awake"] is False:
        clue.append("the screen would not stay on")
    if re.search(r"pocket|mis-?touch|accidental|do not cover|don't cover", words):
        clue.append("the phone's pocket / mistouch protection is showing -- it is probably covered")
    if "try again in" in words or "too many" in words:
        clue.append("the phone is asking to wait after wrong attempts")
    clue.append(f"window in front: {m.group(1) if m else 'unknown'}; {len(nodes)} screen elements")
    return "; ".join(clue)


def unlock() -> str:
    """Unlock the phone with the PIN the user saved (``set-unlock-pin``). Returns 'already' | 'unlocked'.

    One PIN entry per call, verified afterwards; a failed entry blocks further automatic unlocks
    (Android throttles and may wipe after repeated wrong PINs) until ``reset-unlock``. The PIN is
    never printed or logged. Agents must not call this to get into the phone on their own: it is for
    the user's own scheduled automations.
    """
    global SECRET_ENTERED
    SECRET_ENTERED = False
    state = screen_state()
    if not state["awake"]:
        shell("input keyevent 224")
        time.sleep(1.0)
        state = screen_state()
    if not state["locked"]:
        return "already"
    if in_call():
        raise PhoneError("A phone call is in progress; not touching the lock screen.")
    if UNLOCK_BLOCK_FILE.exists():
        raise PhoneError("Automatic unlock is paused after a wrong PIN; it resumes after you next unlock "
                         "the phone by hand (or run: phone.py reset-unlock)")
    secret = _read_pin()
    if not secret:
        raise PhoneError("Phone is locked and no unlock PIN/password/pattern is saved "
                         "(phone.py set-unlock-pin or set-unlock-pattern).")
    pattern = secret[8:] if secret.startswith("pattern:") else None
    if pattern is None and any(ord(c) > 126 or ord(c) < 33 for c in secret):
        raise PhoneError("The saved unlock PIN/password has characters that cannot be typed automatically.")
    size = shell("wm size")
    m = re.search(r"(\d+)x(\d+)", size)
    w, h = (int(m.group(1)), int(m.group(2))) if m else (1080, 2400)
    kind, pattern_bounds, nodes = None, None, []
    # Raise the PIN pad. First just look (it may already be up); then ask Android for it without
    # touching the screen (works when the phone's pocket / mistouch protection swallows swipes);
    # only then swipe, two different ways.
    steps = [None, "wm dismiss-keyguard", "input keyevent 82",
             f"input swipe {w // 2} {int(h * 0.82)} {w // 2} {int(h * 0.30)} 250",
             f"input swipe {w // 3} {int(h * 0.60)} {w // 3} {int(h * 0.15)} 450"]
    for step in steps:
        st = screen_state()
        if not st["awake"]:
            shell("input keyevent 224")
            time.sleep(0.8)
        if step:
            if step.startswith("input swipe") and not lockscreen_in_front():
                # Something sits over the lock screen: this phone's charging animation, an alarm, the
                # call screen of any app. A swipe there could answer or dismiss it -- so never swipe;
                # just ask Android for the PIN pad once more (that needs no touch).
                step = "wm dismiss-keyguard"
            shell(step)
            time.sleep(1.3)
        if not screen_state()["locked"]:
            return "unlocked"  # face unlock or a non-secure lock got there first
        try:
            nodes = dump_screen()
        except PhoneError:
            nodes = []
        kind, pattern_bounds = _bouncer(nodes)
        if kind:
            break
    if kind is None:
        raise PhoneError("Could not bring up the lock screen's PIN/password/pattern entry "
                         f"({_lock_screen_clue(nodes)}).")
    if (kind == "pattern") != (pattern is not None):
        raise PhoneError(f"The lock screen asks for a {kind}, but the saved secret is a "
                         f"{'pattern' if pattern else 'PIN/password'}. Nothing was entered.")
    if not in_call() and not lockscreen_in_front():
        # Something took the front again after the PIN pad came up -- on this phone the charging
        # animation does that. Ask Android for the pad once more, then check again.
        shell("wm dismiss-keyguard")
        time.sleep(1.2)
    if in_call() or not lockscreen_in_front():
        # A call (or any app) came to the front while the bouncer was opening -- never type into it.
        raise PhoneError("Something other than the lock screen is in front (call?); nothing was entered.")
    # Last moment to stop cleanly (a routine job asks whether the owner has taken the phone). From
    # here to the phone's verdict nothing may interrupt: a PIN left typed but unconfirmed on the
    # pad, or a wrong-PIN message nobody read, are both worse than finishing.
    global INPUT_GUARD
    guard = INPUT_GUARD
    if guard is not None:
        guard()
    INPUT_GUARD = None
    try:
        return _enter_secret(kind, pattern, pattern_bounds, secret)
    finally:
        INPUT_GUARD = guard


def _enter_secret(kind: str, pattern: str | None, pattern_bounds, secret: str) -> str:
    """The second half of unlock(): enter the PIN / password / pattern once and read the verdict."""
    global SECRET_ENTERED
    SECRET_ENTERED = True
    if kind == "pattern":
        _draw_pattern(pattern, pattern_bounds)
    else:
        # The last look and the typing are ONE command on the phone: the PIN is typed only if, at
        # that very moment, the lock screen is the focused window and no call is ringing or active.
        # (Two separate adb calls left about a second in which a fingerprint unlock or a call
        # could put another window under the digits.)
        out = shell("if dumpsys window | grep -m 1 mCurrentFocus | grep -q -E 'NotificationShade|Keyguard|Bouncer'"
                    " && ! dumpsys telephony.registry | grep -q 'mCallState=[12]'; then input text "
                    + shlex.quote(secret) + "; else echo NOT_LOCKSCREEN; fi")
        if "NOT_LOCKSCREEN" in out:
            SECRET_ENTERED = False
            raise PhoneError("The lock screen was no longer in front at the last moment; nothing was entered.")
        time.sleep(0.6)
        if not screen_state()["locked"]:
            _clear_misses()
            return "unlocked"  # the phone accepted the PIN by itself: ENTER would land on the app behind
        shell("input keyevent 66")
    wrong_seen = False
    for i in range(8):
        time.sleep(0.6)
        if not screen_state()["locked"]:
            _clear_misses()
            return "unlocked"
        if i == 1:  # a "Wrong PIN" message can be gone again within seconds: look early as well
            try:
                early = " ".join(n["text"] + " " + n["desc"] for n in dump_screen()).lower()
                wrong_seen = any(x in early for x in ("wrong", "incorrect", "try again in", "attempts"))
            except PhoneError:
                pass
    # Pause only when Android itself says the PIN was wrong. If the entry never registered (pocket
    # mode / proximity sensor blocking touches, the bouncer closing), Android counted nothing, so
    # stopping auto-unlock for days -- as happened -- protects nothing.
    try:
        shown = " ".join(n["text"] + " " + n["desc"] for n in dump_screen()).lower()
    except PhoneError:
        shown = ""
    if lockscreen_in_front():
        shell("input keyevent 4")  # close the PIN pad (never BACK into anything else)
    if wrong_seen or any(w in shown for w in ("wrong", "incorrect", "try again in", "attempts")):
        pause_unlock()
        raise PhoneError("The phone said the saved PIN is wrong. Automatic unlock is paused (to avoid "
                         "Android's lockout) until you next unlock the phone by hand.")
    # No verdict could be read. Once that is harmless (touches blocked in a pocket); but if the saved
    # PIN is simply out of date and its "wrong PIN" message cannot be seen, every retry is a wrong
    # attempt. So: twice in a row without an unlock in between = stop until the owner unlocks.
    misses = _misses() + 1
    try:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        (STATE_DIR / "unlock_misses").write_text(str(misses))
    except OSError:
        pass
    if misses >= 2:
        pause_unlock()
        raise PhoneError("The saved PIN was entered twice without the phone unlocking. Automatic unlock is "
                         "paused until you next unlock the phone by hand (if you changed your PIN: "
                         "phone.py set-unlock-pin).")
    raise PhoneError("The phone did not unlock, but no wrong-PIN message was shown (touches blocked? "
                     "phone in a pocket?). Will try again later.")


def _misses() -> int:
    try:
        return int((STATE_DIR / "unlock_misses").read_text().strip() or 0)
    except (OSError, ValueError):
        return 0


def _clear_misses() -> None:
    try:
        (STATE_DIR / "unlock_misses").unlink(missing_ok=True)
    except OSError:
        pass


def unlock_paused() -> bool:
    return UNLOCK_BLOCK_FILE.exists()


def pause_unlock() -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    UNLOCK_BLOCK_FILE.write_text(time.strftime("%Y-%m-%d %H:%M:%S"))


def resume_unlock() -> None:
    UNLOCK_BLOCK_FILE.unlink(missing_ok=True)
    _clear_misses()


def lock() -> bool:
    """Lock the phone now. The POWER key (not SLEEP) honours 'power button instantly locks', so
    there is no unlocked-but-dark gap of the lock-after-timeout delay. Returns True once locked."""
    if screen_state()["awake"]:
        shell("input keyevent 26")
    else:
        shell("input keyevent 223")
    for _ in range(6):
        time.sleep(0.5)
        if screen_state()["locked"]:
            return True
    return False


# ---------------------------------------------------------------- actions
def tap_xy(x: int, y: int) -> None:
    shell(f"input tap {int(x)} {int(y)}")


def type_text(text: str) -> None:
    focused = [n for n in dump_screen() if n["focused"]]
    if any(n["password"] for n in focused):
        raise PhoneError("Refused: the focused field is a password field. Agents never type passwords; "
                         "the user must enter it (or use the phone's autofill).")
    # `input text` treats spaces specially and the device shell parses the rest.
    escaped = text.replace("%", "%%").replace(" ", "%s")
    shell("input text " + shlex.quote(escaped))


def swipe(direction: str) -> None:
    size = shell("wm size")
    m = re.search(r"(\d+)x(\d+)", size)
    w, h = (int(m.group(1)), int(m.group(2))) if m else (1080, 2400)
    cx, cy = w // 2, h // 2
    dx, dy = {"up": (0, -h // 3), "down": (0, h // 3), "left": (-w // 3, 0), "right": (w // 3, 0)}[direction]
    # "swipe up" = finger moves up = content scrolls down (reveals what is below).
    shell(f"input swipe {cx - dx // 2} {cy - dy // 2} {cx + dx // 2} {cy + dy // 2} 300")


def open_app(package: str) -> None:
    """Bring an app to the front the way its home-screen icon does.

    NOT with ``monkey -p <pkg> -c ...LAUNCHER 1`` (used until Dec 2026): on its way out monkey
    un-freezes screen rotation, which switched the owner's Auto-rotate ON at every job. Measured
    on the phone 24 Dec 2026 -- even ``monkey ... 0``, which opens nothing, turned
    accelerometer_rotation from 0 to 1 -- and InTouch's login cannot be used sideways."""
    # query-activities lists every launcher entry (resolve-activity answers with Android's chooser
    # when an app has two); the first one is taken, as a tap on its first icon would.
    out = shell("cmd package query-activities --brief -a android.intent.action.MAIN "
                f"-c android.intent.category.LAUNCHER {shlex.quote(package)}")
    activity = next((line.strip() for line in out.splitlines() if line.strip().startswith(package + "/")), "")
    if not activity:
        raise PhoneError(f"Could not launch {package} (not installed?)")
    # 0x10200000 = NEW_TASK | RESET_TASK_IF_NEEDED, what a launcher sends: a running app comes back
    # to the front where it was instead of starting again.
    out = shell("am start -a android.intent.action.MAIN -c android.intent.category.LAUNCHER "
                f"-f 0x10200000 -n {shlex.quote(activity)}")
    # (am writes its errors to stderr and exits non-zero, which adb() already raises on; this only
    # catches a link that merges the two -- anchored, so an activity called ...ErrorActivity is fine)
    if re.search(r"^\s*Error\b", out, re.M):
        raise PhoneError(f"Could not launch {package}: {(out.strip().splitlines() or [''])[-1][:120]}")


def wait_text(text: str, timeout: float) -> dict:
    deadline = time.time() + timeout
    needle = text.lower()
    while time.time() < deadline:
        for n in visible_elements(dump_screen()):
            if needle in n["text"].lower() or needle in n["desc"].lower():
                return n
        time.sleep(1.0)
    raise PhoneError(f"Timed out after {timeout:.0f}s waiting for '{text}'")


# ---------------------------------------------------------------- CLI
def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="phone.py", description=__doc__.split("\n")[0])
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("status")
    sub.add_parser("connect")
    sub.add_parser("current")
    s = sub.add_parser("screen")
    s.add_argument("--all", action="store_true")
    s.add_argument("--json", action="store_true")
    t = sub.add_parser("tap")
    t.add_argument("index", nargs="?", type=int)
    t.add_argument("--text")
    t.add_argument("--desc")
    t.add_argument("--force", action="store_true")
    xy = sub.add_parser("tap-xy")
    xy.add_argument("x", type=int)
    xy.add_argument("y", type=int)
    ty = sub.add_parser("type")
    ty.add_argument("text")
    k = sub.add_parser("key")
    k.add_argument("name", choices=sorted(KEYS))
    sw = sub.add_parser("swipe")
    sw.add_argument("direction", choices=["up", "down", "left", "right"])
    o = sub.add_parser("open")
    o.add_argument("package")
    a = sub.add_parser("apps")
    a.add_argument("filter", nargs="?", default="")
    w = sub.add_parser("wait")
    w.add_argument("--text", required=True)
    w.add_argument("--timeout", type=float, default=15)
    sub.add_parser("set-unlock-pin", help="save the lock-screen PIN or password (you type it; not echoed)")
    sub.add_parser("set-unlock-pattern", help="save the lock-screen pattern as dot numbers 1-9 (not echoed)")
    sub.add_parser("clear-unlock-pin")
    sub.add_parser("reset-unlock", help="allow automatic unlock again after a failed attempt")
    args = p.parse_args(argv)

    try:
        if args.cmd == "connect":
            print(connect())
            return 0
        if args.cmd in ("set-unlock-pin", "set-unlock-pattern"):
            import getpass
            if not sys.stdin.isatty():
                raise SystemExit("Run this yourself in the Termux app so you can type it.")
            if args.cmd == "set-unlock-pattern":
                print("Number the dots like a keypad: 1 2 3 / 4 5 6 / 7 8 9, and type your pattern's dots "
                      "in order (e.g. an L shape is 14789).")
                prompt = "Pattern dots (not shown): "
            else:
                prompt = "Lock-screen PIN or password (not shown): "
            first = getpass.getpass(prompt)
            again = getpass.getpass("Again to confirm: ")
            if not first or first != again:
                raise SystemExit("They did not match; nothing saved.")
            if args.cmd == "set-unlock-pattern":
                if not re.fullmatch(r"[1-9]{4,9}", first) or len(set(first)) != len(first):
                    raise SystemExit("A pattern is 4-9 different dots numbered 1-9; nothing saved.")
                first = "pattern:" + first
            CONFIG_DIR.mkdir(parents=True, exist_ok=True)
            os.chmod(CONFIG_DIR, 0o700)
            fd = os.open(PIN_FILE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w") as fh:
                fh.write(first)
            UNLOCK_BLOCK_FILE.unlink(missing_ok=True)
            print(f"Saved (readable only by Termux): {PIN_FILE}")
            return 0
        if args.cmd == "clear-unlock-pin":
            PIN_FILE.unlink(missing_ok=True)
            print("Saved unlock PIN deleted.")
            return 0
        if args.cmd == "reset-unlock":
            UNLOCK_BLOCK_FILE.unlink(missing_ok=True)
            print("Automatic unlock allowed again.")
            return 0
        ensure_connected()
        if args.cmd in ("tap", "tap-xy", "type", "key", "swipe", "open") and in_call() \
                and not getattr(args, "force", False):
            raise PhoneError("A phone call is in progress -- not tapping or typing (keys can become "
                             "keypad tones in the call). Try again after the call.")
        if args.cmd == "status":
            st = screen_state()
            print(json.dumps({"adb": SERIAL, "connected": True, **st, "foreground": foreground()}))
        elif args.cmd == "current":
            print(foreground())
        elif args.cmd == "screen":
            elems = mask_login_inputs(visible_elements(dump_screen(), args.all))
            save_screen(elems)
            if args.json:
                print(json.dumps(elems))
            else:
                print(f"# {foreground()}  ({len(elems)} elements; tap with: phone.py tap N)")
                for e in elems:
                    print(describe(e))
        elif args.cmd == "tap":
            if args.index is not None:
                elems = load_screen()
                if not 0 <= args.index < len(elems):
                    raise PhoneError(f"No element [{args.index}] on the saved screen.")
                target = elems[args.index]
            elif args.text or args.desc:
                target = find_by(visible_elements(dump_screen()), args.text, args.desc)
            else:
                raise PhoneError("tap needs an index, --text or --desc")
            label = target["text"] or target["desc"]
            check_allowed(label, args.force)
            tap_xy(*target["center"])
            print(f"tapped [{target.get('i', '?')}] \"{label}\" @{target['center'][0]},{target['center'][1]}")
        elif args.cmd == "tap-xy":
            tap_xy(args.x, args.y)
            print(f"tapped @{args.x},{args.y}")
        elif args.cmd == "type":
            type_text(args.text)
            print(f"typed {len(args.text)} characters")
        elif args.cmd == "key":
            shell(f"input keyevent {KEYS[args.name]}")
            print(f"pressed {args.name}")
        elif args.cmd == "swipe":
            swipe(args.direction)
            print(f"swiped {args.direction}")
        elif args.cmd == "open":
            open_app(args.package)
            print(f"opened {args.package}")
        elif args.cmd == "apps":
            pkgs = sorted(l.split(":", 1)[1] for l in shell("pm list packages -3").splitlines() if ":" in l)
            print("\n".join(p for p in pkgs if args.filter.lower() in p.lower()))
        elif args.cmd == "wait":
            n = wait_text(args.text, args.timeout)
            print(f"found \"{n['text'] or n['desc']}\" @{n['center'][0]},{n['center'][1]}")
        return 0
    except PhoneError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
