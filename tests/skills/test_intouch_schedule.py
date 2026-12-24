"""Schedule parsing and book-on window logic of the custom InTouch skill (no phone needed)."""
from __future__ import annotations

import datetime as dt
import importlib.util
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = ROOT / "skills" / "android" / "intouch" / "scripts"


@pytest.fixture(scope="module")
def intouch():
    sys.path.insert(0, str(ROOT / "skills" / "android" / "phone-control" / "scripts"))
    spec = importlib.util.spec_from_file_location("intouch_skill", SCRIPTS / "intouch.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


TODAY = dt.date(2026, 11, 19)


def test_time_range_with_long_date(intouch):
    shifts = intouch.parse_shifts(["Thursday 20 November 2026", "Site A", "08:00 - 16:00"], today=TODAY)
    assert shifts == [{"start": "2026-11-20T08:00", "end": "2026-11-20T16:00",
                       "raw": "08:00 - 16:00", "source": "parsed"}]


def test_overnight_shift_ends_next_day(intouch):
    (s,) = intouch.parse_shifts(["21/11/2026 22:00 - 06:00"], today=TODAY)
    assert s["start"] == "2026-11-21T22:00" and s["end"] == "2026-11-22T06:00"


def test_am_pm_and_undated_time_is_today(intouch):
    (s,) = intouch.parse_shifts(["7:30 am to 3:30 pm"], today=TODAY)
    assert s["start"] == "2026-11-19T07:30" and s["end"] == "2026-11-19T15:30"


def test_no_shift_text_yields_nothing(intouch):
    assert intouch.parse_shifts(["You don't have any shifts right now.", "REFRESH"], today=TODAY) == []


def test_calendar_day_labels_alone_are_not_shifts(intouch):
    assert intouch.parse_shifts(["Monday 23 November 2026", "Tuesday 24 November 2026"], today=TODAY) == []


def test_window_is_15_before_to_15_after(intouch):
    opens, closes = intouch.window({"start": "2026-11-20T08:00"}, intouch.DEFAULTS)
    assert opens == dt.datetime(2026, 11, 20, 7, 45)
    assert closes == dt.datetime(2026, 11, 20, 8, 15)


def test_merge_keeps_manual_and_replaces_parsed(intouch, tmp_path, monkeypatch):
    monkeypatch.setattr(intouch, "SCHEDULE_FILE", tmp_path / "schedule.json")
    future = (dt.datetime.now() + dt.timedelta(days=2)).replace(second=0, microsecond=0)
    manual = {"start": future.isoformat(timespec="minutes"), "end": None, "raw": "", "source": "manual"}
    stale = {"start": (future + dt.timedelta(hours=3)).isoformat(timespec="minutes"), "end": None,
             "raw": "", "source": "parsed"}
    intouch.save_json(intouch.SCHEDULE_FILE, [manual, stale])
    fresh = {"start": (future + dt.timedelta(days=1)).isoformat(timespec="minutes"), "end": None,
             "raw": "", "source": "parsed"}
    # One read without the saved shift does not delete it (2 Dec 2026: one bad read wiped 14 shifts).
    t0 = dt.datetime.now()
    merged = intouch.merge_schedule([fresh], replace_source=True, now=t0)
    assert [s["start"] for s in merged] == [manual["start"], stale["start"], fresh["start"]]
    assert merged[1]["missing"] == 1 and "missing" not in merged[0]
    # Seen again: the mark is cleared.
    merged = intouch.merge_schedule([fresh, stale], replace_source=True, now=t0 + dt.timedelta(hours=1))
    assert "missing" not in merged[1]
    # A read retried within minutes is one observation, not three.
    for minutes in (120, 130, 150):
        merged = intouch.merge_schedule([fresh], replace_source=True, now=t0 + dt.timedelta(minutes=minutes))
    assert merged[1]["start"] == stale["start"] and merged[1]["missing"] == 1
    # Three separate reads, hours apart, but within half a day: still kept.
    for h in (6, 10):
        merged = intouch.merge_schedule([fresh], replace_source=True, now=t0 + dt.timedelta(hours=h))
    assert merged[1]["start"] == stale["start"] and merged[1]["missing"] == 3
    # Still missing more than 12 hours after it first went missing: now it is dropped.
    merged = intouch.merge_schedule([fresh], replace_source=True, now=t0 + dt.timedelta(hours=15))
    assert [s["start"] for s in merged] == [manual["start"], fresh["start"]]
    # A shift seen again gets its fresh details (the manager shortened it): same start, new end.
    shorter = dict(fresh, end=(future + dt.timedelta(days=1, hours=6)).isoformat(timespec="minutes"))
    merged = intouch.merge_schedule([shorter], replace_source=True, now=t0 + dt.timedelta(hours=16))
    assert merged[1]["end"] == shorter["end"]


def test_labels_hit_matches_whole_words_only(intouch):
    elems = [{"text": "Book on", "desc": "", "clickable": True},
             {"text": "Facebook online", "desc": "", "clickable": True}]
    assert intouch._labels_hit(elems, ["book on"])["text"] == "Book on"
    assert intouch._labels_hit(elems[1:], ["book on"]) is None


def test_redact_hides_the_password(intouch):
    assert intouch._redact("Login failed for hunter2!", "hunter2") == "Login failed for [redacted]!"
    assert intouch._redact("Login failed", None) == "Login failed"


def test_login_refuses_after_a_failed_attempt(intouch, tmp_path, monkeypatch):
    monkeypatch.setattr(intouch, "LOGIN_BLOCK_FILE", tmp_path / "login_blocked")
    (tmp_path / "login_blocked").write_text("x")
    with pytest.raises(intouch.PhoneError, match="paused"):
        intouch.login(intouch.DEFAULTS, [])


def test_login_without_saved_password_asks_user(intouch, tmp_path, monkeypatch):
    monkeypatch.setattr(intouch, "LOGIN_BLOCK_FILE", tmp_path / "login_blocked")
    monkeypatch.setattr(intouch, "SECRET_FILE", tmp_path / "password")
    with pytest.raises(intouch.PhoneError, match="set-password"):
        intouch.login(intouch.DEFAULTS, [])


def test_empty_app_has_no_shift_content(intouch):
    real_empty_read = ["You don't have any shifts right now.", "REFRESH", "Go back to the previous month",
                       "Go forward to the next month", "November 2026", "Today", "Monday 26 October 2026",
                       "Thursday 19 November 2026", "Monday", "Tuesday", "19", "REQUEST HOLIDAY"]
    assert intouch.has_shift_content(real_empty_read) is False


def test_calendar_with_a_shift_marker_has_content(intouch):
    assert intouch.has_shift_content(["November 2026", "Friday 20 November 2026", "Day shift - Site A"]) is True


def test_type_command_types_each_character_exactly(intouch):
    cmd = intouch._type_command("a b%s'!")
    assert cmd == ("input text a; input keyevent 62; input text b; input text %; input text s; "
                   "input text ''\"'\"''; input text '!'")


def _el(text, y, clickable=False):
    return {"text": text, "desc": "", "clickable": clickable, "center": [600, y], "cls": "TextView", "pkg": ""}


def test_two_shifts_same_day_each_gets_its_own_button(intouch):
    elems = [_el("08:00 - 12:00", 600), _el("BOOK ON", 800, True),
             _el("16:00 - 20:00", 1300), _el("BOOK ON", 1500, True)]
    first = intouch._shift_anchor(elems, dt.datetime(2026, 11, 20, 8, 0))
    second = intouch._shift_anchor(elems, dt.datetime(2026, 11, 20, 16, 0))
    buttons = intouch._all_hits(elems, intouch.DEFAULTS["book_on_labels"])
    assert intouch._nearest(buttons, first)["center"][1] == 800
    assert intouch._nearest(buttons, second)["center"][1] == 1500


def test_time_anchor_does_not_match_inside_other_times(intouch):
    elems = [_el("18:00 - 22:00", 600)]
    assert intouch._shift_anchor(elems, dt.datetime(2026, 11, 20, 8, 0)) is None  # 8:00 inside 18:00


def test_twelve_hour_times_are_recognised(intouch):
    elems = [_el("Shift 4:30 pm", 600)]
    assert intouch._shift_anchor(elems, dt.datetime(2026, 11, 20, 16, 30)) is not None


class _Clock:
    def __init__(self, start):
        self.now = start


@pytest.fixture
def service(intouch, tmp_path, monkeypatch):
    monkeypatch.setattr(intouch, "STATE_DIR", tmp_path)
    monkeypatch.setattr(intouch, "STATE_FILE", tmp_path / "state.json")
    monkeypatch.setattr(intouch, "SCHEDULE_FILE", tmp_path / "schedule.json")
    monkeypatch.setattr(intouch, "LOG_FILE", tmp_path / "log")
    monkeypatch.setattr(intouch, "AUDIT_FILE", tmp_path / "audit.jsonl")
    monkeypatch.setattr(intouch, "CONFIG_FILE", tmp_path / "config.json")
    monkeypatch.setenv("INTOUCH_VERBOSE", "0")
    sent = []
    monkeypatch.setattr(intouch, "notify", lambda title, text, nid="": sent.append(title))
    svc = intouch._Service()
    monkeypatch.setattr(svc, "link", lambda cfg, force=False: True)
    return svc, sent


def test_retries_every_two_minutes_until_booked(intouch, service, monkeypatch):
    svc, sent = service
    shift = {"start": "2026-11-20T08:00", "end": "2026-11-20T12:00"}
    results = iter([("not_available", "not on site"), ("not_available", "not on site"), ("booked", "ok")])
    calls = []
    monkeypatch.setattr(intouch, "book_on_once", lambda cfg, shift=None: (calls.append(shift["start"]), next(results))[1])
    t = dt.datetime(2026, 11, 20, 7, 44)
    for _ in range(20):  # 07:44 .. 07:53:30 in 30 s ticks
        svc.handle_shift(shift, intouch.DEFAULTS, t)
        t += dt.timedelta(seconds=30)
    assert len(calls) == 3                       # 07:45, 07:47, 07:49 -- then booked, stops
    assert svc.state["shifts"][shift["start"]]["status"] == "booked"
    assert sent == ["InTouch book-on window open", "Booked on ✔"]


def test_window_closing_without_book_on_notifies(intouch, service, monkeypatch):
    svc, sent = service
    shift = {"start": "2026-11-20T08:00", "end": None}
    monkeypatch.setattr(intouch, "book_on_once", lambda cfg, shift=None: ("not_available", "not on site"))
    t = dt.datetime(2026, 11, 20, 7, 45)
    while t <= dt.datetime(2026, 11, 20, 8, 16):
        svc.handle_shift(shift, intouch.DEFAULTS, t)
        t += dt.timedelta(seconds=30)
    st = svc.state["shifts"][shift["start"]]
    assert st["status"] == "missed" and st["attempts"] == 16   # every 2 min across the 30-min window
    assert sent[-1] == "NOT booked on ✖"


def test_two_shifts_in_one_day_are_booked_independently(intouch, service, monkeypatch):
    svc, sent = service
    a = {"start": "2026-11-20T08:00", "end": "2026-11-20T12:00"}
    b = {"start": "2026-11-20T16:00", "end": "2026-11-20T20:00"}
    booked_for = []
    monkeypatch.setattr(intouch, "book_on_once",
                        lambda cfg, shift=None: (booked_for.append(shift["start"]), ("booked", "ok"))[1])
    for t in (dt.datetime(2026, 11, 20, 7, 50), dt.datetime(2026, 11, 20, 15, 50)):
        for s in (a, b):
            svc.handle_shift(s, intouch.DEFAULTS, t)
    assert booked_for == [a["start"], b["start"]]
    assert all(svc.state["shifts"][s["start"]]["status"] == "booked" for s in (a, b))


def test_locked_phone_is_rechecked_fast_and_books_soon_after_unlock(intouch, service, monkeypatch):
    svc, sent = service
    shift = {"start": "2026-11-20T08:00", "end": None}
    # Locked for the first ~3 minutes of the window, then unlocked and InTouch accepts.
    unlock_at = dt.datetime(2026, 11, 20, 7, 48)
    clock = {"t": None}
    calls = []

    def fake_book_on(cfg, shift=None):
        calls.append(clock["t"])
        return ("locked", "phone is locked") if clock["t"] < unlock_at else ("booked", "ok")

    monkeypatch.setattr(intouch, "book_on_once", fake_book_on)
    t = dt.datetime(2026, 11, 20, 7, 45)
    while t <= dt.datetime(2026, 11, 20, 7, 52):
        clock["t"] = t
        svc.handle_shift(shift, intouch.DEFAULTS, t)
        t += dt.timedelta(seconds=10)
    st = svc.state["shifts"][shift["start"]]
    assert st["status"] == "booked"
    assert calls[-1] - unlock_at <= dt.timedelta(seconds=30)   # booked within 30 s of unlocking
    assert st["attempts"] == 1                                  # locked checks are not counted
    assert sent.count("Unlock your phone") == 1                 # one alert in the first 6 minutes


def test_a_crashing_tick_does_not_stop_the_service(intouch, service, monkeypatch):
    svc, _ = service
    monkeypatch.setattr(svc, "tick", lambda: (_ for _ in ()).throw(RuntimeError("boom")))
    ticks = []
    monkeypatch.setattr(intouch.time, "sleep", lambda s: (ticks.append(s), len(ticks) > 2 and (_ for _ in ()).throw(SystemExit))[1])
    monkeypatch.setattr(intouch, "_Service", lambda: svc)
    monkeypatch.setattr(intouch, "PID_FILE", intouch.STATE_DIR / "pid")
    with pytest.raises(SystemExit):
        intouch.daemon(intouch.DEFAULTS)
    assert len(ticks) == 3  # kept looping after each error


def test_fingerprint_prompt_picks_the_real_cancel_button(intouch):
    # Exact shape of InTouch's prompt as dumped from the phone.
    elems = [
        {"text": "", "desc": "Cancel", "clickable": True, "bounds": [0, 0, 1216, 2688], "center": [608, 1344]},
        {"text": "", "desc": "", "clickable": True, "bounds": [0, 907, 1216, 2688], "center": [608, 1797]},
        {"text": "Place your finger on the device fingerprint reader to login", "desc": "", "clickable": False,
         "bounds": [13, 1643, 1203, 1718], "center": [608, 1680]},
        {"text": "CANCEL", "desc": "", "clickable": True, "bounds": [364, 2409, 852, 2539], "center": [608, 2474]},
    ]
    assert intouch._labels_hit(elems, ["cancel"])["center"] == [608, 2474]


def test_password_manager_sheet_is_recognised(intouch):
    sheet = [{"text": "Use your saved password for InTouch?", "desc": "", "clickable": False},
             {"text": "No, thanks", "desc": "", "clickable": True},
             {"text": "Continue", "desc": "", "clickable": True}]
    login_form = [{"text": "Login", "desc": "", "clickable": False},
                  {"text": "LOGIN", "desc": "", "clickable": True}]
    assert intouch._is_autofill_sheet(sheet) is True
    assert intouch._is_autofill_sheet(login_form) is False


def test_book_on_waits_during_a_call(intouch, monkeypatch):
    monkeypatch.setattr(intouch.phone, "in_call", lambda: True)
    monkeypatch.setattr(intouch.phone, "shell", lambda cmd, timeout=30: "")
    touched = []
    monkeypatch.setattr(intouch, "read_shift_list", lambda cfg: touched.append(1))
    assert intouch.book_on_once(intouch.DEFAULTS)[0] == "in_call"
    assert touched == []


def test_user_is_busy_during_a_call(intouch, monkeypatch):
    monkeypatch.setattr(intouch.phone, "in_call", lambda: True)
    assert intouch.user_is_busy(intouch.DEFAULTS) is True


@pytest.mark.parametrize("awake, locked, fg, busy", [
    (True, False, "com.android.settings/com.android.settings.SubSettings", True),
    (True, False, "com.zte.mifavor.launcher/com.android.launcher3.uioverrides.QuickstepLauncher", False),
    (True, True, "com.android.systemui/.NotificationShade", False),
    (False, False, "com.whatsapp/.Main", False),
    (True, False, "com.mitie.InTouch/crc6493f6d9cfde9a7df8.MainActivity", False),
])
def test_user_is_busy(intouch, monkeypatch, awake, locked, fg, busy):
    monkeypatch.setattr(intouch.phone, "in_call", lambda: False)
    monkeypatch.setattr(intouch.phone, "screen_state", lambda: {"awake": awake, "locked": locked})
    monkeypatch.setattr(intouch.phone, "foreground", lambda: fg)
    assert intouch.user_is_busy(intouch.DEFAULTS) is busy


def test_phone_blocklist_refuses_logout():
    sys.path.insert(0, str(ROOT / "skills" / "android" / "phone-control" / "scripts"))
    import phone

    with pytest.raises(phone.PhoneError):
        phone.check_allowed("LOGOUT", force=False)
    phone.check_allowed("BOOK ON", force=False)


# ---- schedule reads are rationed: they take over the phone ---------------------------------
@pytest.fixture
def reads(intouch, service, monkeypatch):
    """Count real phone takeovers for schedule reads; each tick is one 30 s service loop."""
    svc, sent = service
    monkeypatch.setattr(intouch, "CONFIG_FILE", intouch.STATE_DIR / "config.json")
    monkeypatch.setattr(intouch._Service, "link", lambda self, cfg, force=False: True)  # no real adb
    monkeypatch.setattr(intouch, "log", lambda msg: None)
    monkeypatch.setattr(intouch, "user_is_busy", lambda cfg: False)
    monkeypatch.setattr(intouch, "ensure_awake_unlocked", lambda: "ok")
    monkeypatch.setattr(intouch, "relock_if_we_unlocked", lambda: None)
    calls = []
    outcome = {"fail": False}

    def refresh(cfg):
        calls.append(1)
        if outcome["fail"]:
            raise intouch.PhoneError("InTouch did not open")
        return []

    monkeypatch.setattr(intouch, "refresh_schedule", refresh)

    def run(svc, start, minutes):
        t = start
        for _ in range(minutes * 2):
            svc.tick(t)
            t += dt.timedelta(seconds=30)
        return t

    return svc, sent, calls, outcome, run


def test_a_normal_day_reads_exactly_three_times(intouch, reads):
    svc, _, calls, _, run = reads
    svc.state["last_read_ok"] = "2026-11-19T19:00"  # not a first start
    svc.startup_pending = False
    run(svc, dt.datetime(2026, 11, 20, 0, 0), 24 * 60)
    assert len(calls) == 3  # 07:00, 13:00, 19:00


def test_restarting_the_service_does_not_read_again(intouch, reads):
    svc, _, calls, _, run = reads
    run(svc, dt.datetime(2026, 11, 20, 13, 30), 5)          # first ever start: one read
    assert len(calls) == 1
    for _ in range(6):                                        # watchdog restarts, code updates...
        svc = intouch._Service()
        run(svc, dt.datetime(2026, 11, 20, 14, 0), 5)
    assert len(calls) == 1


def test_overdue_check_times_collapse_into_one_read(intouch, reads):
    svc, _, calls, _, run = reads
    svc.state["last_read_ok"] = "2026-11-19T19:00"
    svc.startup_pending = False
    run(svc, dt.datetime(2026, 11, 20, 20, 0), 60)           # 07/13/19 all missed (phone off)
    assert len(calls) == 1


def test_failed_reads_give_up_after_three_tries(intouch, reads):
    svc, sent, calls, outcome, run = reads
    svc.state["last_read_ok"] = "2026-11-19T19:00"
    svc.startup_pending = False
    outcome["fail"] = True
    run(svc, dt.datetime(2026, 11, 20, 7, 0), 5 * 60)        # 07:00 .. 12:00
    assert len(calls) == 3                                    # 07:00, 07:10, 07:30 -- then stops
    assert sent == ["Couldn't read your InTouch shifts"]
    run(svc, dt.datetime(2026, 11, 20, 13, 0), 5)            # next check time tries again
    assert len(calls) == 4


def test_never_more_than_the_daily_cap(intouch, reads):
    svc, _, calls, outcome, run = reads
    svc.state["last_read_ok"] = "2026-11-19T19:00"
    svc.startup_pending = False
    outcome["fail"] = True
    run(svc, dt.datetime(2026, 11, 20, 0, 0), 24 * 60)
    assert len(calls) == 5                                    # 3 at 07:00, then the cap of 5


def test_no_extra_read_before_a_window_by_default(intouch, reads):
    svc, _, calls, _, run = reads
    svc.state["last_read_ok"] = "2026-11-20T07:00"
    svc.startup_pending = False
    svc.state["checks"]["2026-11-20 07:00"] = "2026-11-20T07:00"
    (intouch.STATE_DIR / "schedule.json").write_text('[{"start": "2026-11-20T11:00", "end": null}]')
    monkeypatch_book = lambda cfg, shift=None: ("booked", "ok")
    intouch.book_on_once, saved = monkeypatch_book, intouch.book_on_once
    try:
        run(svc, dt.datetime(2026, 11, 20, 9, 0), 2 * 60)    # 09:00 .. 11:00, window opens 10:45
    finally:
        intouch.book_on_once = saved
    assert len(calls) == 0


# ---- real InTouch Shift List text (Nov 2026) --------------------------------------------------
SAT_READ = ("SUNDAY 22ND NOVEMBER | REM Shard Place - BAU | REM Shard Place | Shard Quarter, 28-30 London Bridge | "
            "SE1 9SG | Scheduled | Sun 07:00 - 19:00 | 12 hr | Short Term Events | 32 London Bridge | The Shard | "
            "Scheduled | Sun 19:30 - 20:00 | 30 min").split(" | ")
SUN_READ = ("TODAY|REM Shard Place - BAU|REM Shard Place|Shard Quarter, 28-30 London Bridge|SE1 9SG|On Site|"
            "Sun 07:00|12 hr|Short Term Events|32 London Bridge|The Shard|Scheduled|Sun 19:30 - 20:00|30 min|"
            "MONDAY 23RD NOVEMBER|November 2026|Today|Monday 23 November 2026|Tuesday 24 November 2026").split("|")


def test_yearless_day_heading_gives_the_right_day(intouch):
    # Read on Saturday: the 7-7 shift is on SUNDAY, not "today".
    got = intouch.parse_shifts(SAT_READ, dt.date(2026, 11, 21))
    assert [(s["start"], s["end"]) for s in got] == [("2026-11-22T07:00", "2026-11-22T19:00"),
                                                    ("2026-11-22T19:30", "2026-11-22T20:00")]


def test_start_time_plus_length_is_a_shift(intouch):
    got = intouch.parse_shifts(SUN_READ, dt.date(2026, 11, 22))
    assert [(s["start"], s["end"]) for s in got] == [("2026-11-22T07:00", "2026-11-22T19:00"),
                                                    ("2026-11-22T19:30", "2026-11-22T20:00")]


def test_weekday_without_heading_is_the_next_such_day(intouch):
    got = intouch.parse_shifts(["Scheduled", "Wed 19:00 - 07:00", "12 hr"], dt.date(2026, 11, 23))  # a Monday
    assert (got[0]["start"], got[0]["end"]) == ("2026-11-25T19:00", "2026-11-26T07:00")


def test_a_lone_time_is_not_a_shift(intouch):
    assert intouch.parse_shifts(["Last updated 10:32", "10:32"], dt.date(2026, 11, 23)) == []


@pytest.mark.parametrize("text,minutes", [("12 hr", 720), ("30 min", 30), ("8.5 hrs", 510),
                                          ("1 hr 30 min", 90), ("Scheduled", None)])
def test_duration(intouch, text, minutes):
    d = intouch._duration(text)
    assert (d.total_seconds() // 60 if d else None) == minutes


def test_on_site_card_counts_as_booked(intouch):
    assert "on site" in intouch.DEFAULTS["booked_labels"]


# ---- audit log -----------------------------------------------------------------------------------
def test_audit_records_and_formats(intouch, service):
    intouch.audit("book_on", "failed", "attempt 1: not on site", shift="2026-11-22T07:00")
    intouch.audit("read", "ok", "2 upcoming shift(s)")
    recs = intouch.read_audit(1)
    assert [r["action"] for r in recs] == ["book_on", "read"]
    text = intouch.format_audit(recs)
    assert "✖ Book-on [11-22 07:00]: failed -- attempt 1: not on site" in text
    assert "✔ Read shifts: ok" in text
    assert "Read shifts" not in intouch.format_audit(recs, failures_only=True)


def test_new_shift_is_audited_and_notified(intouch, service, monkeypatch):
    svc, sent = service
    monkeypatch.setattr(intouch, "read_shift_list", lambda cfg, pages=1: (SAT_READ, []))
    monkeypatch.setattr(intouch, "read_calendar", lambda cfg: [])
    monkeypatch.setattr(intouch, "read_calendar_shifts", lambda cfg: [])
    monkeypatch.setattr(intouch.phone, "shell", lambda cmd, timeout=30: "")
    monkeypatch.setattr(intouch.dt, "date", type("D", (dt.date,), {"today": classmethod(lambda c: dt.date(2026, 11, 21))}))
    monkeypatch.setattr(intouch.dt, "datetime", type("T", (dt.datetime,), {"now": classmethod(lambda c: dt.datetime(2026, 11, 21, 19, 0))}))
    intouch.refresh_schedule(intouch.DEFAULTS)
    assert sent == ["New shifts"]
    added = [r for r in intouch.read_audit(9999) if r["action"] == "shift"]
    assert [r["shift"] for r in added] == ["2026-11-22T07:00", "2026-11-22T19:30"]


# ---- unlock pause ------------------------------------------------------------------------------
def test_paused_unlock_does_not_wake_the_screen(intouch, service, monkeypatch):
    shells = []
    monkeypatch.setattr(intouch.phone, "in_call", lambda: False)
    monkeypatch.setattr(intouch.phone, "screen_state", lambda: {"awake": False, "locked": True})
    monkeypatch.setattr(intouch.phone, "pin_saved", lambda: True)
    monkeypatch.setattr(intouch.phone, "unlock_paused", lambda: True)
    monkeypatch.setattr(intouch.phone, "shell", lambda cmd, timeout=30: shells.append(cmd) or "")
    assert intouch.ensure_awake_unlocked() == "locked"
    assert shells == []


def test_pause_lifts_after_the_user_unlocks(intouch, service, monkeypatch):
    state = {"paused": True}
    monkeypatch.setattr(intouch.phone, "unlock_paused", lambda: state["paused"])
    monkeypatch.setattr(intouch.phone, "resume_unlock", lambda: state.update(paused=False))
    monkeypatch.setattr(intouch.phone, "screen_state", lambda: {"awake": True, "locked": True})
    intouch.resume_unlock_if_user_unlocked()
    assert state["paused"]                       # still locked: nothing changes
    monkeypatch.setattr(intouch.phone, "screen_state", lambda: {"awake": True, "locked": False})
    intouch.resume_unlock_if_user_unlocked()
    assert not state["paused"]                   # the user unlocked it by hand


# ---- starting a shift = tapping its card (InTouch, seen live 23 Nov) ---------------------------
def _node(text, bounds, clickable=False, cls="TextView", desc="", pkg="com.mitie.InTouch"):
    x1, y1, x2, y2 = bounds
    return {"text": text, "desc": desc, "cls": cls, "pkg": pkg, "clickable": clickable, "password": False,
            "bounds": list(bounds), "center": [(x1 + x2) // 2, (y1 + y2) // 2], "id": ""}


def _list_screen(status="Scheduled"):
    return [_node("Shift List", (481, 153, 788, 244)), _node("", (0, 289, 244, 445), desc="Selected "),
            _node("TODAY", (49, 612, 1216, 685)), _node("", (0, 685, 1216, 1630), clickable=True, cls="ViewGroup"),
            _node("View From The Shard 8 Hour Events", (128, 754, 1059, 946)), _node(status, (128, 1292, 1059, 1365)),
            _node("Mon 10:45 - 19:30", (200, 1398, 706, 1474)), _node("8 hr", (866, 1398, 979, 1474))]


CANT_YET = [_node("You can't start this shift yet", (161, 1169, 1055, 1255)),
            _node("This shift can be started at 10:45 am on Monday", (83, 1281, 1133, 1429)),
            _node("OK", (308, 1450, 516, 1606), clickable=True, cls="Button"),
            _node("REQUEST HOLIDAY", (516, 1450, 1094, 1606), clickable=True, cls="Button")]


@pytest.fixture
def card_phone(intouch, service, monkeypatch):
    sim = {"screens": [], "taps": []}
    monkeypatch.setattr(intouch.time, "sleep", lambda s: None)
    monkeypatch.setattr(intouch.phone, "tap_xy", lambda x, y: sim["taps"].append((x, y)))
    monkeypatch.setattr(intouch.phone, "shell", lambda cmd, timeout=30: "")
    monkeypatch.setattr(intouch, "screen", lambda: sim["screens"].pop(0) if len(sim["screens"]) > 1 else sim["screens"][0])
    monkeypatch.setattr(intouch, "read_shift_list", lambda cfg, pages=1: (intouch._texts(sim["after"]), sim["after"]))
    return sim


def test_too_early_says_when_and_never_taps_request_holiday(intouch, card_phone):
    sim = card_phone
    sim["screens"] = [CANT_YET]
    sim["after"] = _list_screen()
    start = dt.datetime(2026, 11, 23, 10, 45)
    out, detail = intouch._start_by_card(intouch.DEFAULTS, _list_screen(), _list_screen()[6], start, False)
    assert out == "not_available" and "10:45 am" in detail
    assert sim["taps"] == [(608, 1157), (412, 1528)]          # the card, then OK -- not REQUEST HOLIDAY
    assert intouch.starts_at(detail, start) == dt.datetime(2026, 11, 23, 10, 45)


def test_already_on_site_taps_nothing(intouch, card_phone):
    out, _ = intouch._start_by_card(intouch.DEFAULTS, _list_screen("On Site"), _list_screen("On Site")[6],
                                    dt.datetime(2026, 11, 23, 10, 45), False)
    assert out == "already" and card_phone["taps"] == []


def test_waits_until_the_time_intouch_gives(intouch, service, monkeypatch):
    svc, sent = service
    shift = {"start": "2026-11-23T10:45", "end": "2026-11-23T19:30"}
    calls = []
    results = iter([("not_available", "You can't start this shift yet | This shift can be started at 10:45 am on Monday"),
                    ("booked", "card now shows: On Site")])
    monkeypatch.setattr(intouch, "book_on_once", lambda cfg, shift=None: (calls.append(1), next(results))[1])
    t = dt.datetime(2026, 11, 23, 10, 30)
    while t <= dt.datetime(2026, 11, 23, 10, 50):
        svc.handle_shift(shift, intouch.DEFAULTS, t)
        t += dt.timedelta(seconds=30)
    assert len(calls) == 2                          # 10:30 (too early), then straight at 10:45
    assert svc.state["shifts"][shift["start"]]["status"] == "booked"


def test_android_pin_prompt_is_not_the_intouch_login(intouch):
    prompt = [_node("Tap to cancel authentication", (0, 0, 1216, 300), pkg="com.android.systemui"),
              _node("InTouch", (0, 400, 1216, 480), pkg="com.android.systemui"),
              _node("", (0, 1505, 1216, 1583), cls="EditText", desc="PIN area", pkg="com.android.systemui")]
    assert intouch._is_system_auth(prompt)
    assert not intouch._is_system_auth(_list_screen())


def test_request_holiday_and_end_shift_are_blocked(intouch):
    for label in ("REQUEST HOLIDAY", "End shift", "Book off"):
        with pytest.raises(intouch.PhoneError):
            intouch.phone.check_allowed(label, force=False)


def test_duration_with_comma(intouch):
    assert intouch._duration("5 hr, 15 min").total_seconds() == 315 * 60


# ---- reading the whole Shift List (scrolling) ---------------------------------------------------
def test_scrolled_pages_join_without_doubling(intouch):
    p1 = ["TODAY", "Scheduled", "Mon 10:45 - 19:30", "8 hr", "TUESDAY 24TH NOVEMBER", "Short Term Events"]
    p2 = ["TUESDAY 24TH NOVEMBER", "Short Term Events", "Tue 14:00 - 20:00", "5 hr, 15 min",
          "TUESDAY 1ST DECEMBER", "Tue 14:00 - 20:00"]
    joined = intouch._append_page(p1, p2)
    assert joined.count("Tue 14:00 - 20:00") == 2          # two Tuesdays a week apart are both kept
    assert joined.count("TUESDAY 24TH NOVEMBER") == 1       # the overlap is not doubled
    got = intouch.parse_shifts(joined, dt.date(2026, 11, 23))
    assert [s["start"] for s in got] == ["2026-11-23T10:45", "2026-11-24T14:00", "2026-12-01T14:00"]


def test_every_shift_gets_its_own_window(intouch, service, monkeypatch):
    # Sunday: 07:00-19:00 main shift and a 19:30 short event -- each booked at its own time.
    svc, sent = service
    a = {"start": "2026-11-22T07:00", "end": "2026-11-22T19:00"}
    b = {"start": "2026-11-22T19:30", "end": "2026-11-22T20:00"}
    tried = []
    monkeypatch.setattr(intouch, "book_on_once", lambda cfg, shift=None: (tried.append((shift["start"], t.strftime("%H:%M"))), ("booked", "On Site"))[1])
    t = dt.datetime(2026, 11, 22, 6, 0)
    while t <= dt.datetime(2026, 11, 22, 20, 0):
        for s in (a, b):
            svc.handle_shift(s, intouch.DEFAULTS, t)
        t += dt.timedelta(seconds=30)
    assert tried == [("2026-11-22T07:00", "06:45"), ("2026-11-22T19:30", "19:15")]


def test_completed_section_is_not_a_future_shift(intouch):
    # Real full-list read, Mon 23 Nov: last Sunday's attended shift is listed under COMPLETED.
    texts = ["TODAY", "Scheduled", "Mon 10:45 - 19:30", "8 hr", "TUESDAY 24TH NOVEMBER", "Short Term Events",
             "Scheduled", "Tue 14:00 - 20:00", "5 hr, 15 min", "COMPLETED", "REM Shard Place - BAU",
             "Attended (Reconciled)", "Sun 07:00", "12 hr"]
    got = intouch.parse_shifts(texts, dt.date(2026, 11, 23))
    assert [s["start"] for s in got] == ["2026-11-23T10:45", "2026-11-24T14:00"]


# ---- Calendar: purple dot = shift day; tap it for the times (seen live 23 Nov) ------------------
def _week(dates, dots, selected=None):
    """A week-view calendar: day cells plus a fake RGBA screen with purple dots under ``dots``."""
    w, h = 1216, 1000
    data = bytearray(w * h * 4)
    cells = []
    for i, d in enumerate(dates):
        x1, x2, y1, y2 = i * 174, (i + 1) * 174, 731, 933
        cells.append(_node("", (x1, y1, x2, y2), clickable=True, cls="ViewGroup", desc=f"{d:%A %d %B %Y}"))
        if d in dots:
            cx = (x1 + x2) // 2
            for y in range(870, 890):
                for x in range(cx - 8, cx + 9):
                    data[(y * w + x) * 4:(y * w + x) * 4 + 3] = bytes(intouch_rgb := (91, 31, 105))
    nav = [_node("", (147, 484, 260, 588), clickable=True, desc="Go forward to the next month"),
           _node("", (1070, 491, 1184, 582), clickable=True, desc="Today")]
    return cells + nav, (w, h, bytes(data))


def test_calendar_reads_each_purple_day_with_its_date(intouch, service, monkeypatch):
    mon = dt.date(2026, 11, 23)
    wk1 = [mon + dt.timedelta(days=i) for i in range(7)]
    wk2 = [mon + dt.timedelta(days=7 + i) for i in range(7)]
    weeks = [_week(wk1, {wk1[4], wk1[6]}), _week(wk2, {wk2[5]})]
    cards = {wk1[4]: ["Scheduled", "Fri 07:00 - 19:00", "12 hr"],
             wk1[6]: ["Scheduled", "Sun 07:00 - 19:00", "12 hr", "Short Term Events", "Sun 19:30 - 20:00", "30 min"],
             wk2[5]: ["Scheduled", "Sat 07:00 - 19:00", "12 hr"]}
    state = {"week": 0, "day": None}

    def screen():
        elems, _ = weeks[min(state["week"], 1)]
        extra = [_node(t, (128, 1000 + 80 * i, 1059, 1070 + 80 * i)) for i, t in enumerate(cards.get(state["day"], []))]
        return elems + extra

    def tap(x, y):
        elems, _ = weeks[min(state["week"], 1)]
        if 484 <= y <= 588 and x < 300:
            state["week"] += 1
            return
        for e in elems:
            if e["desc"].endswith("2026") and e["bounds"][0] <= x <= e["bounds"][2] and 731 <= y <= 933:
                state["day"] = dt.datetime.strptime(e["desc"], "%A %d %B %Y").date()

    monkeypatch.setattr(intouch, "open_tab", lambda cfg, i: screen())
    monkeypatch.setattr(intouch, "screen", screen)
    monkeypatch.setattr(intouch.phone, "tap_xy", tap)
    monkeypatch.setattr(intouch.phone, "screencap_rgba", lambda: weeks[min(state["week"], 1)][1])
    monkeypatch.setattr(intouch.phone, "screen_state", lambda: {"awake": True, "locked": False})
    monkeypatch.setattr(intouch.time, "sleep", lambda s: None)
    monkeypatch.setattr(intouch.dt, "date", type("D", (dt.date,), {"today": classmethod(lambda c: mon)}))
    got = intouch.read_calendar_shifts(intouch.DEFAULTS, weeks=2)
    assert [(s["start"], s["end"]) for s in got] == [
        ("2026-11-27T07:00", "2026-11-27T19:00"), ("2026-11-29T07:00", "2026-11-29T19:00"),
        ("2026-11-29T19:30", "2026-11-29T20:00"), ("2026-12-05T07:00", "2026-12-05T19:00")]


# ---- where the service runs: never inside the USB shell (it dies when the cable is unplugged)
@pytest.mark.parametrize("cgroup,owner,ctx", [
    ("/apps/uid_10726/pid_26432", "com.termux", "app"),
    ("/apps/uid_10726/pid_21894", "com.termux.api", "other-app"),
    ("/system/uid_0/pid_1607", "", "adb"),
])
def test_run_context(intouch, monkeypatch, cgroup, owner, ctx):
    monkeypatch.setattr(intouch, "_cgroup", lambda pid="self": cgroup)
    monkeypatch.setattr(intouch, "_proc_name", lambda pid: owner)
    assert intouch.run_context() == ctx


@pytest.fixture
def launcher(intouch, service, monkeypatch):
    sim = {"popen": 0, "handoff": 0, "handoff_ok": True}
    monkeypatch.delenv("INTOUCH_IN_APP", raising=False)
    monkeypatch.setattr(intouch, "daemon_pid", lambda: None)
    monkeypatch.setattr(intouch.time, "sleep", lambda s: None)
    monkeypatch.setattr(intouch.shutil, "which", lambda name: None)

    def handoff():
        sim["handoff"] += 1
        return sim["handoff_ok"]

    def popen(*a, **k):
        sim["popen"] += 1
        return type("P", (), {"pid": 4321})()

    monkeypatch.setattr(intouch, "_start_in_termux_app", handoff)
    monkeypatch.setattr(intouch.subprocess, "Popen", popen)
    return sim


def test_start_from_usb_shell_hands_the_service_to_the_termux_app(intouch, launcher, monkeypatch):
    monkeypatch.setattr(intouch, "run_context", lambda pid="self": "adb")
    intouch.start()
    assert launcher["handoff"] == 1 and launcher["popen"] == 0


def test_start_inside_termux_launches_directly(intouch, launcher, monkeypatch):
    monkeypatch.setattr(intouch, "run_context", lambda pid="self": "app")
    intouch.start()
    assert launcher["handoff"] == 0 and launcher["popen"] == 1


def test_start_falls_back_and_warns_if_handoff_fails(intouch, launcher, monkeypatch, capsys):
    monkeypatch.setattr(intouch, "run_context", lambda pid="self": "adb")
    launcher["handoff_ok"] = False
    intouch.start()
    assert launcher["popen"] == 1
    assert "cable is unplugged" in capsys.readouterr().out


def test_handed_off_start_does_not_hand_off_again(intouch, launcher, monkeypatch):
    monkeypatch.setattr(intouch, "run_context", lambda pid="self": "unknown")
    monkeypatch.setenv("INTOUCH_IN_APP", "1")
    intouch.start()
    assert launcher["handoff"] == 0 and launcher["popen"] == 1


def test_watchdog_restart_is_audited(intouch, launcher, monkeypatch):
    monkeypatch.setattr(intouch, "run_context", lambda pid="self": "other-app")
    intouch.ensure()
    assert launcher["handoff"] == 1
    assert any(r["action"] == "service" and r["result"] == "restarted" for r in intouch.read_audit(1))


def test_watchdog_that_cannot_be_scheduled_is_audited(intouch, service, monkeypatch):
    def boom():
        raise SystemExit("termux-job-scheduler missing")
    monkeypatch.setattr(intouch, "install_watchdog", boom)
    intouch.keep_watchdog()
    assert any("watchdog" in r["detail"] for r in intouch.read_audit(1) if r["result"] == "failed")


# ---------------------------------------------------------------- 24 Dec 2026: late shifts, hard buzz, Wi-Fi debugging
def _run(svc, clock, start, until):
    clock["t"] = start
    while clock["t"] <= until:
        svc.tick(clock["t"])
        clock["t"] += dt.timedelta(seconds=30)


def _on_site_read(intouch, monkeypatch, on_for=None, card="On Site"):
    """A real schedule read while a shift that started 45 minutes ago is running (real clock, as in
    the service). With ``on_for`` the first tab is InTouch's On Site screen showing that TIME ON
    SITE -- it has no shift card, the shift comes from the Calendar. Without it the Shift List is
    shown and the shift's card carries the status line ``card``. Returns the shift's start."""
    start = (dt.datetime.now() - dt.timedelta(minutes=45)).replace(second=0, microsecond=0)
    shift = {"start": start.isoformat(timespec="minutes"),
             "end": (start + dt.timedelta(hours=12)).isoformat(timespec="minutes")}
    if on_for is not None:
        texts = ["On Site", "Short Term Events", "1 Example Street", "TIME ON SITE", on_for, "DURATION", "12 hr",
                 "CHECK CALL", "Call Sam Manager"]
    else:
        texts = ["Shift List", f"{start:%A %d %B %Y}", "Example Site 12 Hour", card, f"{start:%a %H:%M}", "12 hr"]
    monkeypatch.setattr(intouch, "read_shift_list", lambda cfg, pages=1: (texts, []))
    monkeypatch.setattr(intouch, "read_calendar_shifts", lambda cfg: [dict(shift)] if on_for is not None else [])
    monkeypatch.setattr(intouch.phone, "shell", lambda cmd, timeout=30: "")
    return start


@pytest.mark.parametrize("on_for", ["45 min", None])
def test_shift_first_seen_late_but_shown_on_site_raises_no_alarm(intouch, service, monkeypatch, on_for):
    # 1, 17 and 20 Dec 2026: a read hours after the start was the first to show the 07:00 shift, with
    # the owner already working it -- on the On Site screen ("45 min"), or as an "On Site" list card.
    svc, sent = service
    start = _on_site_read(intouch, monkeypatch, on_for)
    sched = intouch.refresh_schedule(intouch.DEFAULTS)
    shift, = [s for s in sched if s["start"] == start.isoformat(timespec="minutes")]
    assert shift["on_site_seen"]
    monkeypatch.setattr(intouch, "book_on_once", lambda cfg, shift=None: pytest.fail("its window is closed"))
    sent.clear()
    now = start + dt.timedelta(minutes=46)
    svc.handle_shift(shift, intouch.DEFAULTS, now)
    svc.handle_shift(shift, intouch.DEFAULTS, now + dt.timedelta(seconds=30))
    assert svc.state["shifts"][shift["start"]]["status"] == "already"
    assert sent == []                                                       # no "NOT booked on"
    said = [r for r in intouch.read_audit() if r["action"] == "book_on"]
    assert len(said) == 1 and said[0]["result"] == "already" and "booked on by hand" in said[0]["detail"]
    # ... and the proof survives a later read that no longer shows it
    kept, = intouch.merge_schedule([{"start": shift["start"], "end": shift["end"]}], True)
    assert kept["on_site_seen"] == shift["on_site_seen"]


@pytest.mark.parametrize("on_for,card", [("13 hr, 5 min", ""), ("soon", ""), ("-4 min", ""), (None, "Scheduled")])
def test_anything_short_of_on_site_for_this_shift_is_no_proof(intouch, service, monkeypatch, on_for, card):
    # An earlier shift never pinned out, a value that cannot be read, a shift about to start, a list
    # card still "Scheduled": none says the owner is booked on for the shift that began 45 min ago.
    svc, sent = service
    start = _on_site_read(intouch, monkeypatch, on_for, card)
    sched = intouch.refresh_schedule(intouch.DEFAULTS)
    shift, = [s for s in sched if s["start"] == start.isoformat(timespec="minutes")]
    assert "on_site_seen" not in shift
    monkeypatch.setattr(intouch, "book_on_once", lambda cfg, shift=None: pytest.fail("its window is closed"))
    sent.clear()
    svc.handle_shift(shift, intouch.DEFAULTS, start + dt.timedelta(minutes=46))
    assert svc.state["shifts"][shift["start"]]["status"] == "missed"
    assert sent == ["NOT booked on ✖"]


def test_only_the_card_that_says_on_site_is_stamped(intouch):
    a, b = intouch.parse_shifts(SUN_READ, dt.date(2026, 11, 22))           # 07:00 "On Site", 19:30 "Scheduled"
    assert a["start"] == "2026-11-22T07:00" and a.get("on_site_seen")
    assert b["start"] == "2026-11-22T19:30" and "on_site_seen" not in b
    near = ["TODAY", "Example Site", "Not On Site", "Sun 08:00 - 09:00", "On Site", "Example Site", "Scheduled",
            "Sun 10:00 - 11:00"]
    assert not any("on_site_seen" in s for s in intouch.parse_shifts(near, dt.date(2026, 11, 22)))
    assert intouch._time_on_site_in(["TIME ON SITE", "-15 min"]) == dt.timedelta(minutes=-15)


def test_on_site_screen_stamps_only_the_shift_it_is_counting_from(intouch, service, monkeypatch):
    # Two events half an hour apart; InTouch is On Site for the first. The Calendar walk takes
    # twelve minutes -- the fit is still made for the moment TIME ON SITE was read.
    svc, sent = service
    real = dt.datetime.now().replace(second=0, microsecond=0)
    first, second = real - dt.timedelta(minutes=50), real - dt.timedelta(minutes=20)
    clock = {"t": real}

    class Clock(dt.datetime):
        @classmethod
        def now(cls, tz=None):
            return clock["t"]
    monkeypatch.setattr(intouch.dt, "datetime", Clock)
    texts = ["On Site", "Short Term Events", "1 Example Street", "TIME ON SITE", "50 min", "DURATION", "30 min"]
    monkeypatch.setattr(intouch, "read_shift_list", lambda cfg, pages=1: (texts, []))

    def calendar(cfg):
        clock["t"] = real + dt.timedelta(minutes=12)
        return [{"start": x.isoformat(timespec="minutes"), "end": None} for x in (first, second)]
    monkeypatch.setattr(intouch, "read_calendar_shifts", calendar)
    monkeypatch.setattr(intouch.phone, "shell", lambda cmd, timeout=30: "")
    by_start = {s["start"]: s for s in intouch.refresh_schedule(intouch.DEFAULTS)}
    a, b = by_start[first.isoformat(timespec="minutes")], by_start[second.isoformat(timespec="minutes")]
    assert a.get("on_site_seen") and "on_site_seen" not in b
    monkeypatch.setattr(intouch, "book_on_once", lambda cfg, shift=None: pytest.fail("both windows are closed"))
    sent.clear()
    for shift in (a, b):
        svc.handle_shift(shift, intouch.DEFAULTS, real + dt.timedelta(minutes=13))
    assert svc.state["shifts"][a["start"]]["status"] == "already"
    assert svc.state["shifts"][b["start"]]["status"] == "missed" and sent == ["NOT booked on ✖"]


def test_a_calendar_card_can_carry_the_on_site_proof(intouch, service, monkeypatch):
    start = (dt.datetime.now() - dt.timedelta(minutes=45)).replace(second=0, microsecond=0)
    key = start.isoformat(timespec="minutes")
    monkeypatch.setattr(intouch, "read_shift_list",
                        lambda cfg, pages=1: (["Shift List", f"{start:%A %d %B %Y}", "Example Site", "Scheduled",
                                               f"{start:%a %H:%M}", "12 hr"], []))
    monkeypatch.setattr(intouch, "read_calendar_shifts",
                        lambda cfg: [{"start": key, "end": None, "on_site_seen": "2026-12-22T13:04"}])
    monkeypatch.setattr(intouch.phone, "shell", lambda cmd, timeout=30: "")
    shift, = [s for s in intouch.refresh_schedule(intouch.DEFAULTS) if s["start"] == key]
    assert shift["on_site_seen"] == "2026-12-22T13:04"


def test_the_proof_stays_with_its_own_shift_and_never_replaces_a_book_on(intouch, service, monkeypatch):
    svc, sent = service
    now = dt.datetime(2026, 12, 22, 13, 4)
    intouch.merge_schedule([{"start": "2026-12-22T07:00", "end": None, "on_site_seen": "2026-12-22T13:04"},
                            {"start": "2026-12-22T19:00", "end": None}], True, now=now)
    a, b = intouch.merge_schedule([{"start": "2026-12-22T07:00", "end": None},
                                   {"start": "2026-12-22T19:00", "end": None}], True, now=now)
    assert a["on_site_seen"] == "2026-12-22T13:04" and "on_site_seen" not in b
    # A stamped shift whose window is still open is booked on like any other ...
    calls = []
    monkeypatch.setattr(intouch, "book_on_once", lambda cfg, shift=None: (calls.append(1), ("no_gps", "not on site"))[1])
    early = {"start": "2026-12-22T14:00", "end": None, "on_site_seen": "2026-12-22T13:35"}
    t = dt.datetime(2026, 12, 22, 13, 40)
    while t <= dt.datetime(2026, 12, 22, 14, 16):
        svc.handle_shift(early, intouch.DEFAULTS, t)
        t += dt.timedelta(seconds=30)
    assert len(calls) > 10
    # ... and a proof older than my own failed looks at InTouch does not silence the alarm.
    assert svc.state["shifts"][early["start"]]["status"] == "missed" and sent[-1] == "NOT booked on ✖"


def test_proof_from_the_read_right_after_the_window_ends_the_retrying_notice(intouch, service, monkeypatch):
    svc, sent = service
    monkeypatch.setattr(intouch, "book_on_once", lambda cfg, shift=None: ("no_gps", "not on site"))
    shift = {"start": "2026-12-22T13:00", "end": None}
    t = dt.datetime(2026, 12, 22, 12, 45)
    while t <= dt.datetime(2026, 12, 22, 13, 15):
        svc.handle_shift(shift, intouch.DEFAULTS, t)
        t += dt.timedelta(seconds=30)
    shift["on_site_seen"] = "2026-12-22T13:16"                              # the 13:00 read, held until the close
    svc.handle_shift(shift, intouch.DEFAULTS, dt.datetime(2026, 12, 22, 13, 16, 30))
    assert svc.state["shifts"][shift["start"]]["status"] == "already"
    assert sent[-1] == "Booked on ✔" and "NOT booked on ✖" not in sent


def test_a_future_card_is_never_taken_as_on_site(intouch):
    today = dt.date(2026, 12, 22)
    texts = ["TODAY", "Example Site", "On Site", "Tue 07:00 - 19:00", "TOMORROW", "Example Site", "On Site",
             "Wed 07:00 - 19:00", "Example Site", "Scheduled", "Wed 20:00 - 23:00"]
    a, b, c = intouch.parse_shifts(texts, today)
    assert a.get("on_site_seen") and "on_site_seen" not in b and "on_site_seen" not in c


def test_shift_first_seen_late_and_not_on_site_still_alarms(intouch, service, monkeypatch):
    svc, sent = service
    monkeypatch.setattr(intouch, "book_on_once", lambda cfg, shift=None: pytest.fail("not in the window"))
    listed = {"start": "2026-12-22T07:00", "end": "2026-12-22T19:00"}       # on the Shift List, not booked on
    manual = {"start": "2026-12-22T10:00", "end": None, "source": "manual"}
    for shift in (listed, manual):
        svc.handle_shift(shift, intouch.DEFAULTS, dt.datetime(2026, 12, 22, 10, 40))
        assert svc.state["shifts"][shift["start"]]["status"] == "missed"
    assert sent == ["NOT booked on ✖", "NOT booked on ✖"]


def test_a_shift_the_morning_read_shows_inside_its_window_is_booked(intouch, reads, monkeypatch):
    svc, sent, _, _, _ = reads
    svc.startup_pending = False
    shift = {"start": "2026-12-22T07:00", "end": "2026-12-22T19:00"}
    clock = {"t": None}
    monkeypatch.setattr(intouch, "refresh_schedule",
                        lambda cfg: intouch.merge_schedule([dict(shift)], True, now=clock["t"]))
    booked = []
    monkeypatch.setattr(intouch, "book_on_once", lambda cfg, shift=None: (booked.append(clock["t"]), ("booked", "ok"))[1])
    _run(svc, clock, dt.datetime(2026, 12, 22, 7, 0), dt.datetime(2026, 12, 22, 7, 5))   # unknown until the 07:00 read
    assert len(booked) == 1 and svc.state["shifts"][shift["start"]]["status"] == "booked"
    assert "NOT booked on ✖" not in sent


def test_one_broken_schedule_entry_does_not_stop_the_others(intouch, reads, monkeypatch):
    svc, sent, _, _, _ = reads
    svc.startup_pending = False
    intouch.save_json(intouch.SCHEDULE_FILE, [{"end": None}, {"start": None}, "junk",
                                              {"start": "2026-12-22T13:20", "end": None}])
    monkeypatch.setattr(intouch, "refresh_schedule", lambda cfg: pytest.fail("no read inside a window"))
    booked = []
    monkeypatch.setattr(intouch, "book_on_once", lambda cfg, shift=None: (booked.append(shift["start"]), ("booked", "ok"))[1])
    svc.tick(dt.datetime(2026, 12, 22, 13, 10))
    assert booked == ["2026-12-22T13:20"]


def test_old_schedule_entries_are_left_alone_when_no_read_has_worked_for_days(intouch, reads, monkeypatch):
    svc, sent, _, _, _ = reads
    svc.startup_pending = False
    intouch.save_json(intouch.SCHEDULE_FILE, [{"start": "2026-12-19T07:00", "end": "2026-12-19T19:00"}])
    svc.state["shifts"]["2026-12-19T07:00"] = {"status": "booked", "attempts": 1}
    monkeypatch.setattr(intouch, "ensure_awake_unlocked", lambda: "locked")   # every read is postponed
    clock = {"t": None}
    _run(svc, clock, dt.datetime(2026, 12, 22, 6, 55), dt.datetime(2026, 12, 22, 7, 10))
    assert svc.state["shifts"] == {} and sent == []
    assert [r for r in intouch.read_audit() if r["action"] == "book_on"] == []


def test_hard_buzz_when_the_phone_needs_the_owner(intouch, service, monkeypatch):
    svc, sent = service
    buzzed = []
    monkeypatch.setattr(intouch, "buzz_hard", lambda cfg: buzzed.append(1))
    monkeypatch.setattr(intouch, "book_on_once", lambda cfg, shift=None: ("locked", "phone is locked"))
    shift = {"start": "2026-12-19T10:30", "end": None}
    t = dt.datetime(2026, 12, 19, 10, 15)
    while t <= dt.datetime(2026, 12, 19, 10, 44):
        svc.handle_shift(shift, intouch.DEFAULTS, t)
        t += dt.timedelta(seconds=20)
    assert sent.count("Unlock your phone") == len(buzzed) == 5              # with every alert, 6 min apart
    buzzed.clear()
    gps = {"start": "2026-12-23T07:00", "end": None}
    monkeypatch.setattr(intouch, "book_on_once", lambda cfg, shift=None: ("no_gps", "not on site"))
    svc.handle_shift(gps, intouch.DEFAULTS, dt.datetime(2026, 12, 23, 6, 46))
    assert buzzed == []                                                     # nothing the owner can do faster


def test_link_down_is_said_once_with_a_buzz_even_after_another_error(intouch, service, monkeypatch):
    svc, sent = service
    buzzed = []
    monkeypatch.setattr(intouch, "buzz_hard", lambda cfg: buzzed.append(1))
    link = {"up": True}
    monkeypatch.setattr(svc, "link", lambda cfg, force=False: link["up"])
    monkeypatch.setattr(intouch, "book_on_once", lambda cfg, shift=None: ("error", "adb timed out: shell dumpsys window"))
    shift = {"start": "2026-12-22T07:00", "end": None}
    t = dt.datetime(2026, 12, 22, 6, 45)
    svc.handle_shift(shift, intouch.DEFAULTS, t)                            # the link dies during attempt 1
    assert sent.count("Auto book-on problem") == 1 and buzzed == []
    link["up"] = False
    while t <= dt.datetime(2026, 12, 22, 7, 14):
        t += dt.timedelta(seconds=30)
        svc.handle_shift(shift, intouch.DEFAULTS, t)
    assert sent.count("Auto book-on problem") == 2 and buzzed == [1]        # told to book on by hand, once


def test_losing_the_link_during_the_unlock_check_is_not_a_locked_phone(intouch, service, monkeypatch):
    svc, sent = service
    buzzed = []
    monkeypatch.setattr(intouch, "buzz_hard", lambda cfg: buzzed.append(1))
    monkeypatch.setattr(intouch, "_stop_ghost", lambda: None)
    monkeypatch.setattr(intouch, "relock_if_we_unlocked", lambda: None)
    monkeypatch.setattr(intouch, "log", lambda msg: None)
    monkeypatch.setattr(intouch.time, "sleep", lambda s: None)
    monkeypatch.setattr(intouch, "_note_unlock_failure", lambda why: None)
    monkeypatch.setattr(intouch.phone, "connect", lambda: None)

    def dropped():
        raise intouch.PhoneError("adb timed out: shell dumpsys window")
    monkeypatch.setattr(intouch, "_ensure_awake_unlocked_once", dropped)
    assert intouch.ensure_awake_unlocked() == "no_link"
    shift = {"start": "2026-12-22T07:00", "end": None}
    t = dt.datetime(2026, 12, 22, 6, 45)
    for _ in range(3):                                                      # 06:45 .. 06:46 (a fourth is escalated)
        svc.handle_shift(shift, intouch.DEFAULTS, t)
        t += dt.timedelta(seconds=30)
    st = svc.state["shifts"][shift["start"]]
    assert st["last_outcome"] == "no_link" and st["attempts"] == 0          # looked again every tick, not counted
    assert sent == ["InTouch book-on window open"] and buzzed == []         # nobody is told to unlock anything


def test_a_window_of_lost_link_checks_is_not_silent(intouch, service, monkeypatch):
    # `adb devices` still lists the phone but every shell call fails: link() says True, each unlock
    # check says "no_link". After a few of those the owner is told, once, to book on by hand.
    svc, sent = service
    buzzed = []
    monkeypatch.setattr(intouch, "buzz_hard", lambda cfg: buzzed.append(1))
    monkeypatch.setattr(intouch, "book_on_once", lambda cfg, shift=None: ("no_link", "lost the link to the phone"))
    shift = {"start": "2026-12-22T07:00", "end": None}
    t = dt.datetime(2026, 12, 22, 6, 45)
    said_at = None
    while t <= dt.datetime(2026, 12, 22, 7, 16):
        svc.handle_shift(shift, intouch.DEFAULTS, t)
        if said_at is None and "Auto book-on problem" in sent:
            said_at = t
        t += dt.timedelta(seconds=30)
    assert said_at == dt.datetime(2026, 12, 22, 6, 46, 30)                  # the fourth check in a row
    assert sent.count("Auto book-on problem") == 1 and buzzed == [1]
    assert sent[-1] == "NOT booked on ✖"

    other = {"start": "2026-12-22T19:00", "end": None}                      # link trouble, then a different error
    results = iter([("no_link", "lost the link")] * 4 + [("failed", "InTouch said: no")] * 40)
    monkeypatch.setattr(intouch, "book_on_once", lambda cfg, shift=None: next(results))
    sent.clear()
    t = dt.datetime(2026, 12, 22, 18, 45)
    while t <= dt.datetime(2026, 12, 22, 19, 0):
        svc.handle_shift(other, intouch.DEFAULTS, t)
        t += dt.timedelta(seconds=30)
    assert sent.count("Auto book-on problem") == 2                          # both are said, each once

    one_off = {"start": "2026-12-23T07:00", "end": None}                    # a single dropped check: silence
    results = iter([("no_link", "lost the link")] * 3 + [("booked", "ok")])
    monkeypatch.setattr(intouch, "book_on_once", lambda cfg, shift=None: next(results))
    sent.clear(), buzzed.clear()
    t = dt.datetime(2026, 12, 23, 6, 45)
    for _ in range(6):
        svc.handle_shift(one_off, intouch.DEFAULTS, t)
        t += dt.timedelta(seconds=30)
    assert sent == ["InTouch book-on window open", "Booked on ✔"] and buzzed == []


def test_the_buzz_switch_is_a_known_setting(intouch, service, capsys):
    assert intouch.DEFAULTS["buzz_when_stuck"] is True
    assert intouch.main(["config", "buzz_when_stuck", "false"]) == 0
    assert intouch.config()["buzz_when_stuck"] is False


def test_buzz_hard_never_waits_never_raises_and_can_be_switched_off(intouch, monkeypatch):
    started = []
    monkeypatch.setattr(intouch.shutil, "which", lambda name: "/bin/" + name)
    monkeypatch.setattr(intouch.time, "sleep", lambda s: pytest.fail("the service must not wait for the buzz"))
    monkeypatch.setattr(intouch.subprocess, "run", lambda *a, **k: pytest.fail("the service must not wait for the buzz"))
    monkeypatch.setattr(intouch.subprocess, "Popen", lambda cmd, **k: started.append((cmd, k)))
    intouch.buzz_hard({"buzz_when_stuck": False})
    assert started == []
    intouch.buzz_hard({})
    (cmd, kw), = started
    assert cmd[:2] == ["sh", "-c"] and cmd[2].count("timeout 8 termux-vibrate -f -d 900") == 3
    assert kw["start_new_session"] and kw["stdin"] == intouch.subprocess.DEVNULL

    def boom(cmd, **k):
        raise OSError("no sh")
    monkeypatch.setattr(intouch.subprocess, "Popen", boom)
    monkeypatch.setattr(intouch, "log", lambda msg: (_ for _ in ()).throw(RuntimeError("log is broken too")))
    intouch.buzz_hard({})                                                   # must not stop a book-on


class _Done:
    def __init__(self, out="", err="", code=0):
        self.stdout, self.stderr, self.returncode = out, err, code


@pytest.fixture
def wifi_debug(intouch, monkeypatch):
    clock = {"t": 1_000_000.0}
    world = {"logs": [], "cmds": []}
    monkeypatch.setattr(intouch.time, "time", lambda: clock["t"])
    monkeypatch.setattr(intouch.time, "sleep", lambda s: None)
    monkeypatch.setattr(intouch, "log", lambda msg: world["logs"].append(msg))
    monkeypatch.setattr(intouch, "_WIFI_DEBUG", {"at": 0.0, "gap": 900.0, "said": ""})
    monkeypatch.setattr(intouch, "_open_local_ports", lambda lo, hi, skip=frozenset(): [])
    monkeypatch.setattr(intouch.phone, "connect", lambda: (_ for _ in ()).throw(intouch.PhoneError("refused")))
    return clock, world


@pytest.mark.parametrize("refusal", ["security", "missing"])
def test_wireless_debugging_refused_by_android_is_said_once_and_left_alone(intouch, wifi_debug, monkeypatch, refusal):
    # What Android 16's source says an app gets from `settings --user 0 ...` (not yet seen on the phone).
    clock, world = wifi_debug

    def run(cmd, **k):
        world["cmds"].append(cmd)
        if refusal == "missing":
            raise FileNotFoundError("settings")
        return _Done(err="Exception occurred while executing '--user':\njava.lang.SecurityException: You either "
                         "need MANAGE_USERS, CREATE_USERS, or QUERY_USERS permission to: query user", code=255)
    monkeypatch.setattr(intouch.subprocess, "run", run)
    for _ in range(48):                                                       # twelve hours with the link down
        assert intouch.reconnect_adb() is False
        clock["t"] += 900
    assert len(world["cmds"]) == 2 and all("get" in c for c in world["cmds"])   # asked every 6 h, never "put"
    assert len(world["logs"]) == 1 and "has to be switched on by hand" in world["logs"][0]


def test_wireless_debugging_is_switched_on_once_the_phone_is_on_approved_wifi(intouch, wifi_debug, monkeypatch):
    clock, world = wifi_debug
    phone_ = {"wifi": False, "value": "0", "puts": []}

    def run(cmd, **k):
        if "get" in cmd:
            return _Done(out=phone_["value"] + "\n")
        phone_["puts"].append(clock["t"])
        if phone_["wifi"]:
            phone_["value"] = "1"                                             # away from home Android flips it back
        return _Done()
    monkeypatch.setattr(intouch.subprocess, "run", run)
    start = clock["t"]
    for _ in range(4 * 60 * 2):                                               # four hours away, a try every 30 s
        intouch.reconnect_adb()
        clock["t"] += 30
    gaps = [round((b - a) / 60) for a, b in zip([start] + phone_["puts"], phone_["puts"])]
    assert gaps[:4] == [0, 30, 60, 60] and set(gaps[4:]) == {60}              # after 30 min, then hourly
    assert sum("straight off again" in m for m in world["logs"]) == 1        # said once
    phone_["wifi"] = True
    clock["t"] += 3600
    intouch.reconnect_adb()
    assert phone_["value"] == "1" and world["logs"][-1] == "switched Wireless debugging back on"
    n = len(phone_["puts"])
    clock["t"] += 7200
    intouch.reconnect_adb()
    assert len(phone_["puts"]) == n                                           # already on: left alone
