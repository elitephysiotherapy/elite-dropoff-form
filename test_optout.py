"""SMS opt-out guard (9 Dec 2026). Plain-script test: python test_optout.py"""
import os
import sys
from datetime import datetime, timedelta, timezone
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
os.environ.setdefault("TWILIO_ACCOUNT_SID", "ACtest")
os.environ.setdefault("TWILIO_AUTH_TOKEN", "tok")

import config  # noqa: E402
from marketing import optout, twilio_client, poller  # noqa: E402

fails = 0


def check(label, cond):
    global fails
    print(("PASS  " if cond else "FAIL  ") + label)
    fails += 0 if cond else 1


posted = []


class _R:
    status_code = 201
    def json(self): return {"sid": "SMx"}


def _post(url, data=None, **kw):
    posted.append(data)
    return _R()


STOPPED = "+447700900555"
OTHER = "07700900123"
optout.set_state_for_tests([STOPPED])

with mock.patch("marketing.twilio_client.requests.post", _post):
    # the 8 Dec bug: alphanumeric sender, number STOPped the two-way number
    ok, info = twilio_client.send_sms(to="07700900555", body="it's been a while", safe_mode=False)
    check("opted-out number refused (alphanumeric sender)", not ok and "blocked" in info and not posted)
    ok, info = twilio_client.send_sms(to=STOPPED, body="x", sender=config.SMS_SENDER_NUMBER, safe_mode=False)
    check("opted-out number refused (two-way sender, +44 form)", not ok and not posted)
    ok, info = twilio_client.send_sms(to="00447700900555", body="x", safe_mode=False)
    check("opted-out number refused (0044 form)", not ok and not posted)
    ok, _ = twilio_client.send_sms(to=OTHER, body="hi", safe_mode=False)
    check("other numbers still send", ok and len(posted) == 1)
    posted.clear()
    ok, _ = twilio_client.send_sms(to=STOPPED, body="hi", safe_mode=True)
    check("opted-out number refused even in safe mode (no test reroute)", not ok and not posted)
    ok, _ = twilio_client.send_sms(to=config.MARKETING_TEST_PHONE, body="hi", safe_mode=False)
    check("Martin's test phone is never blocked", ok)

# fail-closed when the list cannot be read
optout._cache["state"], optout._cache["at"] = None, 0.0
with mock.patch.object(optout, "_read_state", lambda: None), \
        mock.patch.object(optout, "_alert_unreadable", lambda: None), \
        mock.patch("marketing.twilio_client.requests.post", _post):
    posted.clear()
    ok, info = twilio_client.send_sms(to=OTHER, body="hi", safe_mode=False)
    check("unreadable list -> send held (fail closed)", not ok and "held" in info and not posted)
    check("fail_closed=False lets the caller carry on", optout.check(OTHER, fail_closed=False) == (False, ""))

# sync: latest event wins, START lifts, idempotent
optout._cache["state"], optout._cache["at"] = {}, float("inf")
added = []
class _WS:
    def append_rows(self, rows, **kw): added.extend(rows)
now = datetime.now(timezone.utc)
ev = [dict(t=now - timedelta(days=3), phone="07700900001", kind="stop"),
      dict(t=now - timedelta(days=1), phone="07700900001", kind="start"),     # re-subscribed
      dict(t=now - timedelta(days=2), phone="07700900002", kind="stop"),
      dict(t=now - timedelta(days=2), phone="07700900003", kind="start")]     # never stopped
with mock.patch.object(optout, "_ws", lambda: _WS()), mock.patch("sheets_retry.gs_retry", lambda f, *a, **k: f()):
    n = optout.sync(ev, "test")
check("sync adds only the number whose latest event is STOP", n == 1 and added[0][0] == "7700900002")
optout._cache["state"] = {"7700900002": "stop"}
with mock.patch.object(optout, "_ws", lambda: _WS()), mock.patch("sheets_retry.gs_retry", lambda f, *a, **k: f()):
    check("sync is idempotent", optout.sync(ev, "test") == 0)

# repeat-send fix: keep-in-touch flows are once per patient, whatever the anchor
check("keep_in_touch_180 limited per patient", "keep_in_touch_180" in poller.PER_PATIENT_FLOWS
      and poller.PER_PATIENT_FLOW_WINDOWS["keep_in_touch_180"] >= 120)
check("90 / 12-month flows limited too", {"keep_in_touch_90", "reactivation_12mo"} <= poller.PER_PATIENT_FLOWS)

# server keyword handling (wider than Twilio's)
try:
    import server
    k = server._optout_kind
    check("STOP / stop. / Unsubscribe -> stop", all(k(x) == "stop" for x in ("STOP", "stop.", "Unsubscribe")))
    check("remove / opt-out / 'stop please' -> stop", all(k(x) == "stop" for x in ("remove", "opt-out", "stop please")))
    check("'please take me off your list' -> stop", k("please take me off your list") == "stop")
    check("START / unstop -> start", k("START") == "start" and k("unstop") == "start")
    check("ordinary reply -> none", k("Can I book Thursday?") is None)
except Exception as e:  # server needs Slack/Sheets env to import
    print(f"SKIP  server keyword tests ({type(e).__name__}: {e})")

print("\nALL PASS" if not fails else f"\n{fails} FAILED")
sys.exit(1 if fails else 0)
