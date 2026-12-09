"""Phase 4 — Flask app handling Slack interactive button clicks.

Hosted on Render. Slack POSTs button clicks to /slack/interactive.

Flow:
  - Physio clicks [Clinical] / [Non-clinical] on a patient block in their DM
  - Slack POSTs payload → this server
  - We verify signature, decode action_id (format: "<kind>:<appt_id>:<choice>")
  - Update the Google Sheet (clinical_non_clinical, next_step_physio columns)
  - If non-clinical: also DM reception
  - Return updated message blocks so the physio's DM reflects the new state
"""

import os
import json
import hmac
import hashlib
import base64
import time
import threading
from datetime import datetime
from urllib.parse import urlencode

import requests as http
from flask import Flask, request, jsonify, make_response
import gspread
from google.oauth2.service_account import Credentials
from slack_sdk import WebClient
from slack_sdk.errors import SlackApiError

# Import the project modules here, on the main thread, before any background
# thread starts. They used to be imported lazily inside worker threads; after the
# 22 Oct 2026 restart every Tally webhook thread got a half-imported `config`
# ("partially initialized module") and NPS responses were silently dropped
# until 2 Nov.
import config  # noqa: E402,F401
from marketing import detractor  # noqa: E402,F401

app = Flask(__name__)

# ---------------- Configuration ----------------
SLACK_SIGNING_SECRET = os.environ.get("SLACK_SIGNING_SECRET", "")
SLACK_BOT_TOKEN = os.environ.get("SLACK_BOT_TOKEN", "")
SPREADSHEET_ID = os.environ.get("SPREADSHEET_ID",
                                "1RC7QkHGAa8dH5ShmwbFyswdrmMOo6HTgkcKZEvqoZbI")
SERVICE_ACCOUNT_JSON = os.environ.get("SERVICE_ACCOUNT_JSON", "")
RECEPTION_EMAILS = os.environ.get(
    "RECEPTION_NOTIFY_EMAILS",
    "reception@elitephysiocookstown.co.uk,sinead@elitephysiocookstown.co.uk",
).split(",")
TRICKY_PATIENT_URL = (
    "https://app.thegotoclinichub.com/tools/the-difficult-patient-problem-solver.php"
)
TALLY_SIGNING_SECRET = os.environ.get("TALLY_SIGNING_SECRET", "")

# Column positions in W/C tabs are resolved from the header row at runtime by
# wc_cols() rather than hardcoded, so inserting or moving a column can't
# silently misdirect a write. These are last-resort fallbacks only, used if a
# header is missing; they describe the layout as of 2026-09-20.
COL_FALLBACK = {
    "Patient Name": 3,               # C
    "Physio": 4,                     # D
    "Body Area": 11,                 # K
    "Clinical / Non-Clinical": 12,   # L
    "Next Step (Physio)": 13,        # M
    "Reactivation Status": 14,       # N
    "appointment_id": 20,            # T (Next Action Step added at Q 2026-11-21)
}

# ---------------- Lazy-init clients ----------------
_sheets_client = None
_slack_client = None


def get_sheet():
    global _sheets_client
    if _sheets_client is None:
        if not SERVICE_ACCOUNT_JSON:
            raise RuntimeError("SERVICE_ACCOUNT_JSON env var not set")
        creds_dict = json.loads(SERVICE_ACCOUNT_JSON)
        creds = Credentials.from_service_account_info(
            creds_dict, scopes=["https://www.googleapis.com/auth/spreadsheets"]
        )
        client = gspread.authorize(creds)
        _sheets_client = client.open_by_key(SPREADSHEET_ID)
    return _sheets_client


def get_slack():
    global _slack_client
    if _slack_client is None:
        _slack_client = WebClient(token=SLACK_BOT_TOKEN)
    return _slack_client


# ---------------- Slack signature verification ----------------
def verify_slack_request():
    ts = request.headers.get("X-Slack-Request-Timestamp", "0")
    try:
        if abs(time.time() - int(ts)) > 60 * 5:
            return False
    except ValueError:
        return False
    body = request.get_data()
    base = f"v0:{ts}:".encode() + body
    my_sig = "v0=" + hmac.new(
        SLACK_SIGNING_SECRET.encode(), base, hashlib.sha256
    ).hexdigest()
    their_sig = request.headers.get("X-Slack-Signature", "")
    return hmac.compare_digest(my_sig, their_sig)


# ---------------- Sheet helpers ----------------
# The Google Sheets read quota (60 read requests/min) is shared with every
# Elite cron job on the same service account, so each button click must use
# as few read calls as possible — and tolerate the quota being momentarily
# exhausted by a sibling job.

_wc_tabs_cache = {"at": 0.0, "tabs": None}
_WC_TABS_TTL = 600  # seconds


def get_wc_tabs(sh):
    """W/C worksheets, newest week first, cached briefly so click bursts
    don't re-fetch sheet metadata every time."""
    now = time.monotonic()
    if _wc_tabs_cache["tabs"] is None or now - _wc_tabs_cache["at"] > _WC_TABS_TTL:
        tabs = [ws for ws in sh.worksheets() if ws.title.startswith("W/C ")]

        def tab_date(ws):
            try:
                return datetime.strptime(ws.title[4:].strip(), "%d %b %Y")
            except ValueError:
                return datetime.min

        tabs.sort(key=tab_date, reverse=True)
        _wc_tabs_cache.update(at=now, tabs=tabs)
    return _wc_tabs_cache["tabs"]


_cols_cache = {"at": 0.0, "cols": None}
_COLS_TTL = 600  # seconds


def wc_cols(sh):
    """1-indexed column numbers on the W/C tabs, read from the header row.

    Cached like get_wc_tabs. Falls back to COL_FALLBACK for any header it
    can't find, and says so in the log rather than writing to a guessed
    column."""
    now = time.monotonic()
    if _cols_cache["cols"] is None or now - _cols_cache["at"] > _COLS_TTL:
        cols = dict(COL_FALLBACK)
        tabs = get_wc_tabs(sh)
        if tabs:
            header = {h.strip(): i
                      for i, h in enumerate(tabs[0].row_values(1), 1) if h.strip()}
            for label in COL_FALLBACK:
                if label in header:
                    cols[label] = header[label]
                else:
                    print(f"WARN column '{label}' not in {tabs[0].title} header "
                          f"— falling back to column {cols[label]}")
        _cols_cache.update(at=now, cols=cols)
    return _cols_cache["cols"]


def find_row_by_appt_id(sh, appt_id):
    """Locate W/C tab and 1-indexed row containing this appointment_id.

    Reads the appointment_id column of ALL W/C tabs in a single batched API
    call (vs one call per tab, which blew the per-minute read quota once the
    sheet accumulated weeks of tabs)."""
    appt_id_str = str(appt_id)
    tabs = get_wc_tabs(sh)
    if not tabs:
        return None, None
    col = gspread.utils.rowcol_to_a1(
        1, wc_cols(sh)["appointment_id"]).rstrip("0123456789")
    ranges = [f"'{ws.title}'!{col}:{col}" for ws in tabs]
    resp = sh.values_batch_get(ranges)
    for ws, vrange in zip(tabs, resp.get("valueRanges", [])):
        for idx, rowvals in enumerate(vrange.get("values", []), 1):
            if rowvals and rowvals[0] == appt_id_str:
                return ws, idx
    return None, None


def sheets_retry(fn, attempts=5):
    """Run fn, waiting out Sheets per-minute quota errors (429). Slack's
    response_url stays valid ~30 min, so a delayed update beats the silent
    failure that had physios clicking buttons 5-6 times."""
    delay = 10
    for attempt in range(attempts):
        try:
            return fn()
        except gspread.exceptions.APIError as exc:
            if "429" not in str(exc) or attempt == attempts - 1:
                raise
            print(f"Sheets quota hit — retrying in {delay}s")
            time.sleep(delay)
            delay = min(delay * 2, 60)


def update_classification(appt_id, clinical=None, next_step=None, reactivation_status=None):
    sh = get_sheet()
    ws, row = find_row_by_appt_id(sh, appt_id)
    if not ws:
        return None
    cols = wc_cols(sh)
    updates = []
    if clinical is not None:
        updates.append({"range": gspread.utils.rowcol_to_a1(row, cols["Clinical / Non-Clinical"]),
                        "values": [[clinical]]})
    if next_step is not None:
        updates.append({"range": gspread.utils.rowcol_to_a1(row, cols["Next Step (Physio)"]),
                        "values": [[next_step]]})
    if reactivation_status is not None:
        updates.append({"range": gspread.utils.rowcol_to_a1(row, cols["Reactivation Status"]),
                        "values": [[reactivation_status]]})
    if updates:
        ws.batch_update(updates, value_input_option="RAW")
    values = ws.row_values(row)
    return {
        "tab": ws.title,
        "row": row,
        "patient": values[cols["Patient Name"] - 1] if len(values) >= cols["Patient Name"] else "?",
        "physio": values[cols["Physio"] - 1] if len(values) >= cols["Physio"] else "?",
        "body_area": values[cols["Body Area"] - 1] if len(values) >= cols["Body Area"] else "?",
    }


def notify_reception(ctx, decision="reactivate"):
    """DM reception + Sinéad Rocks with the physio's decision on a non-clinical drop-off."""
    if decision == "reactivate":
        text = (f"🟢 *{ctx['physio']}* marked *{ctx['patient']}* ({ctx['body_area']}) "
                f"as *non-clinical* → please reactivate")
    elif decision == "not_appropriate":
        text = (f"⚠️ *{ctx['physio']}* marked *{ctx['patient']}* ({ctx['body_area']}) "
                f"as *non-clinical / not appropriate for physio* — "
                f"no reactivation call needed")
    else:
        return
    slack = get_slack()
    for email in RECEPTION_EMAILS:
        email = email.strip()
        if not email:
            continue
        try:
            u = slack.users_lookupByEmail(email=email)
            uid = u["user"]["id"]
            slack.chat_postMessage(channel=uid, text=text, unfurl_links=False)
        except SlackApiError as e:
            print(f"  reception DM failed for {email}: {e.response.get('error')}")


# ---------------- Block builders ----------------
def actions_block_initial(appt_id):
    return {
        "type": "actions",
        "block_id": f"actions_{appt_id}",
        "elements": [
            {"type": "button",
             "text": {"type": "plain_text", "text": "✅ Clinical"},
             "style": "primary",
             "action_id": f"classify:{appt_id}:clinical"},
            {"type": "button",
             "text": {"type": "plain_text", "text": "❌ Non-clinical"},
             "action_id": f"classify:{appt_id}:non_clinical"},
        ],
    }


def actions_block_next_step(appt_id):
    return {
        "type": "actions",
        "block_id": f"actions_{appt_id}",
        "elements": [
            {"type": "button",
             "text": {"type": "plain_text", "text": "📞 I'll contact directly"},
             "action_id": f"next_step:{appt_id}:contact"},
            {"type": "button",
             "text": {"type": "plain_text", "text": "🔗 Tricky Patient Form"},
             "action_id": f"next_step:{appt_id}:tricky",
             "url": TRICKY_PATIENT_URL},
        ],
    }


def actions_block_non_clinical_next_step(appt_id):
    """Second-stage buttons after Non-clinical is clicked."""
    return {
        "type": "actions",
        "block_id": f"actions_{appt_id}",
        "elements": [
            {"type": "button",
             "text": {"type": "plain_text", "text": "📞 Reactivate"},
             "style": "primary",
             "action_id": f"non_clinical_next:{appt_id}:reactivate"},
            {"type": "button",
             "text": {"type": "plain_text", "text": "⚠️ Not Appropriate for Physio"},
             "action_id": f"non_clinical_next:{appt_id}:not_appropriate"},
        ],
    }


def context_block_done(appt_id, summary_md):
    return {
        "type": "context",
        "block_id": f"actions_{appt_id}",
        "elements": [{"type": "mrkdwn", "text": summary_md}],
    }


def context_block_saving(appt_id):
    return {
        "type": "context",
        "block_id": f"actions_{appt_id}",
        "elements": [{"type": "mrkdwn", "text": "⏳ Saving…"}],
    }


def replace_actions_block(blocks, appt_id, new_block):
    target = f"actions_{appt_id}"
    return [new_block if b.get("block_id") == target else b for b in blocks]


# ---------------- Routes ----------------
@app.route("/", methods=["GET"])
def index():
    return "Elite Drop-off Form — POST Slack interactions to /slack/interactive", 200


@app.route("/health", methods=["GET"])
def health():
    # commit is Render's RENDER_GIT_COMMIT — lets a deploy be confirmed live
    # rather than assumed (a stale build silently serving old column positions
    # is exactly the failure this endpoint should make visible).
    return jsonify({"ok": True,
                    "commit": (os.environ.get("RENDER_GIT_COMMIT") or "local")[:7]})


# Appointment ids with a save currently in flight — repeat clicks on the same
# patient are ignored until the first save resolves (prevents e.g. "Reactivate"
# and "Not Appropriate" both landing for one patient during a quota stall).
_inflight = set()
_inflight_lock = threading.Lock()


def _process_action_async(action_id, response_url, original_blocks, fallback_text):
    """Heavy work runs in background. We POST the updated message back to Slack's
    response_url when done — Slack waits up to ~30 min for this and updates the
    user's message in place. Required because Sheet updates take >3s, exceeding
    Slack's synchronous response window."""
    kind, appt_id, choice = action_id.split(":")
    try:
        # Instant feedback: swap the buttons for "Saving…" so the physio sees
        # the click registered and doesn't keep clicking.
        http.post(response_url, json={
            "replace_original": True,
            "text": fallback_text,
            "blocks": replace_actions_block(
                original_blocks, appt_id, context_block_saving(appt_id)),
        }, timeout=10)

        new_block = None
        if kind == "classify":
            if choice == "non_clinical":
                # Mark Non-clinical, then ask: reactivate or not appropriate?
                # Clear any stale next_step in case they previously clicked Clinical.
                sheets_retry(lambda: update_classification(
                    appt_id, clinical="non clinical", next_step=""))
                new_block = actions_block_non_clinical_next_step(appt_id)
            elif choice == "clinical":
                # Clear stale next_step in case they previously clicked Non-clinical.
                sheets_retry(lambda: update_classification(
                    appt_id, clinical="clinical", next_step=""))
                new_block = actions_block_next_step(appt_id)
        elif kind == "non_clinical_next":
            if choice == "reactivate":
                ctx = sheets_retry(lambda: update_classification(
                    appt_id, next_step="reactivate"))
                if ctx:
                    notify_reception(ctx, decision="reactivate")
                new_block = context_block_done(
                    appt_id,
                    "✅ *Non-clinical → Reactivate* — reception notified",
                )
            elif choice == "not_appropriate":
                # Final state — no reception call needed. Auto-close the reactivation
                # workflow by marking reactivation_status='leave' (red in the manual sheet).
                ctx = sheets_retry(lambda: update_classification(
                    appt_id,
                    next_step="not appropriate",
                    reactivation_status="leave",
                ))
                if ctx:
                    notify_reception(ctx, decision="not_appropriate")
                new_block = context_block_done(
                    appt_id,
                    "✅ *Non-clinical → Not appropriate for physio* — reception notified, no call needed",
                )
        elif kind == "next_step":
            if choice == "contact":
                sheets_retry(lambda: update_classification(
                    appt_id, next_step="physio contacting patient directly"))
                new_block = context_block_done(
                    appt_id, "✅ *Clinical* → physio contacting directly"
                )
            elif choice == "tricky":
                sheets_retry(lambda: update_classification(
                    appt_id, next_step="tricky patient form"))
                new_block = context_block_done(
                    appt_id,
                    f"✅ *Clinical* → completing "
                    f"<{TRICKY_PATIENT_URL}|Tricky Patient Form>",
                )

        if new_block is None:
            return

        updated = replace_actions_block(original_blocks, appt_id, new_block)
        http.post(response_url, json={
            "replace_original": True,
            "text": fallback_text,
            "blocks": updated,
        }, timeout=10)
    except Exception as exc:
        print(f"async-process error for {action_id}: {exc}")
        # Put the buttons back with a warning, so the physio isn't stuck
        # staring at "Saving…" after an unrecoverable failure.
        try:
            warn = {
                "type": "context",
                "block_id": f"warn_{appt_id}",
                "elements": [{"type": "mrkdwn",
                              "text": "⚠️ Couldn't save just now — please tap again in a minute."}],
            }
            blocks = [b for b in original_blocks
                      if b.get("block_id") != f"warn_{appt_id}"] + [warn]
            http.post(response_url, json={
                "replace_original": True,
                "text": fallback_text,
                "blocks": blocks,
            }, timeout=10)
        except Exception as exc2:
            print(f"restore-message error for {action_id}: {exc2}")
    finally:
        with _inflight_lock:
            _inflight.discard(appt_id)


@app.route("/slack/interactive", methods=["POST"])
def slack_interactive():
    if not verify_slack_request():
        return make_response("Bad signature", 401)
    try:
        payload = json.loads(request.form["payload"])
    except (KeyError, json.JSONDecodeError):
        return make_response("Bad payload", 400)

    action = payload.get("actions", [{}])[0]
    action_id = action.get("action_id", "")
    if action_id.startswith("stl_"):
        # Speed-to-lead "Called" / "No answer" buttons (speed_to_lead.py).
        def _stl_click():
            try:
                speed_to_lead.handle_button(
                    action_id, payload.get("user", {}).get("id", ""),
                    payload.get("response_url"),
                    payload.get("message", {}).get("blocks", []),
                    payload.get("message", {}).get("text", "New lead"))
            except Exception as exc:
                print(f"speed-to-lead button error for {action_id}: {exc}")
        threading.Thread(target=_stl_click, daemon=True).start()
        return make_response("", 200)
    if action_id.startswith("save|"):
        # Save-call alert buttons: Rebooked / Declined / No answer (save_call_alert.py).
        def _save_click():
            try:
                save_call_alert.handle_button(
                    action_id, payload.get("user", {}).get("id", ""),
                    payload.get("response_url"),
                    payload.get("message", {}).get("blocks", []),
                    payload.get("message", {}).get("text", "Save call"))
            except Exception as exc:
                print(f"save-call button error for {action_id}: {exc}")
        threading.Thread(target=_save_click, daemon=True).start()
        return make_response("", 200)
    if action_id.startswith("react|"):
        # Reactivation call cards in #reactivationcalls (reactivation_calls.py).
        def _react_click():
            try:
                reactivation_calls.handle_button(
                    action_id, payload.get("user", {}).get("id", ""),
                    payload.get("response_url"),
                    payload.get("message", {}).get("blocks", []),
                    payload.get("message", {}).get("text", "Reactivation call"))
            except Exception as exc:
                print(f"reactivation button error for {action_id}: {exc}")
        threading.Thread(target=_react_click, daemon=True).start()
        return make_response("", 200)
    if action_id.startswith("cmp|"):
        # Pre-Christmas campaign call-list / reply-card buttons (campaign.py).
        def _cmp_click():
            try:
                campaign.handle_button(
                    action_id, payload.get("user", {}).get("id", ""),
                    payload.get("response_url"),
                    payload.get("message", {}).get("blocks", []),
                    payload.get("message", {}).get("text", "Campaign calls"))
            except Exception as exc:
                print(f"campaign button error for {action_id}: {exc}")
        threading.Thread(target=_cmp_click, daemon=True).start()
        return make_response("", 200)
    parts = action_id.split(":")
    if len(parts) != 3:
        return make_response("", 200)

    response_url = payload.get("response_url")
    original_blocks = payload.get("message", {}).get("blocks", [])
    fallback_text = payload.get("message", {}).get("text", "Drop-offs")

    appt_id = parts[1]
    with _inflight_lock:
        if appt_id in _inflight:
            return make_response("", 200)  # save already running for this patient
        _inflight.add(appt_id)

    # ACK Slack within 3s, do the heavy lifting in a background thread.
    threading.Thread(
        target=_process_action_async,
        args=(action_id, response_url, original_blocks, fallback_text),
        daemon=True,
    ).start()
    return make_response("", 200)


# ---------------- Tally NPS survey webhook ----------------
def verify_tally_request(raw_body):
    """Verify Tally's HMAC-SHA256 signature. If no secret is configured the
    check is skipped (with a warning) so the endpoint still works in testing."""
    if not TALLY_SIGNING_SECRET:
        print("WARN: TALLY_SIGNING_SECRET not set — skipping Tally signature check")
        return True
    sig = request.headers.get("Tally-Signature", "")
    digest = hmac.new(TALLY_SIGNING_SECRET.encode(), raw_body, hashlib.sha256).digest()
    expected = base64.b64encode(digest).decode()
    return hmac.compare_digest(expected, sig)


def _tally_fields(payload):
    """Flatten Tally's data.fields list into {lowercased label: value}."""
    out = {}
    for f in (payload.get("data") or {}).get("fields", []) or []:
        label = (f.get("label") or "").strip().lower()
        if label:
            out[label] = f.get("value")
    return out


def _tally_find(fields, *exact, contains=None):
    for name in exact:
        if name.lower() in fields:
            return fields[name.lower()]
    if contains:
        for label, val in fields.items():
            if contains.lower() in label:
                return val
    return None


def _normalise_tally(payload):
    """Tally webhook payload -> the dict marketing.detractor.handle_response wants.

    Hidden fields are matched by exact label; the score and branch questions by
    keyword (confirm the form's question labels match when the Tally form is built).
    """
    f = _tally_fields(payload)
    data = payload.get("data") or {}
    # Tally's stable per-submission id — used downstream as an idempotency key so a
    # webhook retry / double-submit can't write the same NPS response to the sheet twice.
    response_id = data.get("responseId") or data.get("submissionId") or ""
    raw_score = _tally_find(f, "nps_score", contains="recommend")
    try:
        score = int(float(raw_score)) if raw_score not in (None, "") else None
    except (ValueError, TypeError):
        score = None
    callback_raw = _tally_find(f, "callback_wanted", contains="call you")
    callback_wanted = "yes" in str(callback_raw or "").lower()
    open_text = (_tally_find(f, "detractor_feedback", contains="went wrong")
                 or _tally_find(f, "passive_feedback", contains="9 or 10") or "")
    return {
        "response_id": response_id,
        "patient_id": _tally_find(f, "patient_id") or "",
        "patient_name": _tally_find(f, "patient_name") or "",
        "patient_email": _tally_find(f, "patient_email") or "",
        "patient_phone": _tally_find(f, "patient_phone") or "",
        "physio_name": _tally_find(f, "physio_name") or "",
        "clinic_name": _tally_find(f, "clinic_name") or "",
        "trigger_type": _tally_find(f, "trigger_type") or "",
        "appointment_date": _tally_find(f, "appointment_date") or "",
        "nps_score": score,
        "open_text": open_text or "",
        "callback_wanted": callback_wanted,
        "callback_number": _tally_find(f, "callback_number",
                                       contains="number to reach") or "",
    }


def _process_tally_async(resp):
    """Heavy work (sheet writes, sends) runs off the request thread."""
    try:
        from marketing import detractor
        status = detractor.handle_response(resp)
        print(f"tally webhook: {status} (patient {resp.get('patient_id')})")
    except Exception as exc:
        print(f"tally webhook error: {exc}")


@app.route("/tally/webhook", methods=["POST"])
def tally_webhook():
    raw = request.get_data()
    if not verify_tally_request(raw):
        return make_response("Bad signature", 401)
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        return make_response("Bad payload", 400)
    resp = _normalise_tally(payload)
    if resp.get("nps_score") is None:
        print("tally webhook: no score in payload — ignoring")
        return make_response("", 200)
    threading.Thread(target=_process_tally_async, args=(resp,), daemon=True).start()
    return make_response("", 200)


# ===========================================================================
# Inbound SMS replies (Omagh launch campaign)
#
# Twilio POSTs here when a patient replies to a campaign text. We resolve the
# number to a patient name via the "Omagh - Reply Index" tab (Cliniko cannot
# filter patients by phone — the API returns "phone_number is not filterable"
# — so the index is built ahead of the send by omagh_reply_index.py) and post
# it into Slack for Sinead to action by phone or in Cliniko.
#
# We never reply by SMS from here. The sender ID is one-way for marketing and
# a patient conversation belongs with a person, not a webhook.
# ===========================================================================

TWILIO_AUTH_TOKEN = os.environ.get("TWILIO_AUTH_TOKEN", "")
SMS_SENDER_NUMBER = os.environ.get("SMS_SENDER_NUMBER", "+447727712191")
OMAGH_REPLIES_CHANNEL = os.environ.get("OMAGH_REPLIES_CHANNEL",
                                       "C0BRN146XQ8")   # #omagh-replies
REPLY_INDEX_TAB = "Omagh - Reply Index"
CLINIKO_WEB = "https://elite-physiotherapy.uk1.cliniko.com"

# A bare "STOP" is handled by Twilio itself and needs no human — drop it.
_OPTOUT_EXACT = {"stop", "stopall", "unsubscribe", "cancel", "end", "quit",
                 "optout", "opt-out", "remove", "unstop", "start"}

# "stop please", "please take me off your list" — Twilio does NOT treat these
# as opt-outs, so they arrive as ordinary messages. We still show them to
# Sinead (some are real requests, not opt-outs) but flag them, because an
# ignored opt-out is the one that turns into a complaint.
#
# Flagging only changes the header, so a false positive costs nothing while a
# miss costs a complaint — hence the deliberately loose substring match.
_OPTOUT_STARTS = ("stop", "unsubscribe", "optout", "opt out", "opt-out")
_OPTOUT_ANYWHERE = ("remove me", "unsubscribe", "opt out", "opt-out", "optout",
                    "no more text", "stop texting", "stop sending",
                    "take me off", "dont text", "don't text",
                    "do not text", "not interested")


def _looks_like_optout(body):
    low = body.lower().lstrip(" .!")
    return low.startswith(_OPTOUT_STARTS) or any(p in low for p in _OPTOUT_ANYWHERE)


_START_WORDS = {"start", "unstop"}


def _optout_kind(body):
    """'stop' / 'start' / None for an inbound text. Deliberately wider than
    Twilio's own keyword list: anything that reads as an opt-out blocks future
    bot texts (a human can lift it with START); a miss is the costly error."""
    low = (body or "").lower().strip(" .!")
    if low in _START_WORDS:
        return "start"
    if low in _OPTOUT_EXACT or _looks_like_optout(body or ""):
        return "stop"
    return None


def _record_optout_async(from_number, body, kind):
    """Write the STOP/START to the central SMS opt-out list (every sender and
    every flow is checked against it - see marketing/optout.py). Runs first,
    for ALL inbound texts, before any other routing."""
    try:
        from marketing import optout
        _, pid, _ = get_reply_index().get(_norm_phone(from_number), ("", "", ""))
        if not pid and kind == "stop":
            try:
                crow = campaign.find_by_phone(from_number)
                pid = (crow or {}).get("Patient ID", "")
            except Exception:
                pid = ""
        optout.record(from_number, kind,
                      "twilio inbound: " + ("STOP" if kind == "stop" else "START"), pid)
    except Exception as exc:
        print(f"twilio inbound: opt-out list write FAILED: {exc}")
        try:
            import slack_notifier
            slack_notifier.alert_owner(
                f":rotating_light: *Could not record an SMS opt-out* ({from_number}) - "
                f"{exc}. Untick 'Accepts SMS marketing' in Cliniko by hand and add "
                f"the number to the SMS Opt-outs tab.")
        except Exception as exc2:
            print(f"  WARN opt-out failure alert failed: {exc2}")


def verify_twilio_request():
    """Verify Twilio's HMAC-SHA1 signature over the URL + sorted POST params.

    Without this anyone who finds the URL could post fake patient messages
    into Slack. If no auth token is configured the check is skipped (with a
    warning) so the endpoint still works in local testing.
    """
    if not TWILIO_AUTH_TOKEN:
        print("WARN: TWILIO_AUTH_TOKEN not set — skipping Twilio signature check")
        return True
    # Render terminates TLS, so request.url can arrive as http:// while Twilio
    # signed the https:// form it was configured with.
    url = request.url.replace("http://", "https://", 1)
    params = request.form.to_dict()
    base = url + "".join(k + params[k] for k in sorted(params))
    digest = hmac.new(TWILIO_AUTH_TOKEN.encode(), base.encode("utf-8"),
                      hashlib.sha1).digest()
    expected = base64.b64encode(digest).decode()
    return hmac.compare_digest(expected, request.headers.get("X-Twilio-Signature", ""))


def _norm_phone(raw):
    """Last 9 digits — the part that is stable across +447/07/00447 forms."""
    digits = "".join(ch for ch in (raw or "") if ch.isdigit())
    return digits[-9:] if len(digits) >= 9 else ""


_reply_index = {"at": 0.0, "rows": None}
_REPLY_INDEX_TTL = 900


def get_reply_index():
    """{normalised phone: (name, patient_id, town)} from the index tab.

    Cached for 15 minutes. A missing tab is not an error — replies simply
    show the raw number instead of a name.
    """
    now = time.monotonic()
    if _reply_index["rows"] is None or now - _reply_index["at"] > _REPLY_INDEX_TTL:
        idx = {}
        try:
            ws = get_sheet().worksheet(REPLY_INDEX_TAB)
            for row in ws.get_all_values()[1:]:
                if len(row) >= 3 and row[0]:
                    idx[_norm_phone(row[0])] = (row[1], row[2],
                                                row[3] if len(row) > 3 else "")
        except Exception as exc:
            print(f"reply index unavailable ({exc}) — falling back to raw numbers")
            if _reply_index["rows"] is not None:
                return _reply_index["rows"]   # keep the stale copy over nothing
        _reply_index["rows"] = idx
        _reply_index["at"] = now
    return _reply_index["rows"]


CLINIKO_API_KEY = os.environ.get("CLINIKO_API_KEY", "")
CLINIKO_SHARD = os.environ.get("CLINIKO_SHARD", "uk1")
CLINIKO_UA = os.environ.get("CLINIKO_USER_AGENT", "Elite Physio (martin@elitephysiocookstown.co.uk)")
_cliniko = None


def get_cliniko():
    global _cliniko
    if _cliniko is None:
        s = http.Session()
        s.auth = (CLINIKO_API_KEY, "")
        s.headers.update({"User-Agent": CLINIKO_UA,
                          "Accept": "application/json",
                          "Content-Type": "application/json"})
        _cliniko = s
    return _cliniko


def _process_optout_async(from_number):
    """Honour a STOP by unticking the patient's Cliniko SMS marketing flag.

    Twilio already blocks the number, but only for THIS sender. Without
    clearing Cliniko the patient is still flagged as consenting and the next
    campaign would text them again — which is the complaint we are avoiding.

    A Cliniko PUT is a partial update: only the field sent is changed.
    Anything that goes wrong is reported to Slack so a human can finish it,
    because a silently dropped opt-out is the worst outcome here.
    """
    name, pid, town = get_reply_index().get(_norm_phone(from_number),
                                            ("", "", ""))
    if not pid:
        # Not on the Omagh list: try the Pre-Christmas campaign sheet, which
        # covers the Cookstown/Maghera recipients. (Before 9 Dec 2026 only the
        # Omagh index was tried, so a campaign patient's STOP never reached Cliniko.)
        try:
            crow = campaign.find_by_phone(from_number)
        except Exception:
            crow = None
        if crow and crow.get("Patient ID"):
            name, pid, town = crow.get("Name", ""), crow["Patient ID"], ""
    if not pid:
        msg = (f":no_bell: *Opt-out from an unknown number* {from_number}\n"
               f"They are now blocked from ALL bot texts (SMS Opt-outs list), but "
               f"we could not match them to a patient - please untick 'Accepts "
               f"SMS marketing' in Cliniko if you can identify them.")
        get_slack().chat_postMessage(channel=OMAGH_REPLIES_CHANNEL,
                                     unfurl_links=False, text=msg)
        try:
            import slack_notifier
            slack_notifier.alert_owner(msg)
        except Exception as exc:
            print(f"  WARN unmatched opt-out DM failed: {exc}")
        return
    if not CLINIKO_API_KEY:
        get_slack().chat_postMessage(
            channel=OMAGH_REPLIES_CHANNEL, unfurl_links=False,
            text=(f":warning: *{name}* opted out but CLINIKO_API_KEY is not "
                  f"set here — please untick 'Accepts SMS marketing' manually. "
                  f"<{CLINIKO_WEB}/patients/{pid}|Open in Cliniko>"))
        return
    try:
        r = get_cliniko().put(
            f"https://api.{CLINIKO_SHARD}.cliniko.com/v1/patients/{pid}",
            data=json.dumps({"accepted_sms_marketing": False}), timeout=20)
        ok = r.status_code == 200
        detail = "" if ok else f" (HTTP {r.status_code})"
    except Exception as exc:
        ok, detail = False, f" ({exc})"
    if ok:
        text = (f":no_bell: *{name}*" + (f" ({town})" if town else "") +
                " opted out - 'Accepts SMS marketing' unticked in Cliniko "
                "automatically. No action needed.")
    else:
        text = (f":warning: *{name}* opted out but Cliniko could not be "
                f"updated{detail} - please untick 'Accepts SMS marketing' "
                f"manually. <{CLINIKO_WEB}/patients/{pid}|Open in Cliniko>")
    get_slack().chat_postMessage(channel=OMAGH_REPLIES_CHANNEL, text=text,
                                 unfurl_links=False)


def _process_sms_reply_async(from_number, body):
    try:
        name, pid, town = get_reply_index().get(_norm_phone(from_number),
                                                ("", "", ""))
        if name:
            who = f"*{name}*" + (f" ({town})" if town else "")
            link = f"<{CLINIKO_WEB}/patients/{pid}|Open in Cliniko>"
        else:
            who = f"*Unknown number* {from_number}"
            link = f"<{CLINIKO_WEB}/patients|Search Cliniko>"
        header = ":speech_balloon: Reply to the Omagh launch text"
        if _looks_like_optout(body):
            header = (":no_bell: *Possible opt-out* — untick marketing consent "
                      "in Cliniko, then reply only if they asked something")
        text = (f"{header}\n"
                f"{who}\n>{body}\n"
                f"Call <tel:{from_number}|{from_number}> · {link}")
        get_slack().chat_postMessage(
            channel=OMAGH_REPLIES_CHANNEL, text=text, unfurl_links=False)
    except SlackApiError as exc:
        print(f"twilio inbound: Slack post failed: {exc}")
    except Exception as exc:
        print(f"twilio inbound error: {exc}")


@app.route("/twilio/inbound", methods=["POST"])
def twilio_inbound():
    if not verify_twilio_request():
        return make_response("Bad signature", 401)
    from_number = (request.form.get("From") or "").strip()
    body = (request.form.get("Body") or "").strip()

    kind = _optout_kind(body)
    if kind:
        threading.Thread(target=_record_optout_async,
                         args=(from_number, body, kind), daemon=True).start()

    # A reply from a speed-to-lead lead goes to that lead's #leads thread,
    # not the Omagh campaign channel.
    try:
        lead = speed_to_lead.find_lead_by_phone(from_number)
    except Exception as exc:
        print(f"twilio inbound: speed-to-lead lookup failed: {exc}")
        lead = None
    if lead:
        optout = body.lower().strip(" .!") in _OPTOUT_EXACT
        if body:
            threading.Thread(target=speed_to_lead.post_reply,
                             args=(lead, body, optout), daemon=True).start()
        return make_response("<Response/>", 200, {"Content-Type": "text/xml"})

    if body.lower().strip(" .!") in _START_WORDS:
        # START lifts the block (recorded above). It must NOT untick consent,
        # which the old code did because "start" sat in _OPTOUT_EXACT.
        return make_response("<Response/>", 200, {"Content-Type": "text/xml"})

    if body.lower().strip(" .!") in _OPTOUT_EXACT:
        # Twilio has already stopped further messages from this sender; clear
        # the Cliniko consent flag too so the NEXT campaign does not text them.
        print(f"twilio inbound: opt-out from {from_number} — clearing consent")
        threading.Thread(target=_process_optout_async,
                         args=(from_number,), daemon=True).start()
        threading.Thread(target=campaign.mark_opted_out,
                         args=(from_number,), daemon=True).start()
        return make_response("<Response/>", 200, {"Content-Type": "text/xml"})

    # A reply from a Pre-Christmas campaign patient goes to their physio.
    try:
        crow = campaign.find_by_phone(from_number)
    except Exception as exc:
        print(f"twilio inbound: campaign lookup failed: {exc}")
        crow = None
    if crow and body:
        threading.Thread(target=campaign.post_reply_card, args=(crow, body),
                         daemon=True).start()
        return make_response("<Response/>", 200, {"Content-Type": "text/xml"})

    if body:
        threading.Thread(target=_process_sms_reply_async,
                         args=(from_number, body), daemon=True).start()
    # Empty TwiML: acknowledge without auto-replying.
    return make_response("<Response/>", 200, {"Content-Type": "text/xml"})


@app.route("/campaign/unsubscribe", methods=["GET", "POST"])
def campaign_unsubscribe():
    """One-click unsubscribe from campaign emails (link + List-Unsubscribe
    header). The token is opaque — no patient data in the URL."""
    token = (request.args.get("t") or "").strip()
    try:
        ok = campaign.unsubscribe(token)
    except Exception as exc:
        print(f"campaign unsubscribe error: {exc}")
        ok = False
    msg = ("You've been unsubscribed and won't receive these emails from Elite "
           "Physiotherapy again." if ok else
           "Sorry, we couldn't process that link. Please reply to the email and we'll "
           "remove you straight away.")
    html = ("<!doctype html><html><body style=\"font-family:Helvetica,Arial,sans-serif;"
            "max-width:520px;margin:60px auto;padding:0 20px;color:#33424E\">"
            f"<h2>Elite Physiotherapy</h2><p>{msg}</p></body></html>")
    return make_response(html, 200, {"Content-Type": "text/html"})


CLINIC_LANDLINE = os.environ.get("CLINIC_LANDLINE", "+442886440995")


@app.route("/twilio/voice", methods=["POST", "GET"])
def twilio_voice():
    """Forward calls to the campaign number on to the clinic landline.

    Patients who get a text from a number will sometimes ring it rather than
    reply. An unanswered line makes a real clinic look like a scam, so every
    call is dialled straight through. No signature check: this returns fixed
    TwiML and leaks nothing, and rejecting an unsigned request would drop a
    real patient's call.
    """
    twiml = (f'<?xml version="1.0" encoding="UTF-8"?><Response>'
             f'<Dial timeout="20" callerId="{SMS_SENDER_NUMBER}">'
             f'{CLINIC_LANDLINE}</Dial></Response>')
    return make_response(twiml, 200, {"Content-Type": "text/xml"})


# ---------------------------------------------------------------------------
# Bot modules used by web routes (Slack buttons, SMS replies, unsubscribe).
# Imported up front, on the main thread, so no request thread ever imports a
# module half-way (that handed the speed-to-lead button handler a half-loaded
# sheets_retry on 2026-11-08).
# ---------------------------------------------------------------------------
import team_sheet  # noqa: E402
import speed_to_lead  # noqa: E402
import comms_check  # noqa: E402
import campaign  # noqa: E402
import save_call_alert  # noqa: E402
import reactivation_calls  # noqa: E402

# 2026-11-15: the bots (speed-to-lead, team-sheet sync, comms check, campaign)
# NO LONGER run inside the web server — not even as a fallback. They used to be
# threads here; gunicorn imports this module in its MASTER process and then
# forks the worker, and the forked worker inherited the threads' open lock
# files (/tmp/*.lock). flock is per open file, so the idle worker held all four
# locks forever and every bot tick silently skipped — Sun 8 Nov to Sat 14 Nov,
# with the web routes still answering. They now run in their own Render
# Background Worker (bot_worker.py): each run a fresh process, hard time limit.
# The imports above stay: the web routes (Slack buttons, unsubscribe) use them.
print("bot threads are not run in the web server (see bot_worker.py)")


if __name__ == "__main__":
    # Local dev runner
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port, debug=False)
