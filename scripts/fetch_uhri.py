#!/usr/bin/env python3
"""Fetch UN human rights recommendations for the 11 ASEAN states from the
OHCHR Universal Human Rights Index (UHRI).

Source: https://uhri.ohchr.org/en/our-data-api (full export, updated daily by OHCHR).

Stage 1 (discovery). The UHRI export schema is not documented publicly, so this
script keeps the ASEAN records as they come (gzip) and writes a small summary
with the field names, per-country counts and a few sample records. The public
site does not read these files yet; they are for the Lab to design the
"UN scrutiny" panel from real data.

Outputs:
  data/uhri_summary.json      schema, counts, samples (small, human-readable)
  data/uhri_asean.json.gz     all ASEAN records, raw fields
  data/meta.json              sources.uhri status
"""
import datetime as dt
import gzip
import json
import os
import sys
import tempfile
import time
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA = os.path.join(ROOT, "data")
URL = "https://uhri.ohchr.org/api/uhri/export-results/export-full-en.json"
UA = "ScarecrowWatch/1.0 (https://scarecrowwatch.org; non-profit early-warning dashboard)"

# Names as UN documents spell them, plus common short forms.
ASEAN = {
    "Brunei Darussalam": ["brunei darussalam", "brunei"],
    "Cambodia": ["cambodia"],
    "Indonesia": ["indonesia"],
    "Laos": ["lao people's democratic republic", "lao people’s democratic republic", "lao pdr", "laos"],
    "Malaysia": ["malaysia"],
    "Myanmar": ["myanmar", "burma"],
    "Philippines": ["philippines"],
    "Singapore": ["singapore"],
    "Thailand": ["thailand"],
    "Timor-Leste": ["timor-leste", "timor leste", "east timor"],
    "Viet Nam": ["viet nam", "vietnam"],
}


def log(*a):
    print("[uhri]", *a, flush=True)


def download(path, tries=3):
    last = None
    for i in range(tries):
        try:
            req = urllib.request.Request(URL, headers={"User-Agent": UA, "Accept": "application/json"})
            with urllib.request.urlopen(req, timeout=600) as r, open(path, "wb") as f:
                n = 0
                while True:
                    chunk = r.read(1 << 20)
                    if not chunk:
                        break
                    f.write(chunk)
                    n += len(chunk)
            log("downloaded", round(n / 1e6, 1), "MB")
            return n
        except Exception as e:  # network error or HTTP error
            last = e
            log("download attempt", i + 1, "failed:", e)
            time.sleep(10 * (i + 1))
    raise RuntimeError(f"UHRI download failed: {last}")


def find_records(obj):
    """Return the list of record dicts, wherever the export keeps it."""
    if isinstance(obj, list):
        return obj
    if isinstance(obj, dict):
        for k in ("data", "results", "items", "records", "hits"):
            if isinstance(obj.get(k), list):
                return obj[k]
        best = max((v for v in obj.values() if isinstance(v, list)), key=len, default=None)
        if best is not None:
            return best
    raise RuntimeError("could not find a list of records in the UHRI export")


def strings(v):
    """All strings inside a value (str, list, dict), flattened."""
    if isinstance(v, str):
        yield v
    elif isinstance(v, dict):
        for x in v.values():
            yield from strings(x)
    elif isinstance(v, list):
        for x in v:
            yield from strings(x)


def country_keys(rec):
    # the country the recommendation is ADDRESSED to; skip "recommending state/country" fields,
    # or Thailand's recommendations to other states would be counted as recommendations to Thailand
    out = []
    for k in rec:
        low = k.lower()
        if "recommend" in low or "author" in low or "by" in low.split():
            continue
        if "countr" in low or low in ("state", "state under review", "sur"):
            out.append(k)
    return out


def asean_of(rec, keys):
    found = set()
    for k in keys:
        for s in strings(rec.get(k)):
            low = s.lower()
            for name, alts in ASEAN.items():
                if any(a in low for a in alts):
                    found.add(name)
    return sorted(found)


def short_value_counts(records, limit=25):
    """For each field whose values are short, the most common values (to learn the vocabularies)."""
    counts, long_fields = {}, set()
    for rec in records:
        for k, v in rec.items():
            if k in long_fields:
                continue
            vals = [str(v)] if isinstance(v, (int, float, bool)) else list(strings(v))
            if any(len(s) > 80 for s in vals):
                long_fields.add(k)
                counts.pop(k, None)
                continue
            c = counts.setdefault(k, {})
            for s in vals:
                c[s] = c.get(s, 0) + 1
    for k in long_fields:
        counts[k] = None
    out = {}
    for k, c in counts.items():
        if c is None:
            out[k] = "(long text)"
        else:
            out[k] = dict(sorted(c.items(), key=lambda x: -x[1])[:limit])
    return out


def update_meta(status, count=None, error=None):
    p = os.path.join(DATA, "meta.json")
    try:
        with open(p, encoding="utf-8") as f:
            meta = json.load(f)
    except Exception:
        meta = {"sources": {}}
    stamp = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
    prev = meta.setdefault("sources", {}).get("uhri", {})
    if status == "ok":
        meta["sources"]["uhri"] = {"status": "ok", "updated": stamp, "count": count, "error": None}
    else:
        meta["sources"]["uhri"] = {**prev, "status": "error", "checked": stamp, "error": str(error)[:300]}
    with open(p, "w", encoding="utf-8") as f:
        json.dump(meta, f, ensure_ascii=False, indent=1)
        f.write("\n")


def main():
    os.makedirs(DATA, exist_ok=True)
    try:
        with tempfile.TemporaryDirectory() as tmp:
            raw = os.path.join(tmp, "uhri.json")
            size = download(raw)
            with open(raw, encoding="utf-8-sig") as f:
                doc = json.load(f)
        records = [r for r in find_records(doc) if isinstance(r, dict)]
        log("records in export:", len(records))
        if not records:
            raise RuntimeError("UHRI export has no records")
        keys = sorted({k for r in records[:2000] for k in r})
        ckeys = sorted({k for r in records[:2000] for k in country_keys(r)})
        log("fields:", keys)
        log("country fields:", ckeys)
        if not ckeys:
            raise RuntimeError(f"no country field found among {keys}")

        asean, per = [], {n: 0 for n in ASEAN}
        for r in records:
            hit = asean_of(r, ckeys)
            if hit:
                asean.append(r)
                for n in hit:
                    per[n] += 1
        log("ASEAN records:", len(asean), per)
        if not asean:
            raise RuntimeError("no ASEAN records matched; check the country field names")

        stamp = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
        with gzip.open(os.path.join(DATA, "uhri_asean.json.gz"), "wt", encoding="utf-8") as f:
            json.dump({"generated": stamp, "source": "OHCHR Universal Human Rights Index",
                       "url": URL, "items": asean}, f, ensure_ascii=False)
        thai = [r for r in asean if "Thailand" in asean_of(r, ckeys)]
        summary = {
            "generated": stamp,
            "source": "OHCHR Universal Human Rights Index (uhri.ohchr.org)",
            "url": URL,
            "note": "Discovery stage: not shown on the site yet.",
            "export_mb": round(size / 1e6, 1),
            "export_records": len(records),
            "fields": keys,
            "country_fields": ckeys,
            "asean_records": len(asean),
            "per_country": per,
            "field_values_asean": short_value_counts(asean),
            "samples_thailand": thai[:5],
        }
        with open(os.path.join(DATA, "uhri_summary.json"), "w", encoding="utf-8") as f:
            json.dump(summary, f, ensure_ascii=False, indent=1)
            f.write("\n")
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        import build_uhri_panel
        build_uhri_panel.build()
        update_meta("ok", count=len(asean))
        log("done")
    except Exception as e:
        log("FAILED", e)
        update_meta("error", error=e)
        sys.exit(0)  # keep the workflow green; the error is recorded in meta.json


if __name__ == "__main__":
    main()
