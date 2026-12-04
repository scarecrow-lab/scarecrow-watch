#!/usr/bin/env python3
"""Build data/uhri_panel.json (the "UN scrutiny" panel) from data/uhri_asean.json.gz.

Keeps only recommendations and observations whose UHRI themes or affected groups
bear on mass-atrocity risk (lists below), then summarises them per ASEAN state.
These counts describe what UN mechanisms have raised. They are NOT a risk score.
"""
import collections
import gzip
import html
import json
import os
import re

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA = os.path.join(ROOT, "data")

# UHRI vocabulary -> short label used on the site
THEMES = {
    "International criminal & humanitarian law (including crimes against humanity, war crimes, genocide)": "Atrocity crimes & IHL",
    "Extrajudicial, summary or arbitrary executions": "Extrajudicial executions",
    "Enforced disappearances": "Enforced disappearances",
    "Prohibition of torture & ill-treatment (including cruel, inhuman or degrading treatment)": "Torture & ill-treatment",
    "Arbitrary arrest & detention": "Arbitrary detention",
    "Rule of law & impunity": "Rule of law & impunity",
    "Transitional justice": "Transitional justice",
    "Racial discrimination": "Racial discrimination",
    "Freedom of thought, conscience & religion": "Freedom of religion",
    "Freedom of opinion and expression & access to information": "Freedom of expression",
    "Right to peaceful assembly": "Peaceful assembly",
    "Freedom of association": "Freedom of association",
    "Derogation & state of emergency": "State of emergency",
    "Human rights & counter-terrorism": "Counter-terrorism",
    "Right to life": "Right to life",
}
GROUPS = {
    "Minorities/ racial, ethnic, linguistic, religious or descent-based groups": "Minorities",
    "Refugees & asylum seekers": "Refugees & asylum seekers",
    "Internally displaced persons": "Internally displaced persons",
    "Stateless persons": "Stateless persons",
    "Migrants": "Migrants",
    "Indigenous peoples": "Indigenous peoples",
    "Persons affected by armed conflict": "Persons affected by armed conflict",
    "Human rights defenders & activists": "Human rights defenders",
    "Disappeared persons": "Disappeared persons",
}
COUNTRIES = {  # UHRI name -> site name
    "Brunei Darussalam": "Brunei", "Cambodia": "Cambodia", "Indonesia": "Indonesia",
    "Lao People's Democratic Republic": "Laos", "Malaysia": "Malaysia", "Myanmar": "Myanmar",
    "Philippines": "Philippines", "Singapore": "Singapore", "Thailand": "Thailand",
    "Timor-Leste": "Timor-Leste", "Viet Nam": "Vietnam",
}
RECENT_FROM = "2022"
# UHRI search page per country (UHRI uses its own country IDs). Missing ones get no link.
UHRI_SEARCH = "https://uhri.ohchr.org/en/search-human-rights-recommendations?countries="
UHRI_COUNTRY_IDS = {
    "Brunei": "f4557f1b-a2d5-4bcd-ac4d-6b1dcb666f35",
    "Cambodia": "7f45c100-6868-4517-9043-f4946bb619c1",
    "Indonesia": "e5c74fe9-c74d-4e2b-b818-cec179d5754b",
    "Laos": "52a619f0-b04e-40fd-881f-e60868d87fac",
    "Malaysia": "80787930-2ce1-4bc9-8142-988eafe52c6d",
    "Myanmar": "3251dccf-0213-458d-bf38-016991aa8b57",
    "Philippines": "24da9f5d-3c6f-481f-91dd-2ff50dcba981",
    "Singapore": "4abfc7d4-ea02-499c-a23e-073a9eec4263",
    "Thailand": "7febc4fa-9266-4b8e-8df7-9d49bf19de95",
    "Timor-Leste": "3921c4b7-03df-4ac0-a660-8f01a7997353",
    "Vietnam": "ee95376a-f26a-49d7-be1f-3ee3e5900151",
}
# Broad tags that alone do not make an item worth featuring in "latest"
WEAK_ALONE = {"Rule of law & impunity", "Right to life", "Migrants", "Freedom of association"}


def lst(v):
    return [str(x).strip() for x in v] if isinstance(v, list) else []


def clean(t):
    t = re.sub(r"<h\d[^>]*>.*?</h\d>", " ", t or "", flags=re.S)
    t = html.unescape(re.sub(r"<[^>]+>", " ", t))
    t = re.sub(r"\s+", " ", t).strip()
    t = re.sub(r"^\(?\d{1,3}(\.\d+)*\)?\s*\.?\s*", "", t)  # leading paragraph number
    return t


def cut(t, n=320):
    return t if len(t) <= n else t[:n].rsplit(" ", 1)[0] + "…"


def item(r, th, gp):
    return {
        "date": (r.get("PublicationDate") or "")[:10],
        "body": (r.get("Body") or "").lstrip("- ").strip(),
        "symbol": r.get("Symbol") or "",
        "doc": r.get("DocumentId") or "",
        "text": cut(clean(r.get("Text"))),
        "position": ", ".join(lst(r.get("UprPositions"))),
        "by": ", ".join(lst(r.get("UprRecommendingCountry"))),
        "tags": [THEMES[x] for x in th][:3] + [GROUPS[x] for x in gp][:2],
    }


def one_per_doc(rows, n, per=1):
    """Newest first, at most `per` items from the same UN document, so the list shows several mechanisms."""
    seen, out = collections.Counter(), []
    for x in rows:
        sym = x[0].get("Symbol")
        if seen[sym] < per:
            out.append(x)
            seen[sym] += 1
        if len(out) == n:
            break
    return out


def build():
    with gzip.open(os.path.join(DATA, "uhri_asean.json.gz"), "rt", encoding="utf-8") as f:
        src = json.load(f)
    recs = src.get("items", [])
    out = {}
    for uhri_name, site in COUNTRIES.items():
        rs = [r for r in recs if uhri_name in lst(r.get("Countries"))]
        rel = []
        for r in rs:
            th = [x for x in lst(r.get("Themes")) if x in THEMES]
            gp = [x for x in lst(r.get("AffectedPersons")) if x in GROUPS]
            if th or gp:
                rel.append((r, th, gp))
        upr = [lst(r.get("UprPositions")) for r, _, _ in rel if (r.get("Body") or "").strip() == "- UPR"]
        themes = collections.Counter(THEMES[x] for _, th, _ in rel for x in th)
        groups = collections.Counter(GROUPS[x] for _, _, gp in rel for x in gp)
        by_date = lambda x: x[0].get("PublicationDate") or ""
        strong = lambda x: bool(({THEMES[t] for t in x[1]} | {GROUPS[g] for g in x[2]}) - WEAK_ALONE)
        latest = sorted([x for x in rel if "Recommendation" in (x[0].get("AnnotationType") or "") and strong(x)],
                        key=by_date, reverse=True)
        noted = sorted([x for x in rel if (x[0].get("Body") or "").strip() == "- UPR"
                        and lst(x[0].get("UprPositions")) == ["Noted"]], key=by_date, reverse=True)
        out[site] = {
            "total": len(rs),
            "uhri_url": (UHRI_SEARCH + UHRI_COUNTRY_IDS[site]) if site in UHRI_COUNTRY_IDS else None,
            "relevant": len(rel),
            "relevant_recent": sum(1 for r, _, _ in rel if (r.get("PublicationDate") or "")[:4] >= RECENT_FROM),
            "recent_from": RECENT_FROM,
            "upr_supported": sum(1 for p in upr if p == ["Supported"]),
            "upr_noted": sum(1 for p in upr if p == ["Noted"]),
            "latest_date": max(((r.get("PublicationDate") or "")[:10] for r in rs), default=None),
            "themes": themes.most_common(6),
            "groups": groups.most_common(6),
            "latest": [item(*x) for x in one_per_doc(latest, 4)],
            "noted": [item(*x) for x in one_per_doc(noted, 3, per=2)],
        }
    panel = {
        "generated": src.get("generated"),
        "source": "OHCHR Universal Human Rights Index (uhri.ohchr.org)",
        "note": "What UN human rights mechanisms (UPR, treaty bodies, special procedures) have raised on "
                "themes and groups relevant to atrocity risk. Counts of recommendations, not a risk score.",
        "themes_used": list(THEMES.values()),
        "groups_used": list(GROUPS.values()),
        "countries": out,
    }
    with open(os.path.join(DATA, "uhri_panel.json"), "w", encoding="utf-8") as f:
        json.dump(panel, f, ensure_ascii=False, indent=1)
        f.write("\n")
    return panel


if __name__ == "__main__":
    p = build()
    for k, v in p["countries"].items():
        print(f"{k:18} total {v['total']:5}  relevant {v['relevant']:5}  since {v['recent_from']} {v['relevant_recent']:4}  "
              f"UPR supported {v['upr_supported']:4} noted {v['upr_noted']:4}  latest {v['latest_date']}")
