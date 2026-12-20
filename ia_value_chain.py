"""IAs Performed for the Go-To Hub value chain (Martin 2026-12-20).

Rule (config.VALUE_CHAIN_*):
  * Initial Appt / Omagh offer / Club IA / PHI IA / ACL IA  -> always an IA.
  * Consults (Club Consultation, Ultrasound, Injection, Injury Update, Sports &
    MSK consult, Profilings, Lab 60) count ONLY if they open a new episode of
    care: no attended care in the 6 weeks BEFORE, and an attended review /
    follow-up / IA within 4 weeks AFTER.
  * One IA per episode: a consult within 6 weeks of an IA (or of a consult already
    counted) is the same episode and is not counted again.
Only attended appointments count (not cancelled, not DNA).

A consult is PENDING until its 4-week window closes, so recent weeks can rise
(never fall) as follow-ups land. A week is SETTLED once nothing in it is pending.

    python ia_value_chain.py [weeks]     # print the last N weeks (default 12)
"""
import sys
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import config
import phase2

LONDON = ZoneInfo("Europe/London")
ATTENDED_BUFFER_H = 3   # an appointment that started <3h ago isn't "attended" yet


def completed_week_mondays(n, now=None):
    """Monday 00:00 (London) of the last n COMPLETED Mon–Sun weeks, newest first."""
    now = now or datetime.now(LONDON)
    today = now.replace(hour=0, minute=0, second=0, microsecond=0)
    last_sunday = today - timedelta(days=(today.weekday() + 1) % 7)
    monday = last_sunday - timedelta(days=6)
    return [monday - timedelta(days=7 * i) for i in range(n)]


def _pull(start_utc, end_utc):
    """Every appointment in [start, end): live (incl. DNA) + cancelled, by id."""
    s = start_utc.strftime("%Y-%m-%dT%H:%M:%SZ")
    e = end_utc.strftime("%Y-%m-%dT%H:%M:%SZ")
    base = [("q[]", f"starts_at:>={s}"), ("q[]", f"starts_at:<{e}")]
    by_id = {}
    for extra in ([], [("q[]", "cancelled_at:?")]):
        for a in phase2.fetch_all("/individual_appointments", base + extra):
            by_id[str(a["id"])] = a
    return by_id


def classify(appts, now_utc):
    """-> list of (start_utc, status) for every attended IA-ish appointment.
    status: 'core' | 'consult_yes' | 'consult_pending' | 'consult_no'."""
    care = config.VALUE_CHAIN_ALWAYS_IA_TYPE_IDS | config.VALUE_CHAIN_EPISODE_OPENER_TYPE_IDS
    always, consults = config.VALUE_CHAIN_ALWAYS_IA_TYPE_IDS, config.VALUE_CHAIN_CONSULT_TYPE_IDS
    prior_d = timedelta(days=config.VALUE_CHAIN_PRIOR_CARE_DAYS)
    follow_d = timedelta(days=config.VALUE_CHAIN_FOLLOWUP_DAYS)
    by_pat = defaultdict(list)
    for a in appts.values():
        if a.get("cancelled_at") or a.get("did_not_arrive") or a.get("deleted_at"):
            continue
        s = phase2.parse_iso(a.get("starts_at"))
        pid = phase2.id_from_link(a.get("patient"))
        if s is None or pid is None or s > now_utc - timedelta(hours=ATTENDED_BUFFER_H):
            continue
        by_pat[pid].append((s, phase2.id_from_link(a.get("appointment_type"))))
    out = []
    for lst in by_pat.values():
        lst.sort()
        counted = []   # starts of IAs / qualifying consults already credited
        for i, (s, t) in enumerate(lst):
            if t in always:
                counted.append(s)
                out.append((s, "core"))
            elif t in consults:
                if any(s - prior_d <= s2 < s and t2 in care for s2, t2 in lst[:i]):
                    out.append((s, "consult_no"))          # already in active care
                elif any(s - prior_d <= c < s for c in counted):
                    out.append((s, "consult_no"))          # same episode as one counted
                elif any(s < s2 <= s + follow_d and t2 in care for s2, t2 in lst[i + 1:]):
                    counted.append(s)
                    out.append((s, "consult_yes"))
                elif now_utc < s + follow_d:
                    out.append((s, "consult_pending"))
                else:
                    out.append((s, "consult_no"))          # nothing followed
    return out


def value_chain_ias_for_ranges(ranges, now=None):
    """{(start, end): {"core", "consults", "pending", "total", "settled"}} for each
    (start, end-exclusive) pair of tz-aware datetimes. ONE bulk pull covers every
    range plus the look-back / follow-up windows."""
    now = now or datetime.now(LONDON)
    now_utc = now.astimezone(timezone.utc)
    lo = min(r[0] for r in ranges).astimezone(timezone.utc) - timedelta(days=config.VALUE_CHAIN_PRIOR_CARE_DAYS)
    hi = max(r[1] for r in ranges).astimezone(timezone.utc) + timedelta(days=config.VALUE_CHAIN_FOLLOWUP_DAYS)
    hi = min(hi, now_utc + timedelta(days=1))
    rows = classify(_pull(lo, hi), now_utc)
    res = {}
    for r in ranges:
        s0, s1 = r[0].astimezone(timezone.utc), r[1].astimezone(timezone.utc)
        inr = [st for s, st in rows if s0 <= s < s1]
        core = inr.count("core")
        yes = inr.count("consult_yes")
        pend = inr.count("consult_pending")
        res[r] = {"core": core, "consults": yes, "pending": pend,
                  "total": core + yes, "settled": pend == 0}
    return res


def weekly_value_chain_ias(mondays, now=None):
    """{monday: {...}} for the given Mondays (London midnight) — see
    value_chain_ias_for_ranges."""
    res = value_chain_ias_for_ranges([(m, m + timedelta(days=7)) for m in mondays], now)
    return {m: res[(m, m + timedelta(days=7))] for m in mondays}


if __name__ == "__main__":
    n = int(sys.argv[1]) if len(sys.argv) > 1 else 12
    ms = completed_week_mondays(n)
    r = weekly_value_chain_ias(ms)
    print("W/C          total  core  consults  pending")
    for m in ms:
        v = r[m]
        print(f"{m:%d %b %Y}   {v['total']:4}  {v['core']:4}  {v['consults']:7}  {v['pending']:6}"
              + ("" if v["settled"] else "   (provisional)"))
