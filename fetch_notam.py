#!/usr/bin/env python3
"""
JFI Briefing Wall — NOTAM fetcher.

Calls the ICAO API Data Service "Realtime NOTAMS" endpoint ONCE for all the
aerodromes / FIR in NOTAM_LOCATIONS and writes data/notams.json, which the
dashboard reads (same pattern as the METAR cache).

The ICAO key is embedded below (like the OpenWeatherMap / Windy keys in index.html).
It is only ever used by this script inside GitHub Actions — never by visitors'
browsers — so one run = one call, however many people open the dashboard.
A GitHub secret named ICAO_API_KEY, if present, takes priority over the embedded key.

Protecting the small free allowance (25 calls):
  If ICAO answers "Invalid API Call" (endpoint withdrawn/changed) or "Reach call limit"
  (allowance used up), the script records that in data/notams.json and the DAILY
  scheduled run stops calling ICAO. Pressing "Run workflow" by hand always tries again.

Optional environment overrides
  ICAO_API_KEY     key (GitHub secret) — overrides the embedded key
  NOTAM_LOCATIONS  comma separated ICAO codes (max 10 recommended)
  ICAO_API_BASE    default https://dataservices.icao.int/api
  NOTAM_OUT        default data/notams.json
"""
import datetime as dt
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request

EMBEDDED_ICAO_KEY = "4d7c1b52-1584-4d45-981a-1b83da8fbf53"
# VECF = Kolkata FIR (danger areas, exercises, nav warnings) + 9 aerodromes around VEDK
DEFAULT_LOCATIONS = "VECF,VEDK,VEDO,VEDG,VEDB,VEBK,VERC,VEGY,VEPT,VECC"
BASE = (os.environ.get("ICAO_API_BASE") or "https://dataservices.icao.int/api").rstrip("/")
OUT = os.environ.get("NOTAM_OUT") or "data/notams.json"

MONTHS = {m: i for i, m in enumerate("JAN FEB MAR APR MAY JUN JUL AUG SEP OCT NOV DEC".split(), 1)}


def iso(d):
    return d.strftime("%Y-%m-%dT%H:%M:%SZ") if d else None


def parse_notam_time(s):
    """YYMMDDHHMM (item B/C) -> datetime UTC; also accepts ISO strings from the API."""
    if not s:
        return None
    s = str(s).strip()
    m = re.match(r"^(\d{2})(\d{2})(\d{2})(\d{2})(\d{2})$", s)
    if m:
        y, mo, d, h, mi = map(int, m.groups())
        try:
            return dt.datetime(2000 + y, mo, d, h, mi, tzinfo=dt.timezone.utc)
        except ValueError:
            return None
    for fmt in ("%Y-%m-%dT%H:%M:%S.%fZ", "%Y-%m-%dT%H:%M:%SZ", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S", "%m/%d/%Y %H%M"):
        try:
            return dt.datetime.strptime(s, fmt).replace(tzinfo=dt.timezone.utc)
        except ValueError:
            pass
    m = re.match(r"^(\d{2})\s+([A-Z]{3})\s+(\d{2})(\d{2})\s+(\d{4})$", s.upper())   # 13 DEC 0930 2026
    if m and m.group(2) in MONTHS:
        return dt.datetime(int(m.group(5)), MONTHS[m.group(2)], int(m.group(1)), int(m.group(3)), int(m.group(4)), tzinfo=dt.timezone.utc)
    return None


def parse_limit(s):
    """Item F/G or Q-line level -> feet (GND = 0, UNL = 99999)."""
    if s is None:
        return None
    s = str(s).strip().upper().replace(" ", "")
    if s in ("GND", "SFC", "0"):
        return 0
    if s in ("UNL", "UNLTD"):
        return 99999
    m = re.match(r"^FL(\d{2,3})$", s)
    if m:
        return int(m.group(1)) * 100
    m = re.match(r"^(\d+)(FT|M)?(AMSL|AGL|MSL|SFC)?$", s)
    if m:
        v = int(m.group(1))
        return round(v * 3.28084) if m.group(2) == "M" else v
    return None


def parse_raw(raw):
    """Pull the Q-line and items A–G out of an ICAO-format NOTAM text."""
    r = {}
    txt = raw.replace("\r", "")
    q = re.search(r"Q\)\s*([A-Z]{4})/(Q[A-Z]{4})/[^/]*/[^/]*/[^/]*/(\d{3})/(\d{3})/(\d{4}[NS]\d{5}[EW])(\d{3})?", txt)
    if q:
        r["fir"], r["qcode"] = q.group(1), q.group(2)
        r["lower"], r["upper"] = int(q.group(3)) * 100, int(q.group(4)) * 100
        c = re.match(r"(\d{2})(\d{2})([NS])(\d{3})(\d{2})([EW])", q.group(5))
        lat = int(c.group(1)) + int(c.group(2)) / 60
        lon = int(c.group(4)) + int(c.group(5)) / 60
        r["lat"] = round(-lat if c.group(3) == "S" else lat, 4)
        r["lon"] = round(-lon if c.group(6) == "W" else lon, 4)
        if q.group(6):
            r["r"] = int(q.group(6))
    items = {}
    for m in re.finditer(r"(?:^|\s)([A-G])\)\s*(.*?)(?=\s[A-G]\)\s|\Z)", txt, re.S):
        items[m.group(1)] = m.group(2).strip()
    if txt.strip().startswith("(") and items:                    # drop the closing bracket of a bracketed NOTAM
        last = list(items)[-1]
        items[last] = re.sub(r"\)\s*$", "", items[last]).strip()
    if "A" in items:
        r["loc"] = items["A"].split()[0]
    if "B" in items:
        r["start"] = parse_notam_time(items["B"][:10])
    if "C" in items:
        c = items["C"].upper()
        if c.startswith("PERM"):
            r["perm"] = True
        else:
            r["end"] = parse_notam_time(c[:10])
            r["est"] = "EST" in c
    if "D" in items:
        r["sched"] = re.sub(r"\s+", " ", items["D"])
    if "E" in items:
        r["text"] = items["E"].strip()
    if "F" in items:
        r["lower"] = parse_limit(items["F"])
    if "G" in items:
        r["upper"] = parse_limit(items["G"])
    head = re.match(r"^\(?\s*([A-Z]\d{3,4}/\d{2})", txt.strip())
    if head:
        r["id"] = head.group(1)
    return r


def normalise(n):
    raw = str(n.get("all") or n.get("raw") or n.get("message") or "")
    p = parse_raw(raw)
    start = p.get("start") or parse_notam_time(n.get("startdate"))
    end = p.get("end") or parse_notam_time(n.get("enddate"))
    perm = bool(p.get("perm"))
    if not perm and start and end and (end - start).days > 365 * 50:     # the API encodes PERM as start + 100 years
        perm, end = True, None
    if p.get("lower") == 0 and p.get("upper") == 99900:
        p["upper"] = 99999
    return {
        "id": p.get("id") or str(n.get("id") or "").strip(),
        "loc": (p.get("loc") or n.get("location") or "").strip().upper(),
        "fir": p.get("fir"),
        "qcode": p.get("qcode") or (n.get("Qcode") and "Q" + str(n.get("Qcode")).upper().lstrip("Q")) or None,
        "start": iso(start),
        "end": None if perm else iso(end),
        "perm": perm,
        "est": bool(p.get("est")),
        "sched": p.get("sched"),
        "lat": p.get("lat"), "lon": p.get("lon"), "r": p.get("r"),
        "lower": p.get("lower"), "upper": p.get("upper"),
        "text": p.get("text") or str(n.get("message") or "").strip(),
        "raw": raw.strip(),
    }


class FatalApiError(RuntimeError):
    """ICAO refused the call in a way that will repeat (endpoint gone, allowance used up, bad key)."""


FATAL = re.compile(r"invalid api call|reach call limit|quota.?exceed|invalid api key|invalid key|api key.*(invalid|expired)", re.I)


def fetch(key, locations):
    params = {"api_key": key, "format": "json", "locations": ",".join(locations)}
    crit = os.environ.get("NOTAM_CRITICALITY", "").strip()
    if crit:
        params["criticality"] = crit
    req = urllib.request.Request(
        f"{BASE}/notams-realtime-list?{urllib.parse.urlencode(params)}",
        headers={"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36 JFI-Briefing-Wall",
                 "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            body, ctype, status = r.read().decode("utf-8", "replace"), r.headers.get("Content-Type", ""), r.status
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", "replace")
        msg = f"HTTP {e.code}: {body.strip()[:200] or e.reason}"
        if FATAL.search(body):
            raise FatalApiError(msg)
        raise RuntimeError(msg)
    if FATAL.search(body[:500]):
        raise FatalApiError(f"HTTP {status}: {body.strip()[:200]}")
    if "text/html" in ctype.lower():
        raise RuntimeError("ICAO returned a web page instead of data (possibly a bot check) — try again later")
    try:
        data = json.loads(body)
    except json.JSONDecodeError:
        raise RuntimeError("API did not return JSON: " + body[:200])
    if isinstance(data, dict):
        for k in ("data", "notams", "results", "items"):
            if isinstance(data.get(k), list):
                return data[k]
        text = json.dumps(data)[:300]
        if FATAL.search(text):
            raise FatalApiError("API error: " + text)
        raise RuntimeError("API error: " + text)
    if not isinstance(data, list):
        raise RuntimeError("unexpected API response")
    return data


def load_previous():
    try:
        with open(OUT, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def write_out(out):
    os.makedirs(os.path.dirname(OUT) or ".", exist_ok=True)
    tmp = OUT + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=1)
    os.replace(tmp, OUT)


def main():
    key = (os.environ.get("ICAO_API_KEY") or "").strip() or EMBEDDED_ICAO_KEY
    locations = [x.strip().upper() for x in (os.environ.get("NOTAM_LOCATIONS") or DEFAULT_LOCATIONS).split(",") if x.strip()]
    prev = load_previous()
    scheduled = os.environ.get("GITHUB_EVENT_NAME") == "schedule"
    if scheduled and prev and prev.get("halted"):
        print("Skipped: the last call was refused by ICAO (" + str(prev.get("error")) + ").\n"
              "Scheduled runs stay paused to save the free calls. Press 'Run workflow' to try again.")
        return 0
    try:
        items = fetch(key, locations)
    except FatalApiError as e:
        print(f"NOTAM fetch refused by ICAO: {e}", file=sys.stderr)
        out = prev if isinstance(prev, dict) and isinstance(prev.get("notams"), list) else {"generated": None, "notams": [], "count": 0}
        out.update({"halted": True, "error": str(e), "error_at": iso(dt.datetime.now(dt.timezone.utc)),
                    "source": "ICAO API Data Service — Realtime NOTAMs", "locations": locations})
        write_out(out)       # committed by the workflow so the dashboard can show the reason
        return 1
    except Exception as e:   # temporary problem: keep the previous file untouched
        print(f"NOTAM fetch failed: {e}", file=sys.stderr)
        return 1
    seen, notams = set(), []
    for n in items:
        if not isinstance(n, dict):
            continue
        x = normalise(n)
        k = (x["id"], x["loc"])
        if k in seen:
            continue
        seen.add(k)
        notams.append(x)
    notams.sort(key=lambda x: (x["loc"], x["start"] or ""))
    write_out({
        "generated": iso(dt.datetime.now(dt.timezone.utc)),
        "source": "ICAO API Data Service — Realtime NOTAMs",
        "locations": locations,
        "count": len(notams),
        "notams": notams,
    })
    print(f"Wrote {len(notams)} NOTAMs for {len(locations)} locations to {OUT}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
