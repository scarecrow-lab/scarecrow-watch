#!/usr/bin/env python3
"""Scarecrow Watch data updater.

Pulls public data for the 11 ASEAN states and writes JSON files the dashboard reads:
  data/signals.json       recent reports and news (ReliefWeb, Google News)  -> unverified signals
  data/displacement.json  people displaced from each country (UNHCR)
  data/indicators.json    World Bank, V-Dem (via OWID) and UCDP values used by the PREVENT layer
  data/auto_published.json  automated PREVENT scores currently public
  data/auto_review.json   automated changes held for Lab approval (scores and leader changes)
  data/factbook_auto.json population, GDP, GDP per capita and area (World Bank)
  data/leaders_seen.json  last confirmed leaders from Wikidata
  data/dtm.json           IOM DTM IDP figures (conflict/disaster) — only when a DTM key is set
  data/meta.json          when each source last succeeded, and any error

Lab assessments (data/assessments.json) are edited by hand and never touched here.
Standard library only. If a source fails, its previous data is kept and the error is logged in meta.json.
"""
import collections, csv, email.utils, hashlib, html, io, json, math, os, random, re, sys, time, urllib.error, urllib.parse, urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA = os.path.join(ROOT, "data")
UA = "ScarecrowWatch/1.0 (https://github.com/scarecrow-lab; non-profit early-warning dashboard)"
NOW = datetime.now(timezone.utc)

COUNTRIES = {  # name -> ISO3
    "Myanmar": "MMR", "Philippines": "PHL", "Thailand": "THA", "Cambodia": "KHM",
    "Indonesia": "IDN", "Laos": "LAO", "Vietnam": "VNM", "Malaysia": "MYS",
    "Singapore": "SGP", "Brunei": "BRN", "Timor-Leste": "TLS",
}
ISO_TO_NAME = {v: k for k, v in COUNTRIES.items()}
SIGNAL_DAYS = 14
PER_COUNTRY = 15
CURATED = "Curated sources"
VIEWS_API = "https://api.viewsforecasting.org"

# Words that make a news item worth an analyst's attention. Kept narrow on purpose.
GDELT_TERMS = ('(airstrike OR massacre OR killed OR displaced OR refugees OR "human rights" '
               'OR "ethnic cleansing" OR genocide OR "forced labor" OR "mass grave" OR clashes)')


def log(*a):
    print(*a, file=sys.stderr, flush=True)


def http_json(url, body=None, timeout=60, tries=3):
    data = json.dumps(body).encode() if body is not None else None
    headers = {"User-Agent": UA, "Accept": "application/json"}
    if data is not None:
        headers["Content-Type"] = "application/json"
    last = None
    for i in range(tries):
        try:
            req = urllib.request.Request(url, data=data, headers=headers)
            with urllib.request.urlopen(req, timeout=timeout) as r:
                raw = r.read().decode("utf-8", "replace")
            return json.loads(raw)
        except Exception as e:  # network error, HTTP error or non-JSON reply
            last = e
            if i < tries - 1:
                time.sleep(5 * (i + 1))
    raise RuntimeError(f"{url.split('?')[0]}: {last}")


def http_text(url, headers=None, timeout=90, tries=3):
    last = None
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA, **(headers or {})})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read().decode("utf-8", "replace")
        except Exception as e:
            last = e
            if i < tries - 1:
                time.sleep(5 * (i + 1))
    raise RuntimeError(f"{url.split('?')[0]}: {last}")


def read(name, default):
    try:
        with open(os.path.join(DATA, name), encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def write(name, obj):
    path = os.path.join(DATA, name)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2)
        f.write("\n")
    os.replace(tmp, path)


def safe_url(u):
    return u if isinstance(u, str) and u.startswith(("https://", "http://")) else None


def num(v):
    try:
        return int(float(str(v).replace(",", "")))
    except (TypeError, ValueError):
        return 0


# ---------- ReliefWeb (UN OCHA) ----------
def reliefweb():
    app = os.environ.get("RELIEFWEB_APPNAME", "").strip()
    if not app:
        raise RuntimeError("RELIEFWEB_APPNAME is not set (ReliefWeb requires an approved appname)")
    since = (NOW - timedelta(days=SIGNAL_DAYS)).strftime("%Y-%m-%dT00:00:00+00:00")
    body = {
        "filter": {"operator": "AND", "conditions": [
            {"field": "primary_country.iso3", "value": [c.lower() for c in COUNTRIES.values()], "operator": "OR"},
            {"field": "date.created", "value": {"from": since}},
        ]},
        "fields": {"include": ["title", "date.created", "url_alias", "url", "source.shortname",
                               "primary_country.iso3", "format.name"]},
        "sort": ["date.created:desc"],
        "limit": 200,
    }
    res = http_json("https://api.reliefweb.int/v2/reports?appname=" + urllib.parse.quote(app), body)
    out = []
    for row in res.get("data", []):
        f = row.get("fields", {})
        pc = f.get("primary_country") or {}
        name = ISO_TO_NAME.get(str(pc.get("iso3", "")).upper())
        url = safe_url(f.get("url_alias") or f.get("url"))
        if not name or not url or not f.get("title"):
            continue
        src = f.get("source") or []
        out.append({
            "country": name,
            "date": str((f.get("date") or {}).get("created", ""))[:10],
            "title": str(f["title"])[:300],
            "url": url,
            "source": ", ".join(s.get("shortname", "") for s in src if isinstance(s, dict))[:80] or "ReliefWeb",
            "kind": ", ".join(x.get("name", "") for x in (f.get("format") or []) if isinstance(x, dict))[:60],
            "via": "ReliefWeb",
        })
    return out


# ---------- Google News RSS (global news search) ----------
# Replaces the GDELT DOC API: GDELT rate-limits per IP (HTTP 429), and the
# shared GitHub-Actions IP hit that limit almost every day. Google News RSS
# fills the same role — news mentioning each country plus our risk terms —
# far more reliably, and we already parse RSS elsewhere.
def google_news():
    out, failures = [], 0
    for name in COUNTRIES:
        q = f'"{name}" {GDELT_TERMS} when:3d'
        url = "https://news.google.com/rss/search?" + urllib.parse.urlencode({
            "q": q, "hl": "en-US", "gl": "US", "ceid": "US:en"})
        try:
            xml = http_text(url, tries=3)
            root = ET.fromstring(xml)
        except Exception as e:
            failures += 1
            log("googlenews", name, e)
            time.sleep(1.5)
            continue
        for item in root.findall(".//item")[:25]:
            title = (item.findtext("title") or "").strip()
            link = safe_url(item.findtext("link"))
            if not title or not link:
                continue
            src_el = item.find("source")
            source = (src_el.text or "").strip() if src_el is not None and src_el.text else ""
            ttl = title
            if source and title.endswith(" - " + source):
                ttl = title[: -(len(source) + 3)].strip()
            try:
                d = email.utils.parsedate_to_datetime(item.findtext("pubDate") or "").strftime("%Y-%m-%d")
            except Exception:
                d = ""
            out.append({
                "country": name,
                "date": d,
                "title": ttl[:300],
                "url": link,
                "source": source[:80],
                "kind": "News",
                "via": "Google News",
            })
        time.sleep(1.5)
    if failures == len(COUNTRIES):
        raise RuntimeError("Google News failed for every country")
    return out


# ---------- UNHCR Refugee Data Finder ----------
FIELDS = ["refugees", "asylum_seekers", "idps", "stateless", "ooc", "hosted_refugees", "hosted_asylum_seekers"]


def unhcr():
    out = {}
    for name, iso in COUNTRIES.items():
        url = "https://api.unhcr.org/population/v1/population/?" + urllib.parse.urlencode({
            "limit": 200, "yearFrom": NOW.year - 10, "yearTo": NOW.year, "coo": iso, "cf_type": "ISO"})
        try:
            res = http_json(url)
        except Exception as e:
            log("unhcr", name, e)
            continue
        by_year = {}
        for it in res.get("items", []) or []:
            y = num(it.get("year"))
            if not y:
                continue
            agg = by_year.setdefault(y, {k: 0 for k in FIELDS})
            for k in FIELDS:
                if k not in ("stateless", "hosted_refugees", "hosted_asylum_seekers"):
                    agg[k] += num(it.get(k))
        # Stateless people, and refugees a country hosts, are recorded by the country where
        # they live (stateless people often have no country of origin), so ask by residence too.
        try:
            page = 1
            while page <= 20:
                res2 = http_json("https://api.unhcr.org/population/v1/population/?" + urllib.parse.urlencode({
                    "limit": 1000, "page": page, "yearFrom": NOW.year - 10, "yearTo": NOW.year,
                    "coa": iso, "coo_all": "true", "cf_type": "ISO"}))
                items = res2.get("items", []) or []
                for it in items:
                    y = num(it.get("year"))
                    if not y:
                        continue
                    agg = by_year.setdefault(y, {k: 0 for k in FIELDS})
                    agg["stateless"] += num(it.get("stateless"))
                    if str(it.get("coo_iso", "")).upper() != iso:  # people from elsewhere living here
                        agg["hosted_refugees"] += num(it.get("refugees"))
                        agg["hosted_asylum_seekers"] += num(it.get("asylum_seekers"))
                max_pages = num(res2.get("maxPages"))
                if len(items) < 1000 or (max_pages and page >= max_pages):
                    break
                page += 1
                time.sleep(1)
        except Exception as e:
            log("unhcr residence", name, e)
        if by_year:
            y = max(by_year)
            series = [{"year": yr, **by_year[yr]} for yr in sorted(by_year)]
            out[name] = {"year": y, **by_year[y], "series": series}
        time.sleep(1)
    if not out:
        raise RuntimeError("UNHCR returned no rows for any country")
    return out


# ---------- World Bank (PREVENT indicators) ----------
def worldbank():
    spec = read("prevent.json", {}).get("indicators", {})
    codes = {k: v["wb"] for k, v in spec.items() if v.get("wb")}
    isos = ";".join(COUNTRIES.values())
    out = {}
    for key, code in codes.items():
        url = (f"https://api.worldbank.org/v2/country/{isos}/indicator/{urllib.parse.quote(code)}?"
               + urllib.parse.urlencode({"format": "json", "mrnev": 1, "per_page": 100}))
        try:
            res = http_json(url)
        except Exception as e:
            log("worldbank", code, e)
            continue
        rows = res[1] if isinstance(res, list) and len(res) > 1 and isinstance(res[1], list) else []
        vals = {}
        for r in rows:
            name = ISO_TO_NAME.get(str(r.get("countryiso3code", "")).upper())
            v = r.get("value")
            if name and v is not None:
                try:
                    vals[name] = {"value": round(float(v), 2), "year": int(r.get("date"))}
                except (TypeError, ValueError):
                    pass
        if vals:
            out[key] = {"code": code, "countries": vals}
        time.sleep(1)
    if not out:
        raise RuntimeError("World Bank returned no indicator values")
    return out


# ---------- V-Dem via Our World in Data ----------
def owid():
    spec = read("prevent.json", {}).get("indicators", {})
    isos = set(COUNTRIES.values())
    out, failed = {}, []
    for key, v in spec.items():
        slug = v.get("owid")
        if not slug:
            continue
        url = f"https://ourworldindata.org/grapher/{urllib.parse.quote(slug)}.csv?v=1&csvType=full&useColumnShortNames=true"
        try:
            rows = list(csv.reader(io.StringIO(http_text(url))))
        except Exception as e:
            failed.append(f"{slug}: {e}")
            continue
        head, latest = rows[0], {}
        try:
            ci, yi = head.index("code"), head.index("year")
        except ValueError:
            ci, yi = 1, 2
        vi = yi + 1  # the main value column follows the year column
        for r in rows[1:]:
            if len(r) <= vi or r[ci] not in isos:
                continue
            try:
                y, val = int(r[yi]), float(r[vi])
            except ValueError:
                continue
            if r[ci] not in latest or y > latest[r[ci]][0]:
                latest[r[ci]] = (y, val)
        vals = {ISO_TO_NAME[iso]: {"value": round(val, 3), "year": y} for iso, (y, val) in latest.items()}
        if vals:
            out[key] = {"source": "V-Dem via Our World in Data", "slug": slug, "countries": vals}
        else:
            failed.append(f"{slug}: no rows for ASEAN")
        time.sleep(1)
    for f in failed:
        log("owid", f)
    if not out:
        raise RuntimeError("; ".join(failed)[:280] or "no V-Dem indicators configured")
    return out


# ---------- UCDP georeferenced events (needs a free token) ----------
GW = {"Myanmar": 775, "Thailand": 800, "Cambodia": 811, "Laos": 812, "Vietnam": 816, "Malaysia": 820,
      "Singapore": 830, "Brunei": 835, "Philippines": 840, "Indonesia": 850, "Timor-Leste": 860}
GW_EXTRA = [771, 750, 710, 910]  # Bangladesh, India, China, Papua New Guinea: neighbours outside ASEAN
GW_TO_NAME = {v: k for k, v in GW.items()}


def km(a, b):
    la1, lo1, la2, lo2 = map(math.radians, (a[0], a[1], b[0], b[1]))
    h = math.sin((la2 - la1) / 2) ** 2 + math.cos(la1) * math.cos(la2) * math.sin((lo2 - lo1) / 2) ** 2
    return 6371 * 2 * math.asin(math.sqrt(h))


def ucdp():
    token = os.environ.get("UCDP_TOKEN", "").strip()
    if not token:
        raise RuntimeError("UCDP_TOKEN is not set (request a free token from UCDP)")
    hdr = {"x-ucdp-access-token": token, "Accept": "application/json"}
    since = (NOW - timedelta(days=365)).strftime("%Y-%m-%d")
    events, versions, incomplete = {}, [], []
    yy = NOW.year % 100
    # The API's Country filter only honours the first few codes of a list, so each
    # country is asked for on its own (found Dec 2026: only Myanmar, Thailand and
    # Cambodia came back when all 15 codes were sent together).
    codes = list(GW.values()) + GW_EXTRA

    def fetch(ver, code):
        url = f"https://ucdpapi.pcr.uu.se/api/gedevents/{ver}?" + urllib.parse.urlencode({"pagesize": 1000, "Country": code, "StartDate": since})
        got, pages, total = 0, 0, None
        while url:
            res = json.loads(http_text(url, hdr, tries=3))
            pages += 1
            total = res.get("TotalCount", total)
            for e in res.get("Result", []) or []:
                if e.get("id") is not None:
                    events[e["id"]] = e
                    got += 1
            url = res.get("NextPageUrl") or None
            time.sleep(0.3)
        return got, pages, total

    probe_errors = []
    # Monthly GED Candidate releases are versioned YY.0.N; find which exist (this year's and last year's).
    for y in (yy, yy - 1):
        for n in range(12, 0, -1):
            ver = f"{y}.0.{n}"
            try:
                http_text(f"https://ucdpapi.pcr.uu.se/api/gedevents/{ver}?pagesize=1", hdr, tries=1)
            except Exception as ex:
                probe_errors.append(f"{ver}: " + (re.search(r"HTTP Error \d+[^,;]*|timed out|reset|refused", str(ex)) or [str(ex)[-60:]])[0])
                continue
            vgot, bad = 0, []
            for code in codes:
                try:
                    got, pages, total = fetch(ver, code)
                    vgot += got
                    if total is not None and got < int(total):
                        bad.append(f"{code}: {got}/{total}")
                except Exception as ex:
                    bad.append(f"{code}: {str(ex)[:80]}")
            versions.append(ver)
            log("ucdp", ver, f"events={vgot}" + (f" INCOMPLETE {bad}" if bad else ""))
            if bad:
                incomplete.append(ver)
    if not versions:
        kinds = collections.Counter(e.split(": ", 1)[1] for e in probe_errors)
        raise RuntimeError("no UCDP candidate data returned; probe errors: " + "; ".join(f"{k} x{v}" for k, v in kinds.most_common(3)))
    bp = read("prevent.json", {}).get("border_points", {})
    deaths = {n: 0 for n in GW}
    near = {n: 0 for n in GW}
    for e in events.values():
        if str(e.get("date_start", ""))[:10] < since:
            continue
        try:
            d = int(e.get("best") or 0)
            pt = (float(e["latitude"]), float(e["longitude"]))
            cid = int(e.get("country_id"))
        except (KeyError, TypeError, ValueError):
            continue
        own = GW_TO_NAME.get(cid)
        if own:
            deaths[own] += d
        for name, pts in bp.items():
            if name != own and any(km(pt, tuple(p)) <= 200 for p in pts):
                near[name] += d
    write_ucdp_hotspots(events, since)
    per = collections.Counter(GW_TO_NAME.get(int(e.get("country_id") or 0), "other") for e in events.values()
                              if str(e.get("date_start", ""))[:10] >= since)
    log("ucdp", "events in window by country:", dict(per), "deaths:", deaths)
    if incomplete:
        log("ucdp", "WARNING incomplete versions:", incomplete)
    stamp = f"12 months to {NOW.strftime('%Y-%m')}"
    return {
        "armed_conflict": {"source": "UCDP GED Candidate", "versions": versions,
                           "countries": {n: {"value": v, "year": stamp} for n, v in deaths.items()}},
        "neighbor_violence": {"source": "UCDP GED Candidate", "versions": versions,
                              "countries": {n: {"value": v, "year": stamp} for n, v in near.items()}},
    }


def write_ucdp_hotspots(events, since):
    """Where inside each country the UCDP-recorded deaths of the last 12 months took place:
    by first-level admin area (UCDP's adm_1) and as 0.5-degree map cells, plus the share by type
    of violence (1 state-based, 2 non-state, 3 one-sided violence against civilians)."""
    import math
    s_, tx, ty = MAP_PROJ
    out = {}
    for e in events.values():
        if str(e.get("date_start", ""))[:10] < since:
            continue
        try:
            name = GW_TO_NAME.get(int(e.get("country_id")))
            d = int(e.get("best") or 0)
            lat, lon = float(e["latitude"]), float(e["longitude"])
        except (KeyError, TypeError, ValueError):
            continue
        if not name or d <= 0:
            continue
        c = out.setdefault(name, {"deaths": 0, "events": 0, "types": {"1": 0, "2": 0, "3": 0}, "areas": {}, "cells": {}})
        c["deaths"] += d
        c["events"] += 1
        t = str(e.get("type_of_violence") or "")
        if t in c["types"]:
            c["types"][t] += d
        adm = (e.get("adm_1") or "").strip() or "Unknown area"
        adm = re.sub(r"\s+(province|region|state|division|state/region)$", "", adm, flags=re.I)
        c["areas"][adm] = c["areas"].get(adm, 0) + d
        key = (math.floor(lat * 2) / 2 + 0.25, math.floor(lon * 2) / 2 + 0.25)
        c["cells"][key] = c["cells"].get(key, 0) + d
    res = {}
    for name, c in out.items():
        tot = c["deaths"]
        areas = sorted(c["areas"].items(), key=lambda kv: -kv[1])
        cells = []
        for (lat, lon), d in sorted(c["cells"].items(), key=lambda kv: -kv[1])[:60]:
            x = s_ * math.radians(lon) + tx
            y = -s_ * math.log(math.tan(math.pi / 4 + math.radians(lat) / 2)) + ty
            cells.append({"lat": lat, "lon": lon, "deaths": d, "x": round(x, 1), "y": round(y, 1)})
        res[name] = {"deaths": tot, "events": c["events"],
                     "by_type": {"state_based": c["types"]["1"], "non_state": c["types"]["2"], "one_sided": c["types"]["3"]},
                     "areas": [{"area": a, "deaths": d, "share": round(d / tot, 3)} for a, d in areas[:8]],
                     "cells": cells}
    write("ucdp_hotspots.json", {"generated": NOW.isoformat(timespec="seconds"), "window_from": since,
                                 "source": "UCDP Georeferenced Event Dataset (Candidate)",
                                 "note": "Recorded deaths by place over the last 12 months. Past events, not a forecast.",
                                 "countries": res})


# ---------- exception-based review ----------
def score(spec, v):
    t = spec.get("thresholds") or []
    if v is None or len(t) != 4:
        return None
    for i in range(4):
        if (v < t[i]) if spec.get("higher_is_worse") else (v >= t[i]):
            return i + 1
    return 5


def review_auto(indicators):
    """Publish small automated changes; hold big jumps for Lab approval."""
    pv = read("prevent.json", {})
    spec, rules = pv.get("indicators", {}), pv.get("review_rules", {})
    step = int(rules.get("max_auto_step", 1))
    published = read("auto_published.json", {"countries": {}})
    approvals = read("auto_approvals.json", {"approved": [], "rejected": []})
    ok = {(a.get("country"), a.get("indicator"), a.get("score")) for a in approvals.get("approved", [])}
    no = {(a.get("country"), a.get("indicator"), a.get("score")) for a in approvals.get("rejected", [])}
    pending, stamp = [], NOW.isoformat(timespec="seconds")
    log = read("indicator_changes.json", {"changes": []})
    changes = []
    for key, block in indicators.items():
        sp = spec.get(key)
        if not sp or sp.get("type") != "auto":
            continue
        for name, rec in (block.get("countries") or {}).items():
            new = score(sp, rec.get("value"))
            if new is None:
                continue
            pub = published["countries"].setdefault(name, {})
            prev = pub.get(key, {}).get("score")
            if prev is None:  # first automated value: compare with the Lab's score it replaces
                prev = ((pv.get("countries", {}).get(name, {}) or {}).get("lab", {}) or {}).get(key)
            entry = {"score": new, "value": rec.get("value"), "year": rec.get("year"), "source": block.get("source", ""), "at": stamp}
            if prev is None or abs(new - prev) <= step or (name, key, new) in ok:
                if prev is not None and new != prev:
                    changes.append({"date": NOW.strftime("%Y-%m-%d"), "country": name, "indicator": key,
                                    "from": prev, "to": new, "value": rec.get("value"), "year": rec.get("year"),
                                    "source": block.get("source", ""),
                                    "how": "Lab-approved" if (name, key, new) in ok and abs(new - prev) > step else "automatic (within auto-step rule)"})
                pub[key] = entry
            else:
                pending.append({"country": name, "indicator": key, "published": prev, "proposed": new,
                                "value": rec.get("value"), "year": rec.get("year"), "source": block.get("source", ""),
                                "status": "rejected" if (name, key, new) in no else "pending"})
                if key not in pub:
                    pub[key] = {"score": prev, "value": None, "year": None, "source": "Lab score kept pending review", "at": stamp}
    write("auto_published.json", {"generated": stamp, "countries": published["countries"]})
    if changes:
        log["changes"] = (changes + log.get("changes", []))[:500]
    log["generated"] = stamp
    log["note"] = ("Every change to a published automated PREVENT indicator score, newest first. "
                   "The Lab's composite factor scores (assessments.json) are reviewed separately; see its 'reviewed' date.")
    write("indicator_changes.json", log)
    write("auto_review.json", {"generated": stamp, "pending": pending})
    return sum(1 for p in pending if p.get("status") == "pending")


# ---------- Factbook: World Bank figures + Wikidata leaders ----------
FACT_WB = {"pop": "SP.POP.TOTL", "gdp": "NY.GDP.MKTP.PP.CD", "gdpCap": "NY.GDP.PCAP.PP.CD", "area": "AG.SRF.TOTL.K2"}
QID = {"Myanmar": "Q836", "Thailand": "Q869", "Cambodia": "Q424", "Laos": "Q819", "Vietnam": "Q881", "Malaysia": "Q833",
       "Singapore": "Q334", "Brunei": "Q921", "Philippines": "Q928", "Indonesia": "Q252", "Timor-Leste": "Q574"}


def factbook_numbers():
    isos = ";".join(COUNTRIES.values())
    out = {}
    for field, code in FACT_WB.items():
        url = f"https://api.worldbank.org/v2/country/{isos}/indicator/{code}?" + urllib.parse.urlencode({"format": "json", "mrnev": 1, "per_page": 100})
        try:
            res = http_json(url)
        except Exception as e:
            log("factbook", code, e)
            continue
        rows = res[1] if isinstance(res, list) and len(res) > 1 and isinstance(res[1], list) else []
        for r in rows:
            name = ISO_TO_NAME.get(str(r.get("countryiso3code", "")).upper())
            if name and r.get("value") is not None:
                try:
                    out.setdefault(name, {})[field] = {"value": float(r["value"]), "year": int(r["date"])}
                except (TypeError, ValueError):
                    pass
        time.sleep(1)
    if not out:
        raise RuntimeError("World Bank returned no factbook figures")
    return out


def wikidata_leaders():
    values = " ".join(f"wd:{q}" for q in QID.values())
    q = f"""SELECT ?country ?role ?personLabel WHERE {{
      VALUES ?country {{ {values} }}
      {{ ?country p:P35 ?st . ?st ps:P35 ?person . BIND("head_of_state" AS ?role) }}
      UNION
      {{ ?country p:P6 ?st . ?st ps:P6 ?person . BIND("head_of_government" AS ?role) }}
      FILTER NOT EXISTS {{ ?st pq:P582 ?end }}
      FILTER NOT EXISTS {{ ?st wikibase:rank wikibase:DeprecatedRank }}
      SERVICE wikibase:label {{ bd:serviceParam wikibase:language "en". }}
    }}"""
    url = "https://query.wikidata.org/sparql?" + urllib.parse.urlencode({"query": q, "format": "json"})
    res = json.loads(http_text(url, {"Accept": "application/sparql-results+json"}))
    inv = {v: k for k, v in QID.items()}
    out = {}
    for b in res.get("results", {}).get("bindings", []):
        qid = b["country"]["value"].rsplit("/", 1)[-1]
        name, role, person = inv.get(qid), b["role"]["value"], b.get("personLabel", {}).get("value", "")
        if name and person and not person.startswith("Q"):
            out.setdefault(name, {}).setdefault(role, set()).add(person)
    if not out:
        raise RuntimeError("Wikidata returned no leaders")
    return {n: {r: sorted(v) for r, v in d.items()} for n, d in out.items()}


def leaders_text(d):
    hs, hg = ", ".join(d.get("head_of_state", [])), ", ".join(d.get("head_of_government", []))
    if hs and hg and hs != hg:
        return f"Head of state: {hs}; head of government: {hg}"
    return f"Head of state and government: {hs or hg}"


def review_leaders(current):
    """Detect leader changes; never publish them automatically."""
    seen = read("leaders_seen.json", {"countries": {}})["countries"]
    approvals = read("auto_approvals.json", {"approved": [], "rejected": []})
    ok = {(a.get("country"), a.get("names")) for a in approvals.get("approved", []) if a.get("indicator") == "leader"}
    no = {(a.get("country"), a.get("names")) for a in approvals.get("rejected", []) if a.get("indicator") == "leader"}
    lab = {n: (p or {}).get("leader", "") for n, p in read("context.json", {}).get("profile", {}).items()}
    pending = []
    for name, d in current.items():
        txt = leaders_text(d)
        if name not in seen:
            # First run: accept Wikidata silently only if it matches the Lab's Factbook text;
            # otherwise flag it, so a Factbook entry that is already out of date gets caught.
            people = [x for v in d.values() for x in v]
            def known(person):
                low = lab.get(name, "").lower()
                return person.lower() in low or any(len(w) >= 4 and w.lower() in low for w in person.split())
            if all(known(x) for x in people):
                seen[name] = txt
            elif (name, txt) in ok:
                seen[name] = txt
            else:
                pending.append({"kind": "leader", "country": name, "indicator": "leader", "published": lab.get(name, "") or "(not recorded)",
                                "proposed": txt, "source": "Wikidata", "status": "rejected" if (name, txt) in no else "pending"})
        elif seen[name] != txt:
            if (name, txt) in ok:
                seen[name] = txt
            else:
                pending.append({"kind": "leader", "country": name, "indicator": "leader", "published": seen[name], "proposed": txt,
                                "source": "Wikidata", "status": "rejected" if (name, txt) in no else "pending"})
    write("leaders_seen.json", {"generated": NOW.isoformat(timespec="seconds"), "countries": seen})
    return pending


# ---------- Curated sources (RSS/Atom): chosen by the Lab; listing implies no partnership ----------
COUNTRY_TERMS = {
    "Myanmar": ["myanmar", "burma", "burmese", "rakhine", "rohingya", "arakan", "kachin", "kayin", "karenni", "kayah", "sagaing",
                "magway", "mandalay", "yangon", "naypyidaw", "nay pyi taw", "chin state", "shan state", "tatmadaw"],
    "Thailand": ["thailand", "thai", "bangkok", "pattani", "yala", "narathiwat", "mae sot"],
    "Cambodia": ["cambodia", "cambodian", "khmer", "phnom penh", "hun manet", "hun sen"],
    "Laos": ["laos", "lao pdr", "vientiane"],
    "Vietnam": ["vietnam", "viet nam", "vietnamese", "hanoi", "ho chi minh", "montagnard"],
    "Malaysia": ["malaysia", "malaysian", "kuala lumpur", "sabah", "sarawak"],
    "Singapore": ["singapore", "singaporean"],
    "Brunei": ["brunei"],
    "Philippines": ["philippines", "philippine", "filipino", "manila", "mindanao", "bangsamoro", "barmm", "duterte", "marcos"],
    "Indonesia": ["indonesia", "indonesian", "jakarta", "papua", "aceh", "prabowo"],
    "Timor-Leste": ["timor-leste", "east timor", "timorese", "dili"],
}
TERM_RE = {c: re.compile(r"\b(" + "|".join(re.escape(t) for t in ts) + r")\b", re.I) for c, ts in COUNTRY_TERMS.items()}
FEED_GUESSES = ["feed/", "rss.xml", "feed", "rss", "index.xml", "atom.xml"]


def strip_html(t):
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", t or ""))).strip()


def parse_feed(xml_text):
    root = ET.fromstring(xml_text.encode("utf-8", "ignore"))
    items = []
    for it in root.iter():
        if it.tag.split("}")[-1] not in ("item", "entry"):
            continue
        def get(*names):
            for c in it:
                if c.tag.split("}")[-1] in names:
                    return c
            return None
        t = get("title"); title = (t.text if t is not None else "") or ""
        link_el, link = get("link"), ""
        if link_el is not None:
            link = link_el.get("href") or (link_el.text or "")
        date_el, d = get("pubDate", "published", "updated", "date"), ""
        if date_el is not None and date_el.text:
            try:
                d = email.utils.parsedate_to_datetime(date_el.text).strftime("%Y-%m-%d")
            except Exception:
                d = date_el.text.strip()[:10]
        desc_el = get("description", "summary", "encoded")
        items.append({"title": strip_html(title), "url": link.strip(), "date": d,
                      "text": strip_html(desc_el.text if desc_el is not None else "")[:1500]})
    return items


def find_feed(src, known):
    if src.get("feed"):
        return [src["feed"]]
    cands = [known] if known else []
    try:
        page = http_text(src["home"], tries=1, timeout=25)
        for m in re.finditer(r"<link[^>]+>", page, re.I):
            tag = m.group(0)
            if re.search(r"application/(rss|atom)\+xml", tag, re.I):
                h = re.search(r'href=["\']([^"\']+)', tag)
                if h:
                    cands.append(urllib.parse.urljoin(src["home"], html.unescape(h.group(1))))
    except Exception as e:
        log("curated home", src["id"], e)
    cands += [urllib.parse.urljoin(src["home"], g) for g in FEED_GUESSES]
    seen, out = set(), []
    for c in cands:
        if c and c not in seen:
            seen.add(c); out.append(c)
    return out


def partner_sources():
    cfg = read("sources.json", {}).get("sources", [])
    status = read("sources_status.json", {"sources": {}})["sources"]
    cutoff = (NOW - timedelta(days=SIGNAL_DAYS)).strftime("%Y-%m-%d")
    out, ok = [], 0
    for src in cfg:
        sid, prev = src["id"], status.get(src["id"], {})
        got, used, err = None, None, None
        for feed in find_feed(src, prev.get("feed")):
            try:
                txt = http_text(feed, {"Accept": "application/rss+xml, application/atom+xml, application/xml, text/xml"}, tries=1, timeout=25)
                items = parse_feed(txt)
                if items:
                    got, used = items, feed
                    break
            except Exception as e:
                err = str(e)[:200]
        if got is None:
            status[sid] = {**prev, "status": "error", "checked": NOW.isoformat(timespec="seconds"), "error": err or "no RSS/Atom feed found"}
            continue
        ok += 1
        n = 0
        for it in got:
            url = safe_url(it["url"])
            if not url or not it["title"] or (it["date"] and it["date"] < cutoff):
                continue
            blob = f'{it["title"]} {it["text"]}'
            countries = [c for c, rx in TERM_RE.items() if rx.search(blob)]
            if not countries and src.get("default_country"):
                countries = [src["default_country"]]
            for c in countries[:3]:  # an item about several countries appears under each, up to three
                out.append({"country": c, "date": it["date"] or NOW.strftime("%Y-%m-%d"), "title": it["title"][:300], "url": url,
                            "source": src["name"][:80], "kind": src.get("kind", ""), "via": CURATED})
                n += 1
        status[sid] = {"status": "ok", "feed": used, "updated": NOW.isoformat(timespec="seconds"), "items": n, "error": None}
        time.sleep(1)
    write("sources_status.json", {"generated": NOW.isoformat(timespec="seconds"), "sources": status})
    if not ok:
        raise RuntimeError("no curated source could be read")
    return out


COUNT_DAYS = 400   # how long daily counts are kept
ID_DAYS = 21       # how long per-day article ids are kept (to avoid counting a re-fetched article twice)


def record_signal_counts(items):
    """Keep a daily count of unique signals per country, taken BEFORE the PER_COUNTRY display cap,
    so analysts can see real spikes. Counts include all fetched items (noise is not filtered here)."""
    store = read("signal_counts.json", {"countries": {}})
    countries = store.setdefault("countries", {})
    for it in items:
        d = (it.get("date") or "")[:10]
        if not d:
            continue
        key = hashlib.sha1(it["url"].split("?")[0].rstrip("/").encode()).hexdigest()[:10]
        day = countries.setdefault(it["country"], {}).setdefault(d, {"n": 0, "ids": []})
        if "ids" in day and key not in day["ids"]:
            day["ids"].append(key)
            day["n"] = len(day["ids"])
    keep = (NOW - timedelta(days=COUNT_DAYS)).strftime("%Y-%m-%d")
    drop_ids = (NOW - timedelta(days=ID_DAYS)).strftime("%Y-%m-%d")
    for name, days in countries.items():
        for d in list(days):
            if d < keep:
                del days[d]
            elif d < drop_ids:
                days[d].pop("ids", None)
        countries[name] = dict(sorted(days.items()))
    write("signal_counts.json", {
        "generated": NOW.isoformat(timespec="seconds"),
        "note": "Unique signals per country per day, counted before the display cap of %d per country. "
                "Includes unfiltered noise; compare a country with its own past, not with other countries. "
                "Counting started on 2026-12-11; earlier days are incomplete." % PER_COUNTRY,
        "countries": countries})


def merge_signals(new_items, old_items):
    cutoff = (NOW - timedelta(days=SIGNAL_DAYS)).strftime("%Y-%m-%d")
    seen, merged = set(), []
    for it in sorted(new_items + old_items, key=lambda x: x.get("date", ""), reverse=True):
        key = it["url"].split("?")[0].rstrip("/")
        if key in seen or it.get("date", "") < cutoff:
            continue
        seen.add(key)
        merged.append(it)
    for it in merged:  # older runs labelled curated items differently
        if it.get("via") == "Partner sources":
            it["via"] = CURATED
    record_signal_counts(merged)
    # Per country, curated sources take the slots first, then broad news (GDELT, ReliefWeb).
    per, final = {}, []
    for it in sorted(merged, key=lambda x: x.get("via") != CURATED):
        per[it["country"]] = per.get(it["country"], 0) + 1
        if per[it["country"]] <= PER_COUNTRY:
            final.append(it)
    return sorted(final, key=lambda x: x.get("date", ""), reverse=True)


def dtm():
    """IOM DTM — Internally Displaced Persons (IDP), Admin 0, DTM API v3.
    Needs a free subscription key (register at the DTM API portal) in DTMAPI_SUBSCRIPTION_KEY,
    and the `dtmapi` package (installed by the workflow only when the key is set).
    Writes the latest reporting round's total IDPs per ASEAN country, split by displacement
    reason (conflict vs disaster). Non-sensitive aggregated figures only. Cite: IOM DTM.
    Note: rows coded 'Conflict; Natural disaster' count toward both buckets (overlap) — refine
    once validated against the live response.
    """
    key = os.environ.get("DTMAPI_SUBSCRIPTION_KEY", "").strip()
    if not key:
        raise RuntimeError("DTMAPI_SUBSCRIPTION_KEY is not set (register for a free key at the DTM API portal)")
    try:
        from dtmapi import DTMApi
    except Exception as e:
        raise RuntimeError("dtmapi package not available: " + str(e))
    api = DTMApi(subscription_key=key)
    out = {}
    for name, iso in COUNTRIES.items():
        try:
            rows = api.get_idp_admin0_data(Admin0Pcode=iso, to_pandas=False)
        except Exception:
            continue
        if isinstance(rows, dict):
            rows = rows.get("result") or rows.get("data") or rows.get("value") or []
        rows = [r for r in (rows or []) if isinstance(r, dict) and r.get("numPresentIdpInd") is not None]
        if not rows:
            continue
        latest = max((str(r.get("reportingDate") or "") for r in rows), default="")
        cur = [r for r in rows if str(r.get("reportingDate") or "") == latest] or rows

        def n(r):
            try:
                return int(float(r.get("numPresentIdpInd") or 0))
            except (TypeError, ValueError):
                return 0

        total = sum(n(r) for r in cur)
        reasons = {}
        for r in cur:
            k = str(r.get("displacementReason") or "Unknown")
            reasons[k] = reasons.get(k, 0) + n(r)
        conflict = sum(v for k, v in reasons.items() if "conflict" in k.lower())
        disaster = sum(v for k, v in reasons.items() if "disaster" in k.lower())
        out[name] = {"idp": total, "conflict": conflict, "disaster": disaster,
                     "round": cur[0].get("roundNumber"), "date": (latest or "")[:10],
                     "reasons": reasons}
        time.sleep(0.3)
    if not out:
        raise RuntimeError("no DTM data returned (check the key, or there is no DTM coverage for these countries)")
    return out


def _views_num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _views_fat(row):
    """Main ensemble predicted (mean) fatalities. Handles both naming schemes:
    codebook key `main_mean` and original `sc_cm_sb_main`; excludes log and probability columns."""
    for k, v in row.items():
        lk = str(k).lower()
        if lk.endswith("_ln") or "dich" in lk:
            continue
        if "main" in lk and "mean" in lk:
            return v
    for k, v in row.items():
        lk = str(k).lower()
        if lk.endswith("_ln") or "dich" in lk or "mean" in lk:
            continue
        if lk == "sc_cm_sb_main" or lk.endswith("_main"):
            return v
    return None


def _views_prob(row):
    """Main ensemble probability of state-based conflict (dichotomous): `main_dich` / `sc_cm_sb_dich_main`."""
    for k, v in row.items():
        lk = str(k).lower()
        if lk.endswith("_ln"):
            continue
        if "dich" in lk and "main" in lk:
            return v
    for k, v in row.items():
        if "dich" in str(k).lower():
            return v
    return None


def _views_iso(row):
    for k in ("isoab", "iso", "iso3", "country_iso", "gw_iso", "isocode"):
        v = row.get(k)
        if isinstance(v, str) and v.upper() in ISO_TO_NAME:
            return v.upper()
    nm = row.get("name") or row.get("country") or row.get("country_name")
    if isinstance(nm, str) and nm in COUNTRIES:
        return COUNTRIES[nm]
    return None


def _views_ym(row):
    y, m = row.get("year"), row.get("month")
    try:
        if y and m:
            return int(y), int(m)
    except (TypeError, ValueError):
        pass
    mid = row.get("month_id")
    try:
        mid = int(mid)
        return 1980 + (mid - 1) // 12, ((mid - 1) % 12) + 1
    except (TypeError, ValueError):
        return None, None


MAP_PROJ = (1106.1217332949657, -1749.0868092551254, 596.4812925059784)  # same Mercator fit as assets/asean-map.svg

def views():
    """VIEWS (viewsforecasting.org) — machine-learning forecasts of state-based armed conflict,
    country-month level. Open data (the 'fatalities' model), no API key needed. Writes a
    12-month-ahead forecast per ASEAN country: peak monthly probability of conflict (main_dich)
    and expected fatalities (main_mean), plus the monthly series. This is a separate, forward-
    looking layer and is NOT merged into the PREVENT index. Cite: VIEWS, viewsforecasting.org.
    """
    isos = "".join("&iso=" + i for i in COUNTRIES.values())

    def one_get(url, timeout=90):
        # single attempt, no retry — so a 422/404 on a non-existent run fails fast
        req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8", "replace"))

    # The alpha API rejects the 'current' alias (HTTP 422); runs must be named
    # concretely, e.g. fatalities003_2026_08_t01 (model version 003, input-data
    # month, try sequence). A run is released ~end of the following month, so we
    # probe real run labels newest-first and take the first that returns data.
    runs = ["current"]
    y, m = NOW.year, NOW.month
    for _ in range(14):
        for ver, t in (("003", "t01"), ("003", "t02"), ("002", "t01")):
            runs.append(f"fatalities{ver}_{y:04d}_{m:02d}_{t}")
        m -= 1
        if m == 0:
            y -= 1
            m = 12

    rows, run, used, errors, tried = [], "", "", [], 0
    for rn in runs:
        base = f"{VIEWS_API}/{rn}/cm/sb?pagesize=1000{isos}"
        tried += 1
        try:
            page, got = base, []
            for _ in range(30):  # follow paging defensively
                js = one_get(page)
                if not isinstance(js, dict):
                    break
                data = js.get("data") or []
                if isinstance(data, list):
                    got += data
                nxt = (js.get("metadata") or {}).get("next_page")
                if not nxt or nxt == page:
                    break
                page = nxt
            if got:
                rows, run, used = got, rn, base.split("?")[0]
                break
        except Exception as e:
            msg = str(e)
            # 422/404 just means that run label doesn't exist — keep only a few for the log
            if len(errors) < 4:
                errors.append(f"{rn}: {msg[:80]}")
    if not rows:
        raise RuntimeError(f"VIEWS: no run returned data after {tried} tries — " + " | ".join(errors))
    sample_keys = sorted(rows[0].keys()) if isinstance(rows[0], dict) else ["<row is not a dict>"]

    by = {}
    for r in rows:
        if not isinstance(r, dict):
            continue
        iso = _views_iso(r)
        if not iso:
            continue
        y, m = _views_ym(r)
        if not y:
            continue
        fat = _views_num(_views_fat(r))
        prob = _views_num(_views_prob(r))
        by.setdefault(iso, []).append((y * 12 + m, y, m, fat, prob))

    out = {}
    cutoff = NOW.year * 12 + NOW.month  # current month onward
    for iso, lst in by.items():
        name = ISO_TO_NAME.get(iso)
        lst.sort()
        future = [x for x in lst if x[0] >= cutoff] or lst
        nxt12 = future[:12]
        if not nxt12:
            continue
        probs = [x[4] for x in nxt12 if x[4] is not None]
        fats = [x[3] for x in nxt12 if x[3] is not None]
        monthly = [{"date": f"{y:04d}-{m:02d}",
                    "prob": (round(p, 4) if p is not None else None),
                    "fatalities": (round(f, 1) if f is not None else None)}
                   for (_, y, m, f, p) in nxt12]

        def seg(side):
            picks = nxt12[:3] if side == "early" else nxt12[-3:]
            # trend from projected fatalities (x[3]); the ≥1-death probability (x[4])
            # saturates near 1.0 for conflict-affected states, so it can't show a trend
            vals = [x[3] for x in picks if x[3] is not None] or [x[4] for x in picks if x[4] is not None]
            return (sum(vals) / len(vals)) if vals else None

        early, late, trend = seg("early"), seg("late"), "flat"
        if early is not None and late is not None:
            if late > early * 1.15 and (late - early) > 0.5:
                trend = "rising"
            elif late < early * 0.85 and (early - late) > 0.5:
                trend = "falling"

        out[name] = {
            "iso": iso,
            "prob_peak_12m": (round(max(probs), 4) if probs else None),
            "fatalities_sum_12m": (round(sum(fats)) if fats else None),
            "fatalities_peak_12m": (round(max(fats), 1) if fats else None),
            "trend": trend,
            "window": {"start": monthly[0]["date"], "end": monthly[-1]["date"]},
            "monthly": monthly,
        }
    if not out:
        raise RuntimeError("VIEWS rows didn't match ASEAN ISO codes. node=%s keys=%s" % (used, sample_keys[:40]))
    return {"run": run, "node": used, "field_keys": sample_keys[:60], "countries": out}


def _views_get1(url, timeout=90):
    """Single-attempt VIEWS fetch (no retry) so a non-existent run fails fast."""
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8", "replace"))


def _views_run_sums(run):
    """For one VIEWS run, return {country: predicted total fatalities over the run's
    first 12 forecast months} — the 12-month-ahead projection as it stood at that vintage."""
    isos = "".join("&iso=" + i for i in COUNTRIES.values())
    page = f"{VIEWS_API}/{run}/cm/sb?pagesize=1000{isos}"
    rows = []
    for _ in range(30):
        js = _views_get1(page)
        if not isinstance(js, dict):
            break
        rows += js.get("data") or []
        nxt = (js.get("metadata") or {}).get("next_page")
        if not nxt or nxt == page:
            break
        page = nxt
    by = {}
    for r in rows:
        if not isinstance(r, dict):
            continue
        iso = _views_iso(r)
        y, m = _views_ym(r)
        if not iso or not y:
            continue
        fat = _views_num(_views_fat(r))
        by.setdefault(iso, []).append((y * 12 + m, fat))
    out = {}
    for iso, lst in by.items():
        name = ISO_TO_NAME.get(iso)
        if not name:
            continue
        lst.sort()
        first12 = [f for _, f in lst[:12] if f is not None]
        if first12:
            out[name] = round(sum(first12))
    return out


def _ym_minus(y, m, k):
    idx = y * 12 + (m - 1) - k
    return idx // 12, idx % 12 + 1


def backfill_views_history(hist):
    """Fill PAST calendar months with the VIEWS forecast that was current at the time,
    so the trend line has real history right away. Idempotent: only fills gaps, so after
    the first run it fetches at most the one newly-available month. A run with input-month
    M is released ~end of M+1, so during calendar month C the current run is input-month C-2."""
    filled = 0
    for back in range(1, 8):  # the previous 7 calendar months
        cy, cm = _ym_minus(NOW.year, NOW.month, back)
        cal = f"{cy:04d}-{cm:02d}"
        if any("views_fat" in (hist["countries"].get(n, {}).get(cal, {})) for n in hist["countries"]):
            continue  # month already has VIEWS history
        iy, im = _ym_minus(cy, cm, 2)  # run input-month = calendar month minus 2
        sums = None
        for ver, t in (("003", "t01"), ("003", "t02"), ("002", "t01")):
            try:
                sums = _views_run_sums(f"fatalities{ver}_{iy:04d}_{im:02d}_{t}")
                if sums:
                    break
            except Exception:
                continue
        if not sums:
            continue
        for name, fat in sums.items():
            hist["countries"].setdefault(name, {}).setdefault(cal, {})["views_fat"] = fat
        filled += 1
    return filled


def snapshot_history():
    """Append/refresh this month's snapshot of each country's headline risk score
    (the average of the 8 UN-framework factors), its per-factor scores, and the
    VIEWS forecast. Monthly cadence: the current month's entry refreshes on each
    run and past months freeze at their last recorded value. This powers the
    'what changed' and trend views. History is capped at the last 36 months."""
    month = NOW.strftime("%Y-%m")
    a = read("assessments.json", {"countries": []})
    vw = read("views.json", {"countries": {}}).get("countries", {})
    hist = read("history.json", {"countries": {}, "months": []})
    hist.setdefault("countries", {})
    for c in a.get("countries", []):
        name = c.get("name")
        scores = c.get("scores", {}) or {}
        vals = [float(v) for v in scores.values() if isinstance(v, (int, float))]
        if not name or not vals:
            continue
        snap = {"avg": round(sum(vals) / len(vals), 2), "factors": dict(scores)}
        v = vw.get(name) or {}
        if v:
            snap["views_fat"] = v.get("fatalities_sum_12m")
            snap["views_trend"] = v.get("trend")
        hist["countries"].setdefault(name, {})[month] = snap
    # one-time backfill of past months' VIEWS forecasts (fills gaps only)
    try:
        bf = backfill_views_history(hist)
        if bf:
            log("history backfill: filled", bf, "past VIEWS months")
    except Exception as e:
        log("history backfill skipped:", str(e)[:120])
    # recompute the month list and cap to the most recent 36
    months = set()
    for cm in hist["countries"].values():
        months.update(cm.keys())
    keep = set(sorted(months)[-36:])
    for cm in hist["countries"].values():
        for m in [x for x in cm if x not in keep]:
            del cm[m]
    hist["months"] = sorted(keep)
    hist["generated"] = NOW.isoformat(timespec="seconds")
    write("history.json", hist)
    return len(hist["countries"]), len(hist["months"])


def _factor_labels():
    a = read("assessments.json", {"factors": []})
    return {f.get("key"): (f.get("en") or f.get("key")) for f in a.get("factors", []) if f.get("key")}


def _write_feed(items):
    """Write an RSS 2.0 feed so anyone can subscribe to alerts without an account."""
    base = "https://scarecrowwatch.org"
    esc = lambda s: html.escape(str(s), quote=True)
    now = email.utils.format_datetime(NOW)
    parts = ['<?xml version="1.0" encoding="UTF-8"?>',
             '<?xml-stylesheet type="text/xsl" href="feed.xsl"?>',
             '<rss version="2.0" xmlns:atom="http://www.w3.org/2005/Atom"><channel>',
             '<title>Scarecrow Watch — Alerts</title>',
             f'<link>{base}/alerts.html</link>',
             f'<atom:link href="{base}/feed.xml" rel="self" type="application/rss+xml"/>',
             '<description>Mass-atrocity early-warning alerts for the eleven ASEAN states — changes in risk scores and conflict forecasts.</description>',
             '<language>en</language>', f'<lastBuildDate>{now}</lastBuildDate>']
    for it in items[:60]:
        try:
            pub = email.utils.format_datetime(datetime.strptime(it.get("date", "") + " +0000", "%Y-%m-%d %z"))
        except Exception:
            pub = now
        link = base + "/" + it.get("url", "alerts.html")
        parts.append("<item>"
                     f"<title>{esc(it['title'])}</title>"
                     f"<link>{esc(link)}</link>"
                     f'<guid isPermaLink="false">{esc(it["id"])}</guid>'
                     f"<pubDate>{pub}</pubDate>"
                     f"<description>{esc(it.get('detail', ''))}</description>"
                     "</item>")
    parts.append("</channel></rss>")
    with open(os.path.join(ROOT, "feed.xml"), "w", encoding="utf-8") as f:
        f.write("\n".join(parts) + "\n")


def build_alerts():
    """Turn the score + forecast history into an alert feed (JSON for the page, RSS for
    subscribers). Events: a lab risk-score change month-on-month, and a significant VIEWS
    conflict-forecast move (>=15% and >=50 fatalities). Idempotent — each event has a stable
    id and keeps its first-seen date, so daily runs don't duplicate or re-date it."""
    hist = read("history.json", {"countries": {}})
    prev = {it["id"]: it for it in read("alerts.json", {"items": []}).get("items", []) if it.get("id")}
    labels = _factor_labels()
    items = dict(prev)
    today = NOW.strftime("%Y-%m-%d")

    def qurl(name):
        return "index.html#country=" + urllib.parse.quote(name)

    for name, cm in hist.get("countries", {}).items():
        months = sorted(cm.keys())
        scored = [(m, cm[m].get("avg")) for m in months if cm[m].get("avg") is not None]
        for (m0, a0), (m1, a1) in zip(scored, scored[1:]):
            d = round(a1 - a0, 2)
            if d == 0:
                continue
            _id = f"score|{name}|{m1}"
            if _id in items:
                continue
            f0, f1 = cm[m0].get("factors", {}) or {}, cm[m1].get("factors", {}) or {}
            moves = [f"{labels.get(k, k)} {f0[k]}→{f1[k]}" for k in f1 if k in f0 and f0[k] != f1[k]]
            up = d > 0
            items[_id] = {"id": _id, "date": today, "month": m1, "country": name, "type": "score",
                          "dir": "up" if up else "down",
                          "title": f"{name}: risk score {'rose' if up else 'fell'} to {a1:.2f} ({'+' if up else ''}{d:.2f})",
                          "detail": ("Factors changed: " + "; ".join(moves) + ".") if moves else "Overall Lab assessment updated.",
                          "url": qurl(name)}
        vm = [(m, cm[m].get("views_fat")) for m in months if cm[m].get("views_fat") is not None]
        for (m0, v0), (m1, v1) in zip(vm, vm[1:]):
            if not v0:
                continue
            diff, pct = v1 - v0, (v1 - v0) / v0 * 100
            # require a notable move in BOTH relative and absolute terms, so month-to-month
            # vintage churn from a low base doesn't flood the feed with "+400%" non-events
            if abs(pct) < 25 or abs(diff) < 150:
                continue
            _id = f"views|{name}|{m1}"
            if _id in items:
                continue
            up = diff > 0
            items[_id] = {"id": _id, "date": today, "month": m1, "country": name, "type": "views",
                          "dir": "up" if up else "down",
                          "title": f"{name}: conflict forecast {'rose' if up else 'fell'} {abs(pct):.0f}% ({v0:,}→{v1:,})",
                          "detail": f"VIEWS projected state-based conflict fatalities over the next 12 months moved from {v0:,} to {v1:,}. This is a conflict forecast, not an atrocity prediction.",
                          "url": qurl(name)}

    out = sorted(items.values(), key=lambda x: (x.get("month", ""), x.get("type", ""), x.get("country", "")), reverse=True)[:150]
    write("alerts.json", {"generated": NOW.isoformat(timespec="seconds"),
                          "note": "Automated early-warning alerts from month-on-month changes in the risk scores and VIEWS forecasts.",
                          "items": out})
    _write_feed(out)
    return len(out)


# ---------- Incitement & dehumanisation (reports ABOUT hate speech; never the posts themselves) ----------
# Phase 1: we count reports by monitors, UN bodies, rights groups and news that describe hate speech or
# incitement in an ASEAN country, and tag each with a narrative type, target group and severity.
# We never fetch, store or show the hateful posts, and never name accounts.
INC_START = "2026-12-19"
INC_KEEP_DAYS = 400
INC_WINDOW = 28
HS_EN = ('("hate speech" OR incitement OR "incite violence" OR "inciting violence" OR dehumanising OR dehumanizing '
         'OR xenophobia OR xenophobic OR "red-tagging" OR "red-tagged" OR "anti-Rohingya" OR "anti-Muslim" '
         'OR "anti-Chinese" OR "hate campaign" OR "hateful")')
HS_LOCAL = [  # (country, query, hl, gl) — local-language searches; titles need not name the country
    ("Indonesia", '("ujaran kebencian" OR "hasutan kekerasan" OR "rasis terhadap")', "id", "ID"),
    ("Malaysia", '"ucapan kebencian"', "ms", "MY"),  # "perkauman" searches mostly returned politicians condemning racism
    ("Thailand", '("ประทุษวาจา" OR "เฮทสปีช" OR "ปลุกปั่นความเกลียดชัง" OR "เหยียดชาติพันธุ์" OR "เกลียดชังแรงงาน")', "th", "TH"),
    ("Philippines", '("red-tagging" OR "red-tagged" OR "hate speech")', "en-PH", "PH"),
]
# Local-language searches return foreign stories too: a result must carry a hint that it is about this country.
LOCAL_HINT = {
    "Philippines": re.compile(r"philippin\w*|filipino|manila|mindanao|cebu|davao|iloilo|negros|\bCDO\b|cagayan|quezon|luzon|visayas|bicol|bangsamoro|"
                              r"\bNPA\b|\bCHR\b|NTF-ELCAC|Inquirer|Rappler|Philstar|GMA|ABS-CBN|MindaNews|Bulatlat|SunStar|Daily Guardian|NewsLine|"
                              r"\bPNA\b|Daily Tribune|Bombo|Brigada|Interaksyon|BusinessMirror|BusinessWorld|Panay News|Visayan|Mindanao Times|Pinoy", re.I),
}
# Titles in local languages that name another country's people or places belong to that country.
LOCAL_NAMES = {
    "Myanmar": r"เมียนมา|พม่า|โรฮิงญา|Myanmar|Rohingya|Rakhine|ยะไข่",
    "Cambodia": r"กัมพูชา|เขมร|Kamboja",
    "Malaysia": r"มาเลเซีย",
    "Indonesia": r"อินโดนีเซีย",
}
LOCAL_NAMES_RE = {c: re.compile(p, re.I) for c, p in LOCAL_NAMES.items()}
LOCAL_SELF = {"Thailand": re.compile(r"ไทย|Thai", re.I), "Indonesia": re.compile(r"Indonesia|Papua|Aceh", re.I),
              "Malaysia": re.compile(r"Malaysia|Sabah|Sarawak", re.I), "Philippines": re.compile(r"Philippin|Pinoy|Filipino", re.I)}
INC_NOISE = re.compile(r"penyuluhan|sosialisasi|kampanye|gerakan jempol|bijak bermedia|imbau|\bajak\b|webinar|seminar|workshop|training|grant proposal|"
                       r"algorithm|artificial intelligence|\bAI\b|sepak ?bola|football|soccer|Persebaya|Persib|PSSI|\bliga\b|"
                       r"Akta Hasutan|Sedition Act|red[- ]tagged (apartment|building|home|house|business|restaurant|structure)|inspection|storm|"
                       r"how to|tips|explainer|opinion:|op-ed|column|\bbahas\b|membahas|tegaskan komitmen|komitmen menindak|melawan hoaks|bela negara|ingatkan bahaya|\bimbau\w*|BlackPink|Jennie|pantau konten|memantau konten|patroli siber|cyber patroli|linguistik|forensik|"
                       r"perkauman sempit|menilai pada merit|waspadai|\btangkal\w*|lawan hoa(x|ks)|temu netizen|pesan natal|dai kamtibmas|jangan biarkan|memecah ?belah\w*", re.I)
# Blogs and opinion outlets: commentary with no new incident.
INC_NOISE_SRC = re.compile(r"Kompasiana|EJIL", re.I)
# Speech "against" a minister, official or state body that the state prosecutes is a civic-space signal, not incitement.
INC_OFFICIAL = re.compile(r"terhadap (menteri|menko\w*|presiden|wapres|kapolri|kapolda|pejabat|lembaga|polri|tni|pemerintah|gubernur|bupati|wali ?kota|dpr\w*)"
                          r"|against (the )?(minister|president|government|police|officials?)", re.I)
# Police news portals publish arrests and campaigns, not monitoring of incitement.
INC_POLICE_SRC = re.compile(r"Tribratanews", re.I)
HS_RE = re.compile(r"hate[- ]?speech|incit\w*|dehumani[sz]\w*|xenophob\w*|red[- ]tag\w*|anti-(rohingya|muslim|chinese|migrant|immigrant|refugee|foreigner)s?"
                   r"|hate campaign|hateful|racist|racism|genocidal rhetoric|real genocide|slur\w*"
                   r"|ujaran kebencian|hasutan|rasis\w*|ucapan kebencian|perkauman|ประทุษวาจา|เฮทสปีช|ปลุกปั่น|เกลียดชัง|เหยียด|ชังชาติ", re.I)
INC_AWAY = re.compile(r"\b(Israel\w*|Gaza|Palestin\w*|Yerusalem|Jerusalem|Netanyahu|Eisenkot|Ukrain\w*|Russia\w*|Sudan\w*|Europe\w*|America\w*|Australia\w*|India\b|Indian (court|govt|government|police|politician|MP|BJP)|Delhi|BJP|Pakistan\w*|Bangladesh court|Milwaukee|Monaco|Ilhan|Trump|K-?pop|celebrity)\b|เนทันยาฮู|อิสราเอล|ยูเครน|รัสเซีย", re.I)
INC_ENFORCE = re.compile(r"\b(arrest\w*|charged|charges? (filed|against)|detain\w*|sentenc\w*|jail\w*|convict\w*|summon\w*|acquit\w*|remand\w*|indict\w*"
                         r"|police report|lodged a report|sued|lawsuit|ITE law|Section 233|sedition|l[eè]se[- ]?maj\w*)"
                         r"|ditangkap|\btangkap|\bperiksa|memeriksa|dilaporkan|melaporkan|\badukan|mengadukan|dipolisikan|polisikan|menangkap|amankan|mengamankan|selidiki|penyelidikan|penyidikan|diperiksa|tersangka|dipenjara|didakwa|ditahan|จับกุม|แจ้งความ|ดำเนินคดี|ตั้งข้อหา|สั่งฟ้อง|พิพากษา", re.I)
INC_NARR = [  # (key, pattern) — a report can carry several
    ("violence", r"call\w* for (violence|killing|genocide|death)|incit\w* (to )?(violence|genocide|killing|hatred and violence)|real genocide|genocidal|kill (them|all|the)|exterminat\w*|wipe out|hasutan kekerasan|threat\w* to kill|death threat\w*|ปลุกปั่นความรุนแรง|ยุยงให้ใช้ความรุนแรง|ความรุนแรงต่อ"),
    ("dehuman", r"dehumani[sz]\w*|vermin|cockroach\w*|subhuman|infest\w*|\bpests?\b"),
    ("foreign", r"\bbengali\b|illegal (im)?migrants?|foreigners?|xenophob\w*|anti-(migrant|immigrant|refugee|foreigner)s?|pendatang|ต่างด้าว|deport\w*"),
    ("security", r"terroris\w*|invader\w*|invasion|national security|security threat|demographic|islami[sz]ation|jihad\w*|separatis\w*|ภัยความมั่นคง"),
    ("mirror", r"accusation in a mirror|(plan|plot)\w* to (kill|attack|take over)|will (kill|attack) us"),
    ("redtag", r"red[- ]tag\w*|terrorist[- ]tag\w*|communist (sympathi[sz]er|front|label)|npa (supporter|front)|ชังชาติ|ล้มเจ้า"),
]
INC_NARR_RE = [(k, re.compile(p, re.I)) for k, p in INC_NARR]
INC_TGT = [
    ("rohingya", r"rohingya|โรฮิงญา"), ("muslims", r"muslim\w*|islam\w*|มุสลิม"), ("christians", r"christian\w*|church\w*|kristen"),
    ("chinese", r"chinese|tionghoa|cina\b"), ("refugees", r"refugee\w*|migrant\w*|asylum|ผู้ลี้ภัย|แรงงาน|pengungsi"),
    ("ethnic", r"papuan?\w*|karen|kachin|\bchin\b|shan|khmer|cambodian\w*|montagnard|indigenous|ethnic|ชาติพันธุ์|กัมพูชา|เขมร|malay-?muslim|india(n|ns)\b"),
    ("women", r"women|woman|female|gender|perempuan|ผู้หญิง"), ("lgbtq", r"lgbt\w*|gay|lesbian|trans(gender)?\b|queer|ความหลากหลายทางเพศ"),
    ("critics", r"activist\w*|journalist\w*|opposition|critic\w*|defender\w*|student\w*|aktivis|wartawan|นักกิจกรรม|นักข่าว|ผู้เห็นต่าง"),
]
INC_TGT_RE = [(k, re.compile(p, re.I)) for k, p in INC_TGT]
INC_MONITOR = re.compile(r"IIMM|Independent Investigative Mechanism|Burma Human Rights Network|\bBHRN\b|Human Rights Myanmar|Myanmar Witness|"
                         r"Centre for Information Resilience|Progressive Voice|Centre for Independent Journalism|\bCIJ\b|SAFEnet|Karapatan|ARTICLE ?19|"
                         r"Global Witness|Amnesty|Human Rights Watch|OHCHR|UN News|United Nations|Fortify Rights|Dangerous Speech|Komnas HAM|"
                         r"Suhakam|Special Adviser|FORUM-ASIA|Asian Forum for Human Rights|APHR|Asia Pacific Centre for the Responsibility", re.I)
INC_CITES = re.compile(r"\bUN\b|U\.N\.|United Nations|IIMM|rights group\w*|watchdog|monitor\w*|report\w*|study|researchers?|survey|BHRN|SAFEnet|CIJ|Amnesty|HRW|Human Rights Watch|Komnas HAM|Suhakam", re.I)


def _inc_classify(it, country):
    ti = it["title"]
    blob = ti + " " + it.get("text", "")[:400]
    narr = [k for k, rx in INC_NARR_RE if rx.search(blob)] or ["general"]
    tgt = [k for k, rx in INC_TGT_RE if rx.search(blob)]
    sev = 3 if "violence" in narr else 2 if "dehuman" in narr else 1
    src = it.get("source", "")
    tier = 1 if INC_MONITOR.search(src) else 2 if INC_CITES.search(ti) else 3
    enforce = (bool(INC_ENFORCE.search(ti)) and "violence" not in narr) or bool(INC_OFFICIAL.search(ti)) or bool(INC_POLICE_SRC.search(it.get("source", "")))
    return {"country": country, "date": it.get("date") or NOW.strftime("%Y-%m-%d"), "title": ti[:300], "url": it["url"],
            "source": src[:80], "narratives": narr, "targets": tgt, "severity": sev, "tier": tier,
            "bucket": "enforcement" if enforce else "report"}


def _inc_news(q, hl, gl, ceid):
    url = "https://news.google.com/rss/search?" + urllib.parse.urlencode({"q": q, "hl": hl, "gl": gl, "ceid": ceid})
    root = ET.fromstring(http_text(url, tries=3))
    out = []
    for item in root.findall(".//item")[:40]:
        title = (item.findtext("title") or "").strip()
        link = safe_url(item.findtext("link"))
        if not title or not link:
            continue
        src_el = item.find("source")
        source = (src_el.text or "").strip() if src_el is not None and src_el.text else ""
        if source and title.endswith(" - " + source):
            title = title[: -(len(source) + 3)].strip()
        try:
            d = email.utils.parsedate_to_datetime(item.findtext("pubDate") or "").strftime("%Y-%m-%d")
        except Exception:
            d = ""
        out.append({"title": title, "url": link, "source": source, "date": d})
    return out


INC_FRESH_DAYS = 10  # Google News sometimes ignores when:7d; drop anything older on the way in


def _inc_words(t):
    return {w for w in re.findall(r"\w{4,}", t.lower())}


# Names of bodies or places that let us match the same story across languages.
INC_ANCHORS = [re.compile(p, re.I) for p in (
    r"\bUN\b|U\.N\.|United Nations|\bPBB\b|ยูเอ็น|สหประชาชาติ|IIMM|Independent Investigative Mechanism|Mekanisme Investigasi",
    r"\bICJ\b|World Court|International Court of Justice|ศาลโลก|Mahkamah Internasional",
    r"\bCHR\b|Commission on Human Rights|Komnas HAM|Suhakam",
    r"\bCDO\b|Cagayan de Oro",
)]


def _inc_same(x, y):
    if abs((datetime.fromisoformat(y["date"]) - datetime.fromisoformat(x["date"])).days) > 3:
        return False
    w, v = _inc_words(x["title"]), _inc_words(y["title"])
    if w and v and len(w & v) >= 3 and len(w & v) / len(w | v) >= 0.2:
        return True
    shared_anchor = any(rx.search(x["title"]) and rx.search(y["title"]) for rx in INC_ANCHORS)
    tx, ty = set(x.get("targets") or []), set(y.get("targets") or [])
    return shared_anchor and (bool(tx & ty) or not tx or not ty)


def _inc_story(x, pool):
    """Group articles that report the same story (same country, within 3 days; similar title, or the same body or place
    named and the same group targeted, which also matches across languages) under one id."""
    for y in pool:
        if _inc_same(x, y):
            return y.get("story") or y["url"]
    return x["url"]


def incitement(fresh):
    cand, failures = [], 0
    for name in COUNTRIES:
        try:
            for it in _inc_news(f'"{name}" {HS_EN} when:7d', "en-US", "US", "US:en"):
                if TERM_RE[name].search(it["title"]):
                    cand.append((name, it))
        except Exception as e:
            failures += 1
            log("incitement", name, e)
        time.sleep(1.5)
    for name, q, hl, gl in HS_LOCAL:
        try:
            for it in _inc_news(q + " when:7d", hl, gl, f"{gl}:{hl.split('-')[0]}"):
                ti = it["title"]
                if name in LOCAL_HINT and not LOCAL_HINT[name].search(ti + " " + it["source"]):
                    continue
                other = [o for o, rx in LOCAL_NAMES_RE.items() if o != name and rx.search(ti)]
                if other and not (name in LOCAL_SELF and LOCAL_SELF[name].search(ti)):
                    cand.append((other[0], it))  # e.g. a Thai-language story about the Rohingya in Myanmar
                    continue
                if any(TERM_RE[o].search(ti) for o in COUNTRIES if o != name):
                    continue
                cand.append((name, it))
        except Exception as e:
            log("incitement local", name, e)
        time.sleep(1.5)
    for it in fresh:  # signals already fetched today (curated sources, news, ReliefWeb)
        cand.append((it["country"], it))
    if failures == len(COUNTRIES):
        raise RuntimeError("Google News failed for every country")
    store = read("incitement.json", {"countries": {}})
    countries = store.get("countries", {})
    seen = {}
    for c, items in countries.items():
        for x in items:
            # Re-check stored items against today's rules, so rule fixes also apply to what was collected before.
            ti = x.get("title", "")
            if not HS_RE.search(ti) and x.get("via") != CURATED:
                continue
            if INC_AWAY.search(ti) or INC_NOISE.search(ti) or INC_NOISE_SRC.search(x.get("source", "")):
                continue
            y = _inc_classify(x, c)
            y["date"], y["via"] = x["date"], x.get("via", "")
            seen[(c, x["url"].split("?")[0].rstrip("/"))] = y
    added = 0
    oldest = (NOW - timedelta(days=INC_FRESH_DAYS)).strftime("%Y-%m-%d")
    for c, it in cand:
        ti = it.get("title", "")
        if not ti or not HS_RE.search(ti + " " + it.get("text", "")[:300]) or INC_AWAY.search(ti) or INC_NOISE.search(ti) or INC_NOISE_SRC.search(it.get("source", "")):
            continue
        if not it.get("date") or it["date"] < oldest:
            continue
        if not HS_RE.search(ti) and it.get("via") != CURATED:
            continue  # broad news: the title itself must be about hate speech / incitement
        key = (c, it["url"].split("?")[0].rstrip("/"))
        if key in seen:
            continue
        x = _inc_classify(it, c)
        x["via"] = it.get("via", "")
        seen[key] = x
        added += 1
    # Group stories afresh each run, oldest first, so the first article of an event gives the story its id.
    by_c = {}
    for (c, _), x in sorted(seen.items(), key=lambda kv: (kv[1]["date"], kv[1]["tier"])):
        x["story"] = _inc_story(x, by_c.setdefault(c, []))
        by_c[c].append(x)
    keep = (NOW - timedelta(days=INC_KEEP_DAYS)).strftime("%Y-%m-%d")
    out = {name: [] for name in COUNTRIES}
    for (c, _), x in seen.items():
        if x["date"] >= keep and c in out:
            out[c].append(x)
    for c in out:
        out[c].sort(key=lambda x: (x["date"], -x["tier"]), reverse=True)
    write("incitement.json", {
        "generated": NOW.isoformat(timespec="seconds"),
        "started": INC_START, "window_days": INC_WINDOW,
        "note": "Reports ABOUT hate speech, incitement and dehumanisation in each country, from monitors, UN bodies, rights groups "
                "and news. We do not collect or show the posts themselves and never name accounts. Narrative, target and severity tags "
                "are assigned automatically from titles and may be wrong. Articles on the same story share a 'story' id. Reports about hate-speech laws used to arrest or charge "
                "people are kept apart (bucket 'enforcement') and not counted as incitement. No trend claims before 8 weeks of data. "
                "This layer never changes risk scores.",
        "countries": out})
    return added


def main():
    os.makedirs(DATA, exist_ok=True)
    meta = read("meta.json", {"sources": {}})
    meta.setdefault("sources", {})
    old_sig = read("signals.json", {"items": []})
    stamp = NOW.isoformat(timespec="seconds")
    fresh = []

    for key, fn in (("reliefweb", reliefweb), ("googlenews", google_news), ("partners", partner_sources)):
        try:
            items = fn()
            fresh += items
            meta["sources"][key] = {"status": "ok", "updated": stamp, "count": len(items), "error": None}
            log(key, "ok", len(items))
        except Exception as e:
            prev = meta["sources"].get(key, {})
            meta["sources"][key] = {**prev, "status": "error", "checked": stamp, "error": str(e)[:300]}
            log(key, "FAILED", e)

    write("signals.json", {"generated": stamp, "window_days": SIGNAL_DAYS,
                           "items": merge_signals(fresh, old_sig.get("items", []))})

    try:
        n = incitement(fresh)
        meta["sources"]["incitement"] = {"status": "ok", "updated": stamp, "count": n, "error": None}
        log("incitement ok", n, "new reports")
    except Exception as e:
        prev = meta["sources"].get("incitement", {})
        meta["sources"]["incitement"] = {**prev, "status": "error", "checked": stamp, "error": str(e)[:300]}
        log("incitement FAILED", e)

    try:
        disp = unhcr()
        old = read("displacement.json", {}).get("countries", {})
        write("displacement.json", {"generated": stamp, "source": "UNHCR Refugee Data Finder",
                                    "countries": {**old, **disp}})
        meta["sources"]["unhcr"] = {"status": "ok", "updated": stamp, "count": len(disp), "error": None}
        log("unhcr ok", len(disp))
    except Exception as e:
        prev = meta["sources"].get("unhcr", {})
        meta["sources"]["unhcr"] = {**prev, "status": "error", "checked": stamp, "error": str(e)[:300]}
        log("unhcr FAILED", e)

    try:
        wb = worldbank()
        old = read("indicators.json", {}).get("indicators", {})
        write("indicators.json", {"generated": stamp, "source": "World Bank WDI", "indicators": {**old, **wb}})
        meta["sources"]["worldbank"] = {"status": "ok", "updated": stamp, "count": len(wb), "error": None}
        log("worldbank ok", len(wb))
    except Exception as e:
        prev = meta["sources"].get("worldbank", {})
        meta["sources"]["worldbank"] = {**prev, "status": "error", "checked": stamp, "error": str(e)[:300]}
        log("worldbank FAILED", e)

    for key, fn in (("vdem", owid), ("ucdp", ucdp)):
        try:
            got = fn()
            old = read("indicators.json", {}).get("indicators", {})
            write("indicators.json", {"generated": stamp, "source": "World Bank WDI, V-Dem via OWID, UCDP", "indicators": {**old, **got}})
            meta["sources"][key] = {"status": "ok", "updated": stamp, "count": len(got), "error": None}
            log(key, "ok", len(got))
        except Exception as e:
            prev = meta["sources"].get(key, {})
            meta["sources"][key] = {**prev, "status": "error", "checked": stamp, "error": str(e)[:300]}
            log(key, "FAILED", e)

    try:
        d = dtm()
        write("dtm.json", {"generated": stamp, "source": "IOM DTM (IDP, Admin 0)", "countries": d})
        meta["sources"]["dtm"] = {"status": "ok", "updated": stamp, "count": len(d), "error": None}
        log("dtm ok", len(d))
    except Exception as e:
        prev = meta["sources"].get("dtm", {})
        meta["sources"]["dtm"] = {**prev, "status": "error", "checked": stamp, "error": str(e)[:300]}
        log("dtm FAILED", e)

    try:
        v = views()
        write("views.json", {"generated": stamp,
                             "source": "VIEWS (Violence & Impacts Early-Warning System)",
                             "url": "https://viewsforecasting.org",
                             "model": "fatalities — state-based armed conflict, country-month",
                             "node": v.get("node", "current/cm/sb"), "run": v.get("run", ""),
                             "note": "Forward-looking forecast layer; shown alongside PREVENT, never averaged into it.",
                             "countries": v.get("countries", {})})
        meta["sources"]["views"] = {"status": "ok", "updated": stamp, "count": len(v.get("countries", {})),
                                    "node": v.get("node", ""), "field_keys": v.get("field_keys", []), "error": None}
        log("views ok", len(v.get("countries", {})))
    except Exception as e:
        prev = meta["sources"].get("views", {})
        meta["sources"]["views"] = {**prev, "status": "error", "checked": stamp, "error": str(e)[:300]}
        log("views FAILED", e)

    try:
        nc, nm = snapshot_history()
        meta["sources"]["history"] = {"status": "ok", "updated": stamp, "count": nc, "months": nm, "error": None}
        log("history ok", nc, "countries,", nm, "months")
    except Exception as e:
        prev = meta["sources"].get("history", {})
        meta["sources"]["history"] = {**prev, "status": "error", "checked": stamp, "error": str(e)[:300]}
        log("history FAILED", e)

    try:
        na = build_alerts()
        meta["sources"]["alerts"] = {"status": "ok", "updated": stamp, "count": na, "error": None}
        log("alerts ok", na)
    except Exception as e:
        prev = meta["sources"].get("alerts", {})
        meta["sources"]["alerts"] = {**prev, "status": "error", "checked": stamp, "error": str(e)[:300]}
        log("alerts FAILED", e)

    try:
        held = review_auto(read("indicators.json", {}).get("indicators", {}))
        meta["auto_review"] = {"pending": held, "checked": stamp}
        log("review", held, "held for Lab review")
    except Exception as e:
        log("review FAILED", e)

    try:
        write("factbook_auto.json", {"generated": stamp, "source": "World Bank WDI", "countries": factbook_numbers()})
        meta["sources"]["factbook"] = {"status": "ok", "updated": stamp, "error": None}
    except Exception as e:
        prev = meta["sources"].get("factbook", {})
        meta["sources"]["factbook"] = {**prev, "status": "error", "checked": stamp, "error": str(e)[:300]}
        log("factbook FAILED", e)

    try:
        held = review_leaders(wikidata_leaders())
        rv = read("auto_review.json", {"pending": []})
        rv["pending"] = [x for x in rv.get("pending", []) if x.get("kind") != "leader"] + held
        write("auto_review.json", rv)
        meta["sources"]["wikidata"] = {"status": "ok", "updated": stamp, "count": len(held), "error": None}
        log("wikidata ok", len(held), "leader changes held")
    except Exception as e:
        prev = meta["sources"].get("wikidata", {})
        meta["sources"]["wikidata"] = {**prev, "status": "error", "checked": stamp, "error": str(e)[:300]}
        log("wikidata FAILED", e)

    meta["last_run"] = stamp
    write("meta.json", meta)
    # Exit 0 even on partial failure, so the workflow still commits what worked.


if __name__ == "__main__":
    main()
