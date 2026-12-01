"""Weekly Marketing Scorecard tab on the drop-off tracker (owners-only sheet).

Built 2026-11-06 when Laura (freelance social media manager) started posting and
running Meta ads from the weekend of 7–8 Nov 2026. One row per Sun–Sat week (same
weeks as the bookings sheet), a 12-week baseline before Laura, and averages that
compare her period with that baseline.

Sources (all read-only):
  Ads      Meta Marketing API, ad account 164830011 (META_ACCESS_TOKEN)
  Organic  Facebook Page + Instagram via META_ORGANIC_TOKEN (EliteReporting)
  Leads /  "Elite Physio — New Patient Bookings" sheet: Funnel + Dashboard tabs
  IAs      (Dashboard has per-clinic weekly sections)
  Website  GA4 property 562906379 (tag live from 6 Nov 2026 — blank before)

Usage:
  venv/bin/python marketing_scorecard.py           preview (prints rows)
  venv/bin/python marketing_scorecard.py --write   rebuild the "Marketing Scorecard" tab
"""

import json
import os
import sys
import warnings
from collections import defaultdict
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

warnings.filterwarnings("ignore")
HERE = Path(__file__).resolve().parent
from dotenv import load_dotenv
load_dotenv(HERE / ".env", override=True)

import gspread
import requests
import config

LONDON = ZoneInfo("Europe/London")
TAB = "Marketing Scorecard"
LAURA_START = date(2026, 11, 8)          # first Sun–Sat week of Laura's posting/ads
BASELINE_WEEKS = 12
G = "https://graph.facebook.com/v23.0"
PAGE_ID = "142110192527159"
IG_ID = "17841402358222016"
GA4_PROPERTY = "562906379"


def sunday_on_or_before(d):
    return d - timedelta(days=(d.weekday() + 1) % 7)


def wc(d):
    return f"W/C {d:%d %b %Y}"


# ------------------------------------------------------------------ bookings sheet

def bookings_weekly(gc):
    sh = gc.open_by_key(config.BOOKINGS_SPREADSHEET_ID)
    import sheets_retry
    out = defaultdict(dict)

    def section(values, title, cols):
        start = next((i for i, r in enumerate(values) if r and r[0].strip() == title), None)
        if start is None:
            return
        hdr_i = next(i for i in range(start, len(values)) if values[i] and values[i][0].strip() == "Period")
        hdr = [c.strip() for c in values[hdr_i]]
        for r in values[hdr_i + 1:]:
            if not r or not r[0].startswith("W/C"):
                break
            for src, dst in cols.items():
                if src in hdr:
                    out[r[0].strip()][dst] = r[hdr.index(src)]

    dash = sheets_retry.gs_retry(sh.worksheet("Dashboard").get_values, "Dashboard read")
    section(dash, "BY WEEK (Sunday-Saturday)", {
        "Total IAs": "ias", "Brand New": "brand_new", "Online": "online",
        "Phone / Walk-in": "phone", "Meta Ad Leads": "meta_leads_sheet", "Meta Ad Booked": "meta_booked"})
    for clinic in ("COOKSTOWN", "MAGHERA", "OMAGH"):
        section(dash, f"BY WEEK — {clinic}", {"Total IAs": f"ias_{clinic.lower()}"})
    fun = sheets_retry.gs_retry(sh.worksheet("Funnel").get_values, "Funnel read")
    hdr_i = next(i for i, r in enumerate(fun) if r and r[0].strip() == "Period")
    hdr = [c.strip() for c in fun[hdr_i]]
    for r in fun[hdr_i + 1:]:
        if not r or not r[0].startswith("W/C"):
            break
        out[r[0].strip()]["leads"] = r[hdr.index("Leads")]
    return out


# ------------------------------------------------------------------ social DMs + inbox (16 Nov 2026)

def social_weekly(gc):
    """Leads tab rows with Lead Source 'Social DM' (comments/DMs Julie logs) per Sun–Sat week,
    plus Julie's Friday inbox tally (data/content/<Monday>/inbox_tally.json, via the Content Coach)."""
    import json
    import sheets_retry
    out = defaultdict(dict)
    vals = sheets_retry.gs_retry(
        gc.open_by_key(config.LEADS_SPREADSHEET_ID).worksheet("Leads").get_values, "Leads read")
    h = [c.strip() for c in vals[0]]
    iD, iS, iT = h.index("Date"), h.index("Lead Source"), h.index("Status")
    for r in vals[1:]:
        r = r + [""] * (len(h) - len(r))
        if r[iS].strip() != "Social DM":
            continue
        d = None
        for f in ("%d/%m/%y", "%d/%m/%Y", "%Y-%m-%d"):
            try:
                d = datetime.strptime(r[iD].strip(), f).date()
                break
            except ValueError:
                pass
        if not d:
            continue
        k = wc(sunday_on_or_before(d))
        out[k]["social_leads"] = out[k].get("social_leads", 0) + 1
        if r[iT].strip().lower() == "booked":
            out[k]["social_booked"] = out[k].get("social_booked", 0) + 1
    for f in (HERE / "data" / "content").glob("*/inbox_tally.json"):
        try:
            mon = date.fromisoformat(f.parent.name)
            t = json.loads(f.read_text())
        except Exception:
            continue
        k = wc(sunday_on_or_before(mon))
        if t.get("conversations") is not None:
            out[k]["inbox_convos"] = t["conversations"]
        if t.get("offered") is not None:
            out[k]["inbox_offered"] = t["offered"]
    return out


# ------------------------------------------------------------------ Meta ads

def ads_weekly(first_sun, last_sat):
    tok = os.environ.get("META_ACCESS_TOKEN")
    acct = os.environ.get("META_AD_ACCOUNT_ID", "164830011").replace("act_", "")
    out = {}
    if not tok:
        return out
    r = requests.get(f"{G}/act_{acct}/insights", timeout=60, params={
        "access_token": tok, "time_increment": 7, "fields": "spend,actions,reach",
        "time_range": json.dumps({"since": first_sun.isoformat(), "until": last_sat.isoformat()})}).json()
    for x in r.get("data", []):
        d = date.fromisoformat(x["date_start"])
        leads = sum(int(a.get("value", 0)) for a in x.get("actions", []) if a.get("action_type") == "lead")
        out[wc(d)] = {"spend": float(x.get("spend") or 0), "meta_leads": leads, "ad_reach": int(x.get("reach") or 0)}
    return out


# ------------------------------------------------------------------ organic social

def organic_weekly(weeks):
    tok = os.environ.get("META_ORGANIC_TOKEN")
    out = defaultdict(dict)
    if not tok:
        return out

    def get(path, t=tok, **p):
        p["access_token"] = t
        j = requests.get(f"{G}/{path}", params=p, timeout=60).json()
        if "error" in j:
            raise RuntimeError(j["error"].get("message", "")[:120])
        return j
    page_tok = next(a["access_token"] for a in get("me/accounts", fields="id,access_token")["data"]
                    if a["id"] == PAGE_ID)

    def ts(d):
        return int(datetime(d.year, d.month, d.day, tzinfo=LONDON).timestamp())
    since, until = weeks[0], weeks[-1] + timedelta(days=7)
    for key, metric in (("fb_views", "page_media_view"), ("fb_engagements", "page_post_engagements"),
                        ("fb_new_follows", "page_daily_follows_unique"), ("fb_page_views", "page_views_total")):
        # Page insights reject any range over 93 days ("Invalid parameter"), so chunk it.
        try:
            lo = since
            while lo < until:
                hi = min(lo + timedelta(days=89), until)
                r = get(f"{PAGE_ID}/insights", t=page_tok, metric=metric, period="day", since=ts(lo), until=ts(hi))
                for d in r.get("data", []):
                    for v in d.get("values", []):
                        day = datetime.fromisoformat(v["end_time"].replace("+0000", "+00:00")).astimezone(LONDON).date() - timedelta(days=1)
                        if day < lo:
                            continue      # day belongs to the previous chunk (windows share an edge)
                        w = wc(sunday_on_or_before(day))
                        if isinstance(v.get("value"), (int, float)):
                            out[w][key] = out[w].get(key, 0) + v["value"]
                lo = hi
        except Exception as e:  # noqa: BLE001
            print(f"  WARN FB {metric}: {e}")
    for w0 in weeks:
        for key, metric in (("ig_reach", "reach"), ("ig_views", "views"), ("ig_interactions", "total_interactions"),
                            ("ig_profile_visits", "profile_views"), ("ig_link_taps", "profile_links_taps")):
            try:
                r = get(f"{IG_ID}/insights", metric=metric, period="day", metric_type="total_value",
                        since=ts(w0), until=ts(min(w0 + timedelta(days=7), date.today())))
                v = (r.get("data") or [{}])[0].get("total_value", {}).get("value")
                if v is not None:
                    out[wc(w0)][key] = v
            except Exception as e:  # noqa: BLE001
                print(f"  WARN IG {metric} {w0}: {e}")
    return out


# ------------------------------------------------------------------ website (GA4)

def website_weekly(first_sun):
    out = defaultdict(dict)
    try:
        from google.oauth2 import service_account
        from google.auth.transport.requests import AuthorizedSession
        cred = service_account.Credentials.from_service_account_file(
            str(HERE / "service_account.json"), scopes=["https://www.googleapis.com/auth/analytics.readonly"])
        s = AuthorizedSession(cred)
        url = f"https://analyticsdata.googleapis.com/v1beta/properties/{GA4_PROPERTY}:runReport"
        rng = [{"startDate": max(first_sun, date(2026, 11, 6)).isoformat(), "endDate": "today"}]
        r = s.post(url, json={"dateRanges": rng, "dimensions": [{"name": "date"}],
                              "metrics": [{"name": "sessions"}, {"name": "activeUsers"}]}, timeout=30).json()
        for row in r.get("rows", []):
            d = datetime.strptime(row["dimensionValues"][0]["value"], "%Y%m%d").date()
            w = wc(sunday_on_or_before(d))
            out[w]["web_sessions"] = out[w].get("web_sessions", 0) + int(row["metricValues"][0]["value"])
        r = s.post(url, json={"dateRanges": rng, "dimensions": [{"name": "date"}, {"name": "linkDomain"}],
                              "metrics": [{"name": "eventCount"}],
                              "dimensionFilter": {"filter": {"fieldName": "eventName",
                                                             "stringFilter": {"value": "click"}}}}, timeout=30).json()
        for row in r.get("rows", []):
            if "cliniko" not in row["dimensionValues"][1]["value"].lower():
                continue
            d = datetime.strptime(row["dimensionValues"][0]["value"], "%Y%m%d").date()
            w = wc(sunday_on_or_before(d))
            out[w]["web_book_clicks"] = out[w].get("web_book_clicks", 0) + int(row["metricValues"][0]["value"])
    except Exception as e:  # noqa: BLE001
        print(f"  WARN GA4: {e}")
    return out


# ------------------------------------------------------------------ build

COLUMNS = [
    # (key, header, kind)  kind: int / money / pct-derived
    ("phase", "Phase", "text"),
    ("spend", "Ad spend £", "money"),
    ("meta_leads", "Meta leads (Meta count)", "int"),
    ("cpl", "Cost per lead £", "money"),
    ("meta_booked", "Meta leads booked", "int"),
    ("ad_reach", "Ad reach", "int"),
    ("fb_views", "FB views", "int"),
    ("fb_engagements", "FB engagements", "int"),
    ("fb_new_follows", "FB new followers", "int"),
    ("fb_page_views", "FB Page visits", "int"),
    ("ig_reach", "IG accounts reached", "int"),
    ("ig_views", "IG views", "int"),
    ("ig_interactions", "IG interactions", "int"),
    ("ig_profile_visits", "IG profile visits", "int"),
    ("ig_link_taps", "IG link taps", "int"),
    ("leads", "All leads (enquiries)", "int"),
    ("inbox_convos", "Inbox conversations (Julie's tally)", "int"),
    ("inbox_offered", "Inbox: offered a booking", "int"),
    ("social_leads", "Social DM leads", "int"),
    ("social_booked", "Social DM leads booked", "int"),
    ("ias", "IAs booked (all)", "int"),
    ("brand_new", "Brand-new patients", "int"),
    ("online", "Booked online", "int"),
    ("ias_cookstown", "IAs Cookstown", "int"),
    ("ias_maghera", "IAs Maghera", "int"),
    ("ias_omagh", "IAs Omagh", "int"),
    ("web_sessions", "Website sessions", "int"),
    ("web_book_clicks", "Website → book clicks", "int"),
]
AVG_KEYS = [k for k, _, kind in COLUMNS if kind != "text"]


def _num(v):
    if v in (None, ""):
        return None
    try:
        return float(str(v).replace("£", "").replace(",", "").replace("%", ""))
    except ValueError:
        return None


def build():
    today = datetime.now(LONDON).date()
    this_sun = sunday_on_or_before(today)
    first = LAURA_START - timedelta(weeks=BASELINE_WEEKS)
    weeks = []
    d = first
    while d <= this_sun:
        weeks.append(d)
        d += timedelta(days=7)
    gc = gspread.service_account(str(HERE / "service_account.json"))
    print("Reading bookings sheet…")
    bk = bookings_weekly(gc)
    print("Reading Social DM leads + inbox tally…")
    soc = social_weekly(gc)
    print("Reading Meta ads…")
    ads = ads_weekly(first, this_sun + timedelta(days=6))
    print("Reading Facebook/Instagram…")
    org = organic_weekly(weeks)
    print("Reading GA4…")
    web = website_weekly(first)

    rows = {}
    for w0 in weeks:
        k = wc(w0)
        rec = {}
        for src in (bk.get(k, {}), soc.get(k, {}), ads.get(k, {}), org.get(k, {}), web.get(k, {})):
            for kk, vv in src.items():
                n = _num(vv)
                if n is not None:
                    rec[kk] = n
        if rec.get("spend") and rec.get("meta_leads"):
            rec["cpl"] = rec["spend"] / rec["meta_leads"]
        rec["phase"] = ("Laura" if w0 >= LAURA_START else "Baseline") + (" (part week)" if w0 == this_sun else "")
        rows[k] = rec

    def avg(keys):
        res = {}
        for c in AVG_KEYS:
            vals = [rows[k][c] for k in keys if c in rows[k]]
            if c == "cpl":
                sp = sum(rows[k].get("spend", 0) for k in keys)
                ld = sum(rows[k].get("meta_leads", 0) for k in keys)
                res[c] = sp / ld if ld else None
            else:
                res[c] = sum(vals) / len(vals) if vals else None
        return res
    full = [wc(w) for w in weeks if w != this_sun]
    base_keys = [k for k in full if k in {wc(w) for w in weeks if w < LAURA_START}]
    laura_keys = [k for k in full if k not in base_keys]
    last4 = full[-4:]
    return weeks, rows, avg(base_keys), avg(laura_keys), avg(last4), laura_keys, last4, this_sun


def fmt(v, kind):
    if v is None:
        return ""
    if kind == "money":
        return f"£{v:,.2f}"
    if kind == "int":
        return f"{v:,.0f}" if abs(v) >= 10 else f"{v:,.1f}".rstrip("0").rstrip(".")
    return str(v)


def to_grid(weeks, rows, base, laura, last4, laura_keys, last4_keys, this_sun):
    now = datetime.now(LONDON)
    hdr = ["Week (Sun–Sat)"] + [h for _, h, _ in COLUMNS]
    g = [["Marketing Scorecard — Laura (social media) vs the 12 weeks before"],
         [f"Last updated: {now:%Y-%m-%d %H:%M}  ·  Laura's first week = W/C {LAURA_START:%d %b %Y}  ·  "
          f"Baseline = the {BASELINE_WEEKS} weeks before  ·  Owners only (sheet holds patient data)"],
         [],
         ["SUMMARY (weekly averages; full weeks only)"], hdr]

    def avg_row(label, a):
        return [label] + ["" if k == "phase" else fmt(a.get(k), kind) for k, _, kind in COLUMNS]

    def chg_row(label, a):
        r = [label]
        for k, _, kind in COLUMNS:
            if k == "phase":
                r.append("")
                continue
            b, x = base.get(k), a.get(k)
            r.append(f"{(x - b) / b * 100:+.0f}%" if b and x is not None else "")
        return r
    g.append(avg_row(f"Baseline avg ({len([w for w in weeks if w < LAURA_START and w != this_sun])} full wks)", base))
    g.append(avg_row(f"Laura avg ({len(laura_keys)} wks)" if laura_keys else "Laura avg (no full week yet)", laura))
    g.append(chg_row("Laura vs baseline", laura) if laura_keys else ["Laura vs baseline", "first full week ends Sat 14 Nov"])
    g.append(avg_row("Last 4 full weeks avg", last4))
    g.append(chg_row("Last 4 wks vs baseline", last4))
    g += [[], ["BY WEEK (newest first)"], hdr]
    for w0 in reversed(weeks):
        k = wc(w0)
        rec = rows[k]
        g.append([k] + [rec.get("phase", "") if c == "phase" else fmt(rec.get(c), kind) for c, _, kind in COLUMNS])
    g += [[], ["How to read this"],
          ["• Ads = Meta ad account 164830011 (lead ads). Golf ads run in a separate account and aren't here."],
          ["• Meta leads booked comes from the bookings sheet's Meta Ad Booked column (counted from Sep 2026). "
           "Full lead→IA→revenue detail stays on the Meta Ads tab."],
          ["• FB/IG views can include paid boosts — read alongside ad spend. IG link taps = taps on the bio link."],
          ["• IAs / leads use the bookings sheet's Sun–Sat weeks. Current week is partial (bookings still landing)."],
          ["• Inbox conversations = Julie's Friday tally of comments/DMs that became a two-way chat. Social DM leads = "
           "Leads tab rows with Lead Source 'Social DM' (by enquiry date); booked = Status 'booked'. Both start 16 Nov 2026, "
           "so there's no baseline: judge them on their own trend (content → conversation → patient)."],
          ["• Website (GA4) was installed 6 Nov 2026 — no baseline before Laura. Judge it on its own trend."],
          ["• Two things change at the same time as Laura: ads move to Cookstown from 7–8 Nov, and Nov–Dec is "
           "seasonally quieter (Nov ≈ 0.89 of Sept, Dec ≈ 0.65; Christmas closure 24–31 Dec). "
           "So a flat IA count in Dec can still be a good result."],
          ["• Built by marketing_scorecard.py; refreshed each Monday by the Constraint Finder run."]]
    return g


def main():
    weeks, rows, base, laura, last4, lk, l4, this_sun = build()
    grid = to_grid(weeks, rows, base, laura, last4, lk, l4, this_sun)
    if "--write" not in sys.argv:
        for r in grid[:20]:
            print(" | ".join(str(c) for c in r))
        print("(preview — run with --write to update the tab)")
        return
    import phase1_fetch
    sh = gspread.service_account(str(HERE / "service_account.json")).open_by_key(
        config.SPREADSHEET_URL.split("/d/")[1].split("/")[0])
    phase1_fetch.write_tab_atomically(sh, TAB, grid, rows=200, cols=len(grid[4]) + 1)
    print(f"Wrote {TAB}: {len(weeks)} weeks.")


if __name__ == "__main__":
    main()
