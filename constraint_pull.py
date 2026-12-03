"""Weekly data pull for the Constraint Finder (Dan Martell "one constraint" agent).

Gathers the weekly numbers for every stage of the clinic chain and writes ONE
plain-text snapshot the agent reads before diagnosing. Read-only: touches no
sheet, sends nothing.

  Demand   -> leads, IAs booked, Meta spend/leads          (Bookings sheet, Meta Ads tab)
  Convert  -> lead->IA book %, IA attend %, IA rebook %    (Funnel tab, Weekly Snapshot)
  Retain   -> drop-off %, CNA/DNA %, PVA                   (Performance Dashboard, Snapshot)
  Supply   -> hours delivered vs roster hours, forward diary fill (live Cliniko + config.TEAM)
  Money    -> revenue v budget, AOV, cash, AR, EBITDA      (CFO Dashboard: Cockpit, Cashflow)

Every block is labelled with its source tab so the agent can cite it.

Usage:
  venv/bin/python constraint_pull.py          -> data/constraint/<YYYY-MM-DD>/snapshot.txt
"""

import os
import sys
import warnings
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

warnings.filterwarnings("ignore")

from dotenv import load_dotenv
load_dotenv(override=True)

import gspread
import config
import phase2

LONDON = ZoneInfo("Europe/London")
HERE = Path(__file__).resolve().parent
WEEKS_BACK = 12
WEEKS_FWD = 3


def _cfo_sheet_id():
    v = os.environ.get("CFO_DASHBOARD_SHEET_ID")
    if v:
        return v
    env = Path.home() / "elite-finance-officer" / ".env"
    for line in env.read_text().splitlines():
        if line.startswith("CFO_DASHBOARD_SHEET_ID="):
            return line.split("=", 1)[1].strip().strip('"')
    raise SystemExit("CFO_DASHBOARD_SHEET_ID not found")


# ---------------------------------------------------------------- sheet blocks

def block(ws_values, start_text, n_rows, max_cols=16, keep_blanks=False):
    """Rows from the first row whose first cell IS start_text (or starts with it
    when it is an emoji/section marker), stopping at a blank row."""
    for i, r in enumerate(ws_values):
        first = r[0].strip() if r else ""
        if (first == start_text
                or (start_text.endswith("*") and first.startswith(start_text[:-1]))
                or (not start_text.isascii() and first.startswith(start_text))):
            rows = ws_values[i:i + n_rows]
            out = []
            for row in rows:
                if not any(c.strip() for c in row):
                    if keep_blanks:
                        continue
                    break
                out.append(" | ".join(c.strip() for c in row[:max_cols]).rstrip(" |"))
            return "\n".join(out)
    return f"(block '{start_text}' not found)"


def _first_wc(sheet):
    for r in sheet.worksheet("Weekly Team Stats").get_values():
        if r and r[0].startswith("W/C "):
            return r[0].strip()
    return "W/C"


def last_updated(ws_values):
    for r in ws_values[:4]:
        if r and r[0].lower().startswith("last updated"):
            return r[0]
    return "(no 'Last updated' line)"


def lead_statuses(gc):
    """Counts only (no names): Leads-tab status by month x source x clinic, last 3 months,
    and how many still-pending leads have no logged contact attempt."""
    v = gc.open_by_key(config.BOOKINGS_SPREADSHEET_ID).worksheet("Leads").get_values()
    hi = next(i for i, r in enumerate(v[:10]) if "Status" in r)
    h = [c.strip() for c in v[hi]]
    col = {n: h.index(n) for n in ("Date", "Preferred Clinic", "Lead Source", "Status", "Contact Attempts")}
    today = datetime.now(LONDON).date()
    months = []
    d = today.replace(day=1)
    for _ in range(3):
        months.append(f"{d:%m/%y}")
        d = (d - timedelta(days=1)).replace(day=1)
    cnt = defaultdict(lambda: defaultdict(int))
    no_contact = defaultdict(int)
    for r in v[hi + 1:]:
        r = r + [""] * len(h)
        m = r[col["Date"]].strip().split(" ")[0][-5:]
        if m not in months:
            continue
        src = "Meta" if "meta" in r[col["Lead Source"]].lower() else "Other"
        clinic = r[col["Preferred Clinic"]].strip() or "?"
        st = r[col["Status"]].strip().lower() or "(blank)"
        cnt[(m, src, clinic)][st] += 1
        if st == "pending" and not r[col["Contact Attempts"]].strip():
            no_contact[(m, src, clinic)] += 1
    lines = ["Month | source | clinic | booked | declined | pending | other | pending w/ NO logged contact attempt"]
    for k in sorted(cnt, key=lambda k: (k[0][-2:], k[0][:2], k[1], k[2]), reverse=True):
        c = cnt[k]
        other = sum(n for s_, n in c.items() if s_ not in ("booked", "declined", "pending"))
        lines.append(f"{k[0]} | {k[1]} | {k[2]} | {c['booked']} | {c['declined']} | {c['pending']} | {other} | {no_contact[k]}")
    lines.append("NB: non-Meta enquiries are typed in by reception by hand. A fall in 'Other' rows may be a logging gap, not a demand drop.")
    return "\n".join(lines)


def sheet_sections():
    gc = gspread.service_account(str(HERE / "service_account.json"))
    drop = gc.open_by_key(config.SPREADSHEET_URL.split("/d/")[1].split("/")[0])
    bk = gc.open_by_key(config.BOOKINGS_SPREADSHEET_ID)
    cfo = gc.open_by_key(_cfo_sheet_id())

    out = []
    import sheets_retry
    _cache = {}

    def _vals(sheet, tab):
        k = (sheet.id, tab)
        if k not in _cache:
            ws = sheets_retry.gs_retry(lambda: sheet.worksheet(tab), f"{tab} open", prefix="  ")
            _cache[k] = sheets_retry.gs_retry(ws.get_values, f"{tab} read", prefix="  ")
        return _cache[k]

    def add(sheet, tab, start_text, n, cols=16, note="", keep_blanks=False, pick=None, tail=None):
        try:
            v = _vals(sheet, tab)
            if pick:
                v = [[r[i] if i < len(r) else "" for i in pick] for r in v]
            if tail:
                hi_ = next((i for i, r in enumerate(v) if r and r[0].strip() == start_text), None)
                n = tail + 1
                if hi_ is not None:
                    body = []
                    for r in v[hi_ + 1:]:
                        if not any(c.strip() for c in r):
                            break
                        body.append(r)
                    v = [v[hi_]] + body[-tail:]
        except Exception as e:  # noqa: BLE001
            out.append(f"### {sheet.title} › {tab}\nERROR reading tab: {e}\n")
            return
        out.append(f"### {sheet.title} › {tab}  [{last_updated(v)}]{('  — ' + note) if note else ''}\n"
                   + block(v, start_text, n, cols, keep_blanks) + "\n")

    # Demand + conversion
    add(bk, "Funnel", "Period", WEEKS_BACK + 1, 11,
        "FUNNEL 1 ALL IAs, Sun–Sat weeks. Current week is partial; Pending = not happened yet.")
    add(bk, "Dashboard", "Period", WEEKS_BACK + 1, 10,
        "IAs booked by week (Sun–Sat), by source. Current week partial.")
    try:
        out.append("### Elite Physio — New Patient Bookings › Leads (status counts, no names)\n" + lead_statuses(gc) + "\n")
    except Exception as e:  # noqa: BLE001
        out.append(f"### Leads tab ERROR: {e}\n")
    add(drop, "Meta Ads", "Month", 4, 14, "Meta lead ads by month (current month partial).")
    add(drop, "Meta Ads", "Clinic", 5, 14, "Meta lead ads by clinic, all-time.")
    # Retention + chair
    add(drop, "Weekly Snapshot", "Week", 7, 14, "Mon–Sun weeks, physios + owners.")
    add(drop, "Weekly Team Stats", next((r[0].strip() for r in _vals(drop, "Weekly Team Stats") if r and r[0].startswith("W/C ")), "W/C"), 16, 3, "Latest week per physio.")
    today = datetime.now(LONDON).date()
    prev = today.replace(day=1) - timedelta(days=1)
    add(drop, "Performance Dashboard", f"{today:%b-%y}", 16, 14, "Current month to date.")
    add(drop, "Performance Dashboard", f"{prev:%b-%y}", 16, 14, "Last full month.")
    add(drop, "Reactivations by Month", "Month", 8, 10)
    # Money
    add(cfo, "Cockpit", "🟢", 60, 4, "Owner one-pager (Xero + Cliniko).", keep_blanks=True)
    add(cfo, "Cashflow", "Month", 16, 4, "Xero month-end bank balances.")
    add(cfo, "Appointments_Chart", "Month", 16, 9, "Monthly appts seen vs target.")

    # ---- extra coverage (Martin 2026-11-06: "don't miss any constraint")
    for sec in ("BY WEEK — COOKSTOWN", "BY WEEK — MAGHERA", "BY WEEK — OMAGH"):
        add(bk, "Dashboard", sec, 10, 6, "IAs booked by week for this clinic.")
    add(bk, "Dashboard", "BY CALENDAR MONTH", 10, 10, "IAs booked by month.")
    add(drop, "IA Rebook Rate", next((r[0] for r in _vals(drop, "IA Rebook Rate")
                                      if r and r[0].startswith("===")), "==="), 14, 4,
        "IA rebook by physio, current month.")
    add(drop, "Weekly Drop-off Analysis", "Practitioner", 14, 16,
        "Current week: drop-offs by physio, by stage (before session 3/6), body area, clinical split.")
    add(cfo, "Revenue_Intelligence", "Service Category", 14, 5, "Revenue mix by service, last month.")
    add(cfo, "Pilates_Split", "Sales month", 4, 9, "Pilates sales by studio (TeamUp → Cliniko).")
    add(cfo, "Pilates_Split", "Class month", 20, 9, "Pilates classes run, attendance, £ per class.")
    add(cfo, "Clinician_ROI", "Clinician", 14, 6, "Revenue vs loaded cost per physio, last month (owners-only data).",
        pick=[0, 1, 2, 4, 5])
    add(cfo, "Owner_Contribution", "Month", 0, 8, "Owner revenue share (key-person risk), last 6 months.", tail=6)
    add(cfo, "Clinical_Hours", "Week ending (Sat)", 0, 6, "Marty's clinical hours vs target, last 6 weeks.", tail=6)
    add(cfo, "Budget_Variance", "YTD (*", 6, 6, "YTD budget vs actual.")
    add(cfo, "Budget_Variance", "Monthly % Variance", 8, 13, "Monthly % variance by line.")
    add(cfo, "Blind_Spots", "🔝", 30, 4, "CFO's flagged blind spots: fastest-growing costs etc.", keep_blanks=True)
    add(cfo, "Accounts_Receivable", "Aging bucket (billed, unpaid)", 9, 4, "Unpaid invoices by age.")
    add(cfo, "Marketing_Baseline_2026", "Month", 14, 7, "Organic floor: revenue/appts/IAs by month 2026.")

    try:
        out.append("### Off-Track Review — counts per physio (patient names NOT read)\n"
                   + off_track_counts(_vals(drop, "Off-Track Review")) + "\n")
    except Exception as e:  # noqa: BLE001
        out.append(f"### Off-Track Review ERROR: {e}\n")
    for fn, title in ((referrer_trend, "Referrers — IAs booked, last 3 months vs 3 before"),
                      (club_trend, "Clubs — sharp-drop / gone-quiet check (same engine as the monthly Sinéad alert)")):
        try:
            out.append(f"### {title}\n" + fn() + "\n")
        except Exception as e:  # noqa: BLE001
            out.append(f"### {title} ERROR: {e}\n")
    return "\n".join(out)


def off_track_counts(v):
    hi = next(i for i, r in enumerate(v) if r and r[0].strip() == "Physio")
    c = defaultdict(int)
    for r in v[hi + 1:]:
        if r and r[0].strip():
            c[r[0].strip()] += 1
    note = v[1][0] if len(v) > 1 else ""
    return (note[:160] + "\n" + "Physio | off-track flags\n"
            + "\n".join(f"{k} | {n}" for k, n in sorted(c.items(), key=lambda kv: -kv[1])))


def referrer_trend():
    import send_referrers_monthly as srm
    now = datetime.now(LONDON)
    m0 = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)

    def back(d, n):
        y, m = d.year, d.month - n
        while m <= 0:
            m += 12; y -= 1
        return d.replace(year=y, month=m)
    recent, rec_tot, _, _ = srm.collect_referrers(back(m0, 3), m0)
    prior, pri_tot, _, _ = srm.collect_referrers(back(m0, 6), back(m0, 3))
    names = set(recent) | set(prior)
    big = sorted((n for n in names if max(recent.get(n, 0), prior.get(n, 0)) >= 3),
                 key=lambda n: -(recent.get(n, 0) + prior.get(n, 0)))
    small_r = sum(v for n, v in recent.items() if n not in big)
    small_p = sum(v for n, v in prior.items() if n not in big)
    lines = [f"Window: {back(m0, 3):%b}–{back(m0, 1):%b %Y} vs {back(m0, 6):%b}–{back(m0, 4):%b %Y}"
             f" (IAs with a referrer recorded: {rec_tot} vs {pri_tot})",
             "Referrer | recent 3 mo | prior 3 mo | change"]
    for n in big:
        r_, p_ = recent.get(n, 0), prior.get(n, 0)
        lines.append(f"{n} | {r_} | {p_} | {r_ - p_:+d}")
    lines.append(f"(referrers with <3 IAs, grouped) | {small_r} | {small_p} | {small_r - small_p:+d}")
    return "\n".join(lines)


def club_trend():
    import send_club_alert_monthly as ca
    as_of = datetime.now(LONDON).date().replace(day=1)
    rows = ca.fetch_club_sessions(ca.fetch_start(as_of), as_of)
    text = ca.build_dm_text(ca.build_report(rows, as_of), as_of)
    # The engine writes it as a DM to Sinéad; here it's DATA only. Drop the greeting.
    lines = [l for l in text.splitlines() if not l.lower().startswith("good morning")]
    return "(data only, do not send)\n" + "\n".join(lines).strip()


# ---------------------------------------------------------------- live Cliniko

def _monday(d):
    return d - timedelta(days=d.weekday())


def cliniko_weekly():
    """Per Mon–Sun week: 1:1 appts delivered/booked, IAs, hours, roster capacity.
    Past weeks = attended (non-DNA, started); future weeks = booked now."""
    now = datetime.now(LONDON)
    this_mon = _monday(now.date())
    first = this_mon - timedelta(weeks=WEEKS_BACK)
    last = this_mon + timedelta(weeks=WEEKS_FWD + 1)
    lo = datetime.combine(first, datetime.min.time(), LONDON).astimezone(timezone.utc)
    hi = datetime.combine(last, datetime.min.time(), LONDON).astimezone(timezone.utc)

    pracs = {str(p["id"]): f"{p.get('first_name','')} {p.get('last_name','')}".strip()
             for p in phase2.all_practitioners().values()}
    owners = set(config.EXCLUDE_FROM_MAIN_TEAM)

    wk = defaultdict(lambda: defaultdict(float))
    for a in phase2.fetch_all("/individual_appointments", [
        ("q[]", f"starts_at:>={lo.strftime('%Y-%m-%dT%H:%M:%SZ')}"),
        ("q[]", f"starts_at:<{hi.strftime('%Y-%m-%dT%H:%M:%SZ')}"),
    ]):
        if a.get("cancelled_at"):
            continue
        tid = phase2.id_from_link(a.get("appointment_type"))
        if tid in config.EXCLUDED_FROM_TOTAL_APPTS:
            continue
        s, e = phase2.parse_iso(a.get("starts_at")), phase2.parse_iso(a.get("ends_at"))
        if not s:
            continue
        mon = _monday(s.astimezone(LONDON).date())
        w = wk[mon]
        if a.get("did_not_arrive"):
            w["dna"] += 1
            continue
        disp = config.PRACTITIONER_DISPLAY_NAME.get(
            pracs.get(phase2.id_from_link(a.get("practitioner")), ""), "?")
        hrs = (e - s).total_seconds() / 3600 if e else 0
        w["appts"] += 1
        w["hours"] += hrs
        if disp not in owners:
            w["appts_physio"] += 1
            w["hours_physio"] += hrs
        if tid in config.COUNTED_IA_TYPE_IDS:
            w["ias"] += 1

    lines = ["Week (Mon) | status | 1:1 appts | IAs | hours used | roster hrs (all) | fill % all"
             " | physio appts | physio hrs | physio roster hrs | physio fill %"]
    for i in range(WEEKS_BACK + WEEKS_FWD + 1):
        mon = first + timedelta(weeks=i)
        sun = mon + timedelta(days=6)
        w = wk[mon]
        cap_all = config.clinic_weekly_hours_on(mon, sun + timedelta(days=1))
        cap_phys = sum(config.weekly_hours_on(m["display"], mon, sun + timedelta(days=1)) or 0
                       for m in config.TEAM if m["display"] not in owners)
        status = ("PAST" if mon < this_mon else "THIS WEEK (booked, part delivered)"
                  if mon == this_mon else "FUTURE (booked so far)")
        f_all = f"{w['hours'] / cap_all * 100:.0f}%" if cap_all else "—"
        f_ph = f"{w['hours_physio'] / cap_phys * 100:.0f}%" if cap_phys else "—"
        lines.append(f"{mon:%d %b %Y} | {status} | {int(w['appts'])} | {int(w['ias'])} | "
                     f"{w['hours']:.0f} | {cap_all:.0f} | {f_all} | {int(w['appts_physio'])} | "
                     f"{w['hours_physio']:.0f} | {cap_phys:.0f} | {f_ph}")
    return "\n".join(lines)


def _union_hours(intervals):
    total, cur_s, cur_e = 0.0, None, None
    for s, e in sorted(intervals):
        if cur_e is None or s > cur_e:
            if cur_e is not None:
                total += (cur_e - cur_s).total_seconds()
            cur_s, cur_e = s, e
        else:
            cur_e = max(cur_e, e)
    if cur_e is not None:
        total += (cur_e - cur_s).total_seconds()
    return total / 3600


import re

# Martin's block vocabulary (6 Nov 2026). Order matters: first match wins.
BLOCK_CATEGORIES = [
    ("location note", r"\b(cookstown|maghera|omagh)\b"),
    ("leave",   r"\b(al|a/l|annual leave|leave|off|not working|holiday|hols|sick)\b"),
    ("toil",    r"\b(toil|til|lieu|liew)\b"),
    ("clubs",   r"\bclubs?\b"),
    ("admin",   r"\badmin\b"),
    ("cpd/meeting", r"\b(cpd|meeting|training|course|pilates online|in-?service)\b"),
    ("break", r"\b(coffee|break|lunch)\b"),
    ("pilates", r"\b(pilates|reformer)\b"),
    ("shift note", r"\b\d{1,2}\s*-\s*\d{1,2}\b"),
]
CATEGORY_MEANING = {
    "location note": "reminder of where the physio is working (e.g. 'Maghera clinic' in the Cookstown diary): does NOT block clinical time",
    "leave": "off that day: NOT available, not lost supply",
    "toil": "time back in lieu: NOT available, not lost supply",
    "clubs": "protected for affiliated clubs to book into: club supply",
    "admin": "protected for a specific admin task: non-clinical",
    "cpd/meeting": "CPD, meetings, courses: non-clinical",
    "break": "coffee/notes catch-up breaks: already deducted in the 29.6 h roster",
    "pilates": "Pilates prep/class cover: class work, not 1:1",
    "shift note": "working-pattern note ('8-4', '1-9'): usually closes hours OUTSIDE the shift",
    "unlabelled": "no label: unknown",
    "other": "labelled, but not one of the above",
}


def block_category(label):
    t = (label or "").strip().lower()
    if not t:
        return "unlabelled"
    for cat, pat in BLOCK_CATEGORIES:
        if re.search(pat, t):
            return cat
    return "other"


def open_diary(weeks_ahead=(1, 2)):
    """Per physio, for the next N weeks: hours booked vs hours still FREE in the
    Cliniko diary (bookable review slots), i.e. the diary they've actually opened.
    Roster hours can be much larger than opened-diary hours; this is the gap."""
    now = datetime.now(LONDON)
    this_mon = _monday(now.date())
    owners = set(config.EXCLUDE_FROM_MAIN_TEAM)
    pracs = phase2.all_practitioners()
    by_disp = defaultdict(list)
    for pid, p in pracs.items():
        if not p.get("active"):
            continue
        full = f"{p.get('first_name','')} {p.get('last_name','')}".strip()
        disp = config.PRACTITIONER_DISPLAY_NAME.get(full)
        if disp and disp not in owners:
            by_disp[disp].append(pid)
    bnames = {str(b["id"]): b.get("business_name", "").replace("Elite Physiotherapy ", "")
              for b in phase2.fetch_all("/businesses")}
    businesses = list(bnames)
    all_types = {str(t["id"]): t for t in phase2.fetch_all("/appointment_types")}
    slot_types = [str(config.GENPOP_REVIEW_TYPE_ID), str(config.GENPOP_INITIAL_TYPE_ID)]
    durs = {t: timedelta(minutes=int(all_types.get(t, {}).get("duration_in_minutes") or 30))
            for t in slot_types}

    lines = ["FILL % = booked hours ÷ AVAILABLE hours. AVAILABLE = roster hours (config.TEAM, 29.6 h/wk full-time,"
             " already net of notes breaks, CPD and meetings) minus days off: diary leave/TOIL blocks ≥4 h, the roster leave list (config.TEAM),"
             " and clinic closure days (each = roster ÷ working days); shorter blocks count by the hour. IDLE = available − booked.",
             "Booked hrs reconcile to Cliniko's Practitioner performance 'Service hours' (physios only, owners excluded).",
             "Online free = slots Cliniko's ONLINE booking offers (review + IA). Online booking only shows a few slots"
             " per physio per day, so this is NOT capacity. It only shows how easy it is to book online.",
             "Blocked categories (Martin's labels): " + "; ".join(f"{k} = {v}" for k, v in CATEGORY_MEANING.items()),
             "Week (Mon) | physio | booked hrs | leave/TOIL hrs | available hrs | FILL % | idle hrs | clubs-protected hrs | admin-protected hrs | online free hrs"]
    for k in weeks_ahead:
        mon = this_mon + timedelta(weeks=k)
        sun = mon + timedelta(days=6)
        lo = datetime.combine(mon, datetime.min.time(), LONDON).astimezone(timezone.utc)
        hi = datetime.combine(mon + timedelta(days=7), datetime.min.time(), LONDON).astimezone(timezone.utc)
        q = [("q[]", f"starts_at:>={lo:%Y-%m-%dT%H:%M:%SZ}"), ("q[]", f"starts_at:<{hi:%Y-%m-%dT%H:%M:%SZ}")]
        booked = defaultdict(list)
        clinic_b = defaultdict(list)   # (clinic, pid) -> booked intervals
        clinic_f = defaultdict(list)   # (clinic, pid) -> free intervals
        blocked = defaultdict(list)
        for ub in phase2.fetch_all("/unavailable_blocks", q):
            s_, e_ = phase2.parse_iso(ub.get("starts_at")), phase2.parse_iso(ub.get("ends_at"))
            if s_ and e_:
                pid_ = phase2.id_from_link(ub.get("practitioner"))
                blocked[pid_].append((s_, e_, block_category(ub.get("notes"))))
        for path in ("/individual_appointments", "/group_appointments"):
            for a in phase2.fetch_all(path, q):
                if a.get("cancelled_at") or a.get("archived_at") or a.get("deleted_at"):
                    continue
                s, e = phase2.parse_iso(a.get("starts_at")), phase2.parse_iso(a.get("ends_at"))
                if s and e:
                    pid_a = phase2.id_from_link(a.get("practitioner"))
                    booked[pid_a].append((s, e))
                    clinic_b[(bnames.get(phase2.id_from_link(a.get("business")), "?"), pid_a)].append((s, e))
        tot_b = tot_f = tot_r = tot_x = tot_l = tot_a = tot_c = tot_ad = 0.0
        team_cat = defaultdict(float)
        for disp in sorted(by_disp):
            b_iv, f_iv, x_iv = [], [], []
            cat_iv = defaultdict(list)
            for pid in by_disp[disp]:
                b_iv += booked.get(pid, [])
                for s_, e_, cat in blocked.get(pid, []):
                    x_iv.append((s_, e_))
                    cat_iv[cat].append((s_, e_))
                for bid in businesses:
                    for rtype in slot_types:
                        try:
                            slots = list(phase2.fetch_all(
                                f"/businesses/{bid}/practitioners/{pid}/appointment_types/{rtype}/available_times",
                                [("from", f"{mon}"), ("to", f"{sun}")]))
                        except RuntimeError:  # 404 = not offered there
                            continue
                        for sl in slots:
                            st = phase2.parse_iso(sl.get("appointment_start"))
                            if st:
                                f_iv.append((st, st + durs[rtype]))
                                clinic_f[(bnames[bid], pid)].append((st, st + durs[rtype]))
            bh, fh, xh = _union_hours(b_iv), _union_hours(f_iv), _union_hours(x_iv)
            tot_x += xh
            for cat, iv in cat_iv.items():
                team_cat[cat] += _union_hours(iv)
            rh = config.weekly_hours_on(disp, mon, sun + timedelta(days=1)) or 0
            wd = max(len(config.work_days(disp) or []) or 5, 1)
            if config.uses_standard_hours(mon) and config.is_standard_hours_member(disp):
                # gross 6.5/day — leave/closures are deducted below, don't double-count
                rh = config.STANDARD_DAILY_HOURS * wd
            per_day = rh / wd
            leave_iv = cat_iv.get("leave", []) + cat_iv.get("toil", [])
            by_day = defaultdict(list)
            for s_, e_ in leave_iv:
                by_day[s_.astimezone(LONDON).date()].append((s_, e_))
            # A day counts as OFF if: a diary leave/TOIL block of ≥4 h, OR it's in the
            # roster leave list (config.TEAM "leave"), OR the clinic is shut
            # (config.CLINIC_CLOSED_DAYS). Shorter diary blocks count by the hour.
            mem = next((m for m in config.TEAM if m["display"] == disp), {})
            wdays = set(config.work_days(disp) or range(5))
            days_off, part = set(), 0.0
            for i_ in range(7):
                d_ = mon + timedelta(days=i_)
                if d_.weekday() not in wdays:
                    continue
                in_roster = any(config._as_date(lv["from"]) <= d_ <= config._as_date(lv.get("to") or lv["from"])
                                for lv in mem.get("leave") or [])
                h_ = _union_hours(by_day.get(d_, []))
                if in_roster or d_ in config.CLINIC_CLOSED_DAYS or h_ >= 4:
                    days_off.add(d_)
                else:
                    part += min(h_, per_day)
            lh = min(len(days_off) * per_day + part, rh)
            av = rh - lh
            ch = _union_hours(cat_iv.get("clubs", []))
            ah = _union_hours(cat_iv.get("admin", []))
            tot_b, tot_f, tot_r = tot_b + bh, tot_f + fh, tot_r + rh
            tot_l, tot_a, tot_c, tot_ad = tot_l + lh, tot_a + av, tot_c + ch, tot_ad + ah
            fill = f"{bh / av * 100:.0f}%" if av else "—"
            lines.append(f"{mon:%d %b} | {disp} | {bh:.1f} | {lh:.1f} | {av:.1f} | {fill} | {av - bh:.1f} | {ch:.1f} | {ah:.1f} | {fh:.1f}")
        fill = f"{tot_b / tot_a * 100:.0f}%" if tot_a else "—"
        lines.append(f"{mon:%d %b} | TEAM (physios) | {tot_b:.1f} | {tot_l:.1f} | {tot_a:.1f} | {fill} | {tot_a - tot_b:.1f} | {tot_c:.1f} | {tot_ad:.1f} | {tot_f:.1f}")
        phys_pids = {p_ for v in by_disp.values() for p_ in v}
        for cname in bnames.values():
            cb = sum(_union_hours(iv) for (c, p_), iv in clinic_b.items() if c == cname and p_ in phys_pids)
            cf = sum(_union_hours(iv) for (c, p_), iv in clinic_f.items() if c == cname and p_ in phys_pids)
            lines.append(f"  {cname} w/c {mon:%d %b}: physio booked {cb:.1f} h | online free slots {cf:.1f} h"
                         " (online only, not capacity)")
        lines.append(f"  Blocks by category w/c {mon:%d %b} (physio hrs): " + "; ".join(
            f"{c} {team_cat[c]:.1f}" for c in ["location note", "leave", "toil", "clubs", "admin", "cpd/meeting",
                                                "break", "pilates", "shift note", "other", "unlabelled"]))
        # Raw block labels are NOT written: some carry patient names/tasks. Categories only.
    return "\n".join(lines)


def ia_access(days=7):
    """How quickly a NEW patient can be seen: bookable '1. Initial Appointment'
    slots over the next `days` days, per clinic, and the earliest one."""
    now = datetime.now(LONDON)
    owners = set(config.EXCLUDE_FROM_MAIN_TEAM)
    itype = config.GENPOP_INITIAL_TYPE_ID
    names = {str(b["id"]): b.get("business_name", "").replace("Elite Physiotherapy ", "")
             for b in phase2.fetch_all("/businesses")}
    pracs = phase2.all_practitioners()
    start = now.date() + timedelta(days=1)
    end = start + timedelta(days=days - 1)
    lines = [f"Bookable '1. Initial Appointment' slots {start:%a %d %b}–{end:%a %d %b} (from tomorrow), physios only:",
             "Clinic | IA slots (distinct start times) | physios offering | earliest slot | slots in next 2 working days"]
    for bid, cname in names.items():
        starts, who = set(), set()
        for pid, p in pracs.items():
            full = f"{p.get('first_name','')} {p.get('last_name','')}".strip()
            disp = config.PRACTITIONER_DISPLAY_NAME.get(full)
            if not p.get("active") or not disp or disp in owners:
                continue
            try:
                sl = list(phase2.fetch_all(
                    f"/businesses/{bid}/practitioners/{pid}/appointment_types/{itype}/available_times",
                    [("from", f"{start}"), ("to", f"{end}")]))
            except RuntimeError:
                continue
            for x in sl:
                st = phase2.parse_iso(x.get("appointment_start"))
                if st:
                    starts.add((st, disp)); who.add(disp)
        ordered = sorted(starts)
        early = ordered[0][0].astimezone(LONDON).strftime("%a %d %b %H:%M") if ordered else "none in window"
        soon_cut = datetime.combine(start + timedelta(days=4 if start.weekday() >= 3 else 2),
                                    datetime.min.time(), LONDON)
        soon = sum(1 for st, _ in ordered if st < soon_cut)
        lines.append(f"{cname} | {len(ordered)} | {len(who)} | {early} | {soon}")
    return "\n".join(lines)


# ---------------------------------------------------------------- organic social (Meta)

PAGE_ID = "142110192527159"        # Elite Physiotherapy FB Page (owned by portfolio 2104…)
IG_ID = "17841402358222016"        # @elitephysio, linked to the Page


def organic_social():
    """Facebook Page + Instagram organic stats, last 28 days vs the 28 before.
    Token META_ORGANIC_TOKEN = EliteReporting system user, read-only scopes."""
    import requests
    tok = os.environ.get("META_ORGANIC_TOKEN")
    if not tok:
        return "META_ORGANIC_TOKEN not set — organic social not available."
    G = "https://graph.facebook.com/v23.0"

    def get(path, t=tok, **p):
        p["access_token"] = t
        j = requests.get(f"{G}/{path}", params=p, timeout=30).json()
        if "error" in j:
            raise RuntimeError(j["error"].get("message", "")[:150])
        return j

    page_tok = next((a["access_token"] for a in get("me/accounts", fields="id,access_token")["data"]
                     if a["id"] == PAGE_ID), tok)
    today = datetime.now(LONDON).replace(hour=0, minute=0, second=0, microsecond=0)
    wins = [("last 28d", today - timedelta(days=28), today),
            ("prior 28d", today - timedelta(days=56), today - timedelta(days=28))]

    def fb_sum(metric, a, b):
        r = get(f"{PAGE_ID}/insights", t=page_tok, metric=metric, period="day",
                since=int(a.timestamp()), until=int(b.timestamp()))
        return sum(v.get("value") or 0 for d in r.get("data", []) for v in d.get("values", [])
                   if isinstance(v.get("value"), (int, float)))

    def ig_total(metric, a, b, **extra):
        r = get(f"{IG_ID}/insights", metric=metric, period="day", metric_type="total_value",
                since=int(a.timestamp()), until=int(b.timestamp()), **extra)
        return (r.get("data") or [{}])[0].get("total_value", {}).get("value")

    fb_metrics = [("post/media views", "page_media_view"), ("post engagements", "page_post_engagements"),
                  ("new followers", "page_daily_follows_unique"), ("Page profile views", "page_views_total")]
    ig_metrics = [("accounts reached", "reach"), ("views", "views"), ("accounts engaged", "accounts_engaged"),
                  ("interactions", "total_interactions"), ("profile visits", "profile_views"),
                  ("link/website taps", "profile_links_taps")]
    lines = [f"Window: last 28 days to {today:%d %b} vs the 28 days before. Organic AND paid views both count "
             "(Meta doesn't split them here), so read alongside Meta Ads spend.",
             "Platform | metric | last 28d | prior 28d | change"]
    for label, m in fb_metrics:
        try:
            a_, b_ = (fb_sum(m, w[1], w[2]) for w in wins)
            lines.append(f"Facebook | {label} | {a_:,} | {b_:,} | {((a_ - b_) / b_ * 100 if b_ else 0):+.0f}%")
        except Exception as e:  # noqa: BLE001
            lines.append(f"Facebook | {label} | ERROR {e}")
    for label, m in ig_metrics:
        try:
            a_, b_ = (ig_total(m, w[1], w[2]) for w in wins)
            chg = f"{((a_ - b_) / b_ * 100):+.0f}%" if a_ is not None and b_ else "—"
            lines.append(f"Instagram | {label} | {a_ if a_ is not None else '—'} | {b_ if b_ is not None else '—'} | {chg}")
        except Exception as e:  # noqa: BLE001
            lines.append(f"Instagram | {label} | ERROR {e}")
    try:
        pg = get(PAGE_ID, t=page_tok, fields="followers_count")
        ig = get(IG_ID, fields="followers_count,media_count")
        lines.append(f"Followers now: Facebook {pg.get('followers_count'):,} | Instagram {ig.get('followers_count'):,}"
                     f" ({ig.get('media_count')} IG posts all-time)")
    except Exception as e:  # noqa: BLE001
        lines.append(f"Followers: ERROR {e}")
    return "\n".join(lines)


# ---------------------------------------------------------------- website (GA4)

GA4_PROPERTY = "562906379"   # elitephysiocookstown.co.uk, tag G-VYN2T6GBY0, live from 6 Nov 2026


def website_traffic():
    """GA4: last 7 days vs the 7 before. Read-only via the dropoff-bot service account (Viewer)."""
    from google.oauth2 import service_account
    from google.auth.transport.requests import AuthorizedSession
    cred = service_account.Credentials.from_service_account_file(
        str(HERE / "service_account.json"), scopes=["https://www.googleapis.com/auth/analytics.readonly"])
    sess = AuthorizedSession(cred)
    url = f"https://analyticsdata.googleapis.com/v1beta/properties/{GA4_PROPERTY}:runReport"
    ranges = [{"startDate": "7daysAgo", "endDate": "yesterday", "name": "last7"},
              {"startDate": "14daysAgo", "endDate": "8daysAgo", "name": "prior7"}]

    def report(dims, mets, limit=10, filt=None):
        body = {"dateRanges": ranges, "dimensions": [{"name": d} for d in dims],
                "metrics": [{"name": m} for m in mets], "limit": limit}
        if filt:
            body["dimensionFilter"] = filt
        r = sess.post(url, json=body, timeout=30)
        r.raise_for_status()
        out = defaultdict(lambda: {"last7": [0] * len(mets), "prior7": [0] * len(mets)})
        for row in r.json().get("rows", []):
            dv = [d["value"] for d in row["dimensionValues"]]
            key, rng = tuple(dv[:-1]), dv[-1]
            out[key][rng] = [float(m["value"]) for m in row["metricValues"]]
        return out

    lines = ["GA4 tag installed 6 Nov 2026 — no history before that. Last 7 days (to yesterday) vs the 7 before."]
    tot = report([], ["sessions", "activeUsers", "engagedSessions"])
    t = tot.get((), {"last7": [0, 0, 0], "prior7": [0, 0, 0]})
    lines.append(f"Totals | sessions {t['last7'][0]:.0f} vs {t['prior7'][0]:.0f} | users {t['last7'][1]:.0f} vs "
                 f"{t['prior7'][1]:.0f} | engaged sessions {t['last7'][2]:.0f} vs {t['prior7'][2]:.0f}")
    lines.append("By channel | sessions last7 | prior7")
    for k, v in sorted(report(["sessionDefaultChannelGroup"], ["sessions"]).items(), key=lambda kv: -kv[1]["last7"][0]):
        lines.append(f"{k[0]} | {v['last7'][0]:.0f} | {v['prior7'][0]:.0f}")
    lines.append("Top pages | views last7 | prior7")
    for k, v in sorted(report(["pagePath"], ["screenPageViews"], 10).items(), key=lambda kv: -kv[1]["last7"][0])[:10]:
        lines.append(f"{k[0]} | {v['last7'][0]:.0f} | {v['prior7'][0]:.0f}")
    try:
        clicks = report(["linkDomain"], ["eventCount"], 10,
                        {"filter": {"fieldName": "eventName", "stringFilter": {"value": "click"}}})
        book = [(k[0], v) for k, v in clicks.items() if "cliniko" in (k[0] or "").lower()]
        lines.append("Clicks out to online booking (Cliniko) | last7 | prior7: " + (
            "; ".join(f"{d} {v['last7'][0]:.0f} | {v['prior7'][0]:.0f}" for d, v in book) or "none recorded"))
    except Exception as e:  # noqa: BLE001
        lines.append(f"Booking clicks: not available ({str(e)[:80]})")
    return "\n".join(lines)


def _safe(fn):
    try:
        return fn()
    except Exception as e:  # noqa: BLE001
        return f"ERROR: {e}"


def main():
    today = datetime.now(LONDON).date()
    outdir = HERE / "data" / "constraint" / today.isoformat()
    outdir.mkdir(parents=True, exist_ok=True)

    parts = [
        f"# Constraint Finder snapshot — pulled {datetime.now(LONDON):%a %d %b %Y %H:%M}",
        "",
        "## A. Live Cliniko — weekly chair time (source: Cliniko /individual_appointments + config.TEAM roster)",
        "Owners (Marty, Julie) take NO extra patients → physio columns are the real supply.",
        "Fill % = booked/delivered hours ÷ rostered available hours (annual leave removed).",
        "Excludes Pilates/group classes and non-clinical types (config.EXCLUDED_FROM_TOTAL_APPTS).",
        "",
        cliniko_weekly(),
        "",
        "## A2. Live Cliniko — diary FILL vs available hours, next 2 weeks (physios only)",
        open_diary(),
        "",
        "## A3. Live Cliniko — ONLINE new-patient access (IA slots online booking offers; reception can book more)",
        ia_access(),
        "",
        "## A4. Organic social — Facebook Page + Instagram (Meta Graph API, read-only)",
        _safe(organic_social),
        "",
        "## A5. Website — Google Analytics 4 (read-only)",
        _safe(website_traffic),
        "",
        "## B. Sheet tabs (as last refreshed by the existing crons)",
        "",
        sheet_sections(),
        "",
        "## C. Fixed reference points (from Martin's plans — cite as 'plan', not data)",
        "- Weekly appt target to end-2026: 268/wk (£51 AOV ex-Pilates); breakeven ~234/wk on open weeks.",
        "- Physio diary targets (floors): team 46 IAs / 285 appts per week.",
        "- Gold standards: util 75–85%, IA rebook ≥85%, drop-off <10%, DNA+CNA <10%, PVA ≥6.",
        "- Hire trigger (growth plan): next-week diary >90% for 4–6 weeks.",
        "- Seasonality: Oct/Nov/Dec run 0.97/0.89/0.65 of Sept; Christmas fortnight is a planned closure.",
    ]
    path = outdir / "snapshot.txt"
    path.write_text("\n".join(parts))
    print(path)


if __name__ == "__main__":
    sys.exit(main())
