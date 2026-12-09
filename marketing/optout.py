"""SMS opt-out list — the one place every outbound text is checked against.

Why this exists (9 Dec 2026): a patient replied STOP to the two-way campaign
number on 25 Nov. Twilio's own STOP handling only blocks THAT sender number, so
the lifecycle "it's been a while" text (alphanumeric "ElitePhysio" sender) went
to them anyway on 8 Dec. Nothing in the send path knew about the STOP: the
server only unticked Cliniko for patients on the Omagh reply index, and the
marketing poller trusts the Cliniko flag alone.

Rule now: a number that has replied STOP (to Twilio OR Cliniko) with no START
since receives NO bot text from any sender until it replies START.

Storage: append-only "SMS Opt-outs" tab on the NPS & Marketing sheet
  A Phone (last 10)  B Event (stop/start)  C At  D Source  E Patient ID
A number is blocked when its LAST row is "stop".

Fail-closed: if the list can't be read, sends are refused (and Martin is DM'd
once an hour) rather than risk texting someone who opted out. Callers with a
second line of defence (speed-to-lead: Twilio blocks the same sender number)
can pass fail_closed=False.
"""

import re
import time
from datetime import datetime, timezone

import config

TAB = "SMS Opt-outs"
HEADERS = ["Phone (last 10)", "Event", "At", "Source", "Patient ID"]
_TTL = 120            # seconds a read is trusted inside a long-lived process
_cache = {"at": 0.0, "state": None}
_last_alert = [0.0]


def norm(phone) -> str:
    d = re.sub(r"\D", "", str(phone or ""))
    return d[-10:] if len(d) >= 10 else ""


# ---------------------------------------------------------------------------
# storage
# ---------------------------------------------------------------------------
def _ws():
    from marketing.sheets import marketing_sheet
    ss = marketing_sheet()
    try:
        return ss.worksheet(TAB)
    except Exception as e:      # tab missing -> create it; anything else re-raises
        if "WorksheetNotFound" not in type(e).__name__:
            raise
        ws = ss.add_worksheet(title=TAB, rows=2000, cols=len(HEADERS))
        ws.append_row(HEADERS, value_input_option="RAW")
        return ws


def _read_state():
    """{phone10: 'stop'|'start'} from the tab, or None if unreadable."""
    import sheets_retry
    try:
        rows = sheets_retry.gs_retry(lambda: _ws().get_all_values(),
                                     "read SMS Opt-outs", prefix="  optout ")
    except Exception as e:
        print(f"  WARN: SMS opt-out list unreadable: {e}")
        return None
    state = {}
    for r in rows[1:]:
        if len(r) >= 2 and r[0]:
            p = norm(r[0])
            if p:
                state[p] = r[1].strip().lower()
    return state


def state(force=False):
    """Cached opt-out state, or None if it could not be read."""
    now = time.monotonic()
    if force or _cache["state"] is None or now - _cache["at"] > _TTL:
        s = _read_state()
        if s is None:
            return _cache["state"]          # stale copy beats nothing; None if never read
        _cache["state"], _cache["at"] = s, now
    return _cache["state"]


def set_state_for_tests(blocked_phones):
    """Tests: replace the list with a fixed set and never touch Sheets."""
    _cache["state"] = {norm(p): "stop" for p in blocked_phones}
    _cache["at"] = float("inf")


def _alert_unreadable():
    if time.time() - _last_alert[0] < 3600:
        return
    _last_alert[0] = time.time()
    try:
        import slack_notifier
        slack_notifier._send_dm(
            config.CEO_SLACK_EMAIL,
            ":rotating_light: *SMS opt-out list unreadable* — bot texts are being "
            "HELD (not sent) until it can be read, so nobody who opted out is texted. "
            "Usually a Sheets quota blip; check the Render logs if it persists.",
            target_label="opt-out list alert")
    except Exception as e:
        print(f"  WARN opt-out alert failed: {e}")


# ---------------------------------------------------------------------------
# the gate
# ---------------------------------------------------------------------------
def check(phone, fail_closed=True):
    """(blocked: bool, reason: str). Call with the REAL recipient number."""
    p = norm(phone)
    if not p:
        return False, ""
    s = state()
    if s is None:
        if fail_closed:
            _alert_unreadable()
            return True, "opt-out list unreadable - held"
        return False, ""
    if s.get(p) == "stop":
        return True, "recipient replied STOP (opt-out list)"
    return False, ""


# ---------------------------------------------------------------------------
# writes
# ---------------------------------------------------------------------------
def record(phone, event, source, pid="", at=None):
    """Append a stop/start row if it changes that number's state. True if written."""
    p = norm(phone)
    if not p or event not in ("stop", "start"):
        return False
    s = state(force=True)
    cur = (s or {}).get(p)
    if cur == event or (cur is None and event == "start"):
        return False
    import sheets_retry
    stamp = (at or datetime.now(timezone.utc)).strftime("%Y-%m-%d %H:%M:%S")
    sheets_retry.gs_retry(
        lambda: _ws().append_row([p, event, stamp, source, "'" + str(pid) if pid else ""],
                                 value_input_option="USER_ENTERED"),
        "append SMS opt-out", prefix="  optout ")
    if _cache["state"] is not None:
        _cache["state"][p] = event
    return True


def sync(events, source):
    """Fold STOP/START events (dicts: t, phone, kind) into the list.

    Only each number's LATEST event matters, so an old STOP followed by a START
    never re-blocks. Idempotent. Returns how many rows were added."""
    latest = {}
    for e in events:
        p = norm(e.get("phone"))
        if p and (p not in latest or e["t"] > latest[p]["t"]):
            latest[p] = e
    s = state(force=True)
    if s is None:
        raise RuntimeError("opt-out list unreadable - sync skipped")
    todo = [(p, e) for p, e in latest.items()
            if s.get(p) != e["kind"] and not (s.get(p) is None and e["kind"] == "start")]
    if not todo:
        return 0
    import sheets_retry
    stamp = lambda t: t.strftime("%Y-%m-%d %H:%M:%S")      # noqa: E731
    rows = [[p, e["kind"], stamp(e["t"]), source, ""] for p, e in sorted(todo, key=lambda x: x[1]["t"])]
    sheets_retry.gs_retry(lambda: _ws().append_rows(rows, value_input_option="USER_ENTERED"),
                          "sync SMS opt-outs", prefix="  optout ")
    _cache["state"] = None
    return len(rows)
