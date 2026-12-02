"""
Worldwide location data + typeahead API.

Hierarchy is country-dependent, e.g.
    India          Country -> State / UT -> District -> City / Area
    United States  Country -> State -> County -> City
    Australia      Country -> State / Territory -> Region / Council -> City / Suburb
    Vietnam        Country -> Province -> City / Town         (no district level in the data)

Data lives in ./data/geo (built by tools/build_geo_data.py) and is loaded lazily, one country at a time.
"""
import gzip
import json
import os
import threading
import unicodedata
from functools import lru_cache

from flask import Blueprint, jsonify, request

import settings_store

bp = Blueprint("geo", __name__)
_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "geo")
_LOCK = threading.Lock()
LIMIT = 15


def _fold(text):
    """Lower-case + strip accents so 'Zurich' finds 'Zürich' and 'hyd' finds 'Hyderabad'."""
    text = unicodedata.normalize("NFKD", str(text or "")).encode("ascii", "ignore").decode("ascii")
    return text.lower().strip()


@lru_cache(maxsize=1)
def countries():
    try:
        with open(os.path.join(_DIR, "countries.json"), encoding="utf-8") as fh:
            rows = json.load(fh)
    except OSError:
        return []
    return rows


@lru_cache(maxsize=1)
def _country_map():
    return {c["c"]: c for c in countries()}


@lru_cache(maxsize=1)
def dial_codes():
    """[{code, name, dial}] for phone-country selects (every country that has a dial code)."""
    return [{"code": c["c"], "name": c["n"], "dial": c["d"]} for c in countries() if c["d"]]


@lru_cache(maxsize=64)
def _country(cc):
    cc = (cc or "").upper()
    path = os.path.join(_DIR, f"{cc}.json.gz")
    if not cc.isalpha() or len(cc) != 2 or not os.path.exists(path):
        return None
    with gzip.open(path, "rt", encoding="utf-8") as fh:
        data = json.load(fh)
    for st in data["states"]:
        st["_f"] = _fold(st["n"])
    return data


@lru_cache(maxsize=1)
def _places():
    path = os.path.join(_DIR, "places_index.json.gz")
    if not os.path.exists(path):
        return [], []
    with gzip.open(path, "rt", encoding="utf-8") as fh:
        rows = json.load(fh)
    return rows, [_fold(r[0]) for r in rows]


def _match(names, q, limit=LIMIT, keep_order=False):
    """Prefix matches first (shortest/closest name first), then word-prefix matches, then substring matches.
    Case- and accent-insensitive; duplicates removed."""
    qf = _fold(q)
    if not qf:
        return list(names[:limit])
    starts, words, inside, seen = [], [], [], set()
    for n in names:
        f = _fold(n)
        if f in seen:
            continue
        spaced = " " + f.replace("-", " ").replace("(", " ")
        if f.startswith(qf):
            starts.append((len(f), f, n))
        elif (" " + qf) in spaced:
            words.append((len(f), f, n))
        elif qf in f:
            inside.append((len(f), f, n))
        else:
            continue
        seen.add(f)
        if len(starts) >= 800:                               # plenty to rank; keeps huge lists fast
            break
    if keep_order:                                           # caller already ranked the list (e.g. by population)
        return [t[2] for t in starts + words + inside][:limit]
    out = [t[2] for t in sorted(starts)] + [t[2] for t in sorted(words)] + [t[2] for t in sorted(inside)]
    return out[:limit]


def _state(data, name):
    f = _fold(name)
    return next((s for s in data["states"] if s["_f"] == f), None)


# ------------------------------------------------------------------ helpers --
def format_location(city="", district="", state="", country_code=""):
    """'Hyderabad, Telangana, India' (district only shown when no city was chosen)."""
    cname = (_country_map().get((country_code or "").upper()) or {}).get("n", "")
    parts = [city or district, state, cname]
    out = []
    for p in parts:
        p = (p or "").strip()
        if p and p not in out:
            out.append(p)
    return ", ".join(out)


def country_name(code):
    return (_country_map().get((code or "").upper()) or {}).get("n", "")


def location_matches(query, location):
    """True if a job/profile location satisfies a typed or picked location ("Hyderabad, Telangana, India" or "Hyd").
    City/area (first part) is what has to match; this keeps old short names such as 'Sydney, NSW' working."""
    q = [_fold(t) for t in str(query or "").split(",") if t.strip()]
    if not q:
        return True
    loc = _fold(location)
    return q[0] in loc or all(t in loc for t in q)


# --------------------------------------------------------------------- API --
def _json(payload):
    resp = jsonify(payload)
    # short cache: the admin can switch between "Australia only" and "Worldwide" at any time
    resp.headers["Cache-Control"] = "private, max-age=60"
    return resp


def _scoped_country(code):
    """Load a country's data only if the admin's location scope allows it."""
    return _country(code) if settings_store.allowed_country(code) else None


@bp.get("/api/geo/scope")
def api_scope():
    scope = settings_store.location_scope()
    au = _country_map().get(settings_store.DEFAULT_COUNTRY, {})
    return _json({"scope": scope, "label": settings_store.SCOPES[scope],
                  "country": None if scope == "WORLD" else {"code": au.get("c", "AU"), "name": au.get("n", "Australia")}})


@bp.get("/api/geo/countries")
def api_countries():
    q = request.args.get("q", "")
    rows = [c for c in countries() if settings_store.allowed_country(c["c"])]
    if request.args.get("all"):
        return _json([{"code": c["c"], "name": c["n"], "dial": c["d"]} for c in rows])
    qf = _fold(q)
    if not qf:
        top = sorted(rows, key=lambda c: -(c.get("p") or 0))[:LIMIT]
        return _json([{"code": c["c"], "name": c["n"], "dial": c["d"], "flag": c.get("e", "")} for c in top])
    exact = [c for c in rows if qf in (c["c"].lower(), c["i3"].lower())]
    pref = [c for c in rows if _fold(c["n"]).startswith(qf) and c not in exact]
    sub = [c for c in rows if qf in _fold(c["n"]) and c not in exact and c not in pref]
    out = (exact + pref + sub)[:LIMIT]
    return _json([{"code": c["c"], "name": c["n"], "dial": c["d"], "flag": c.get("e", "")} for c in out])


@bp.get("/api/geo/meta/<cc>")
def api_meta(cc):
    d = _scoped_country(cc)
    if not d:
        return _json({"ok": False, "labels": ["Region", "", "City"], "has_state": False, "has_district": False})
    lab = d["labels"]
    has_state = any(s["n"] for s in d["states"])
    has_district = bool(lab[1]) and any(s["d"] for s in d["states"])
    return _json({"ok": True, "code": d["code"], "name": d["name"], "labels": lab, "has_state": has_state, "has_district": has_district})


@bp.get("/api/geo/states")
def api_states():
    d = _scoped_country(request.args.get("country"))
    if not d:
        return _json([])
    names = [s["n"] for s in d["states"] if s["n"]]
    return _json(_match(names, request.args.get("q", "")))


@bp.get("/api/geo/districts")
def api_districts():
    d = _scoped_country(request.args.get("country"))
    if not d:
        return _json([])
    st = _state(d, request.args.get("state", ""))
    pool = st["d"] if st else [x for s in d["states"] for x in s["d"]]
    return _json(_match(sorted({x["n"] for x in pool}), request.args.get("q", "")))


@bp.get("/api/geo/cities")
def api_cities():
    d = _scoped_country(request.args.get("country"))
    if not d:
        return _json([])
    st = _state(d, request.args.get("state", ""))
    dist = _fold(request.args.get("district", ""))
    states = [st] if st else d["states"]
    pool = []
    for s in states:
        if dist:
            for x in s["d"]:
                if _fold(x["n"]) == dist:
                    pool.extend(x["c"])
        else:
            pool.extend(s["c"])
            for x in s["d"]:
                pool.extend(x["c"])
    q = request.args.get("q", "")
    # biggest cities first ("mel" -> Melbourne before Melton), then everything else
    members = set(pool)
    boosted = _match([n for n in d.get("top", []) if n in members], q, keep_order=True)
    rest = [n for n in _match(pool, q) if n not in boosted]
    qf = _fold(q)
    starts = lambda n: _fold(n).startswith(qf)
    ranked = [n for n in boosted if starts(n)] + [n for n in rest if starts(n)] + [n for n in boosted + rest if not starts(n)]
    return _json(ranked[:LIMIT])


@bp.get("/api/geo/search")
def api_search():
    """Global city search: typing 'hyd' returns 'Hyderabad, Telangana, India' first (biggest cities rank first)."""
    from bisect import bisect_left
    qf = _fold(request.args.get("q", ""))
    if len(qf) < 2:
        return _json([])
    rows, folded = _places()
    cmap = _country_map()
    cc_filter = (request.args.get("country") or "").upper()
    if settings_store.location_scope() != "WORLD":
        cc_filter = settings_store.DEFAULT_COUNTRY             # admin set "Australia only"
    hits, i = [], bisect_left(folded, qf)
    while i < len(folded) and folded[i].startswith(qf) and len(hits) < 3000:
        if not cc_filter or rows[i][2] == cc_filter:
            hits.append((folded[i] != qf, -rows[i][4], len(rows[i][0]), rows[i]))
        i += 1
    hits.sort(key=lambda h: h[:3])
    out, seen = [], set()
    if len(qf) >= 3 and not cc_filter:                        # countries first: "aus" -> Australia, Austria
        for c in countries():
            if _fold(c["n"]).startswith(qf) and len(out) < 3:
                out.append({"city": "", "state": "", "district": "", "country": c["n"], "code": c["c"], "label": c["n"]})
                seen.add(c["n"])
    for _, _, _, (name, state, cc, dist, _pop) in hits:
        label = format_location(name, "", state, cc)
        if label in seen:
            continue
        seen.add(label)
        out.append({"city": name, "state": state, "district": dist, "country": cmap.get(cc, {}).get("n", cc), "code": cc, "label": label})
        if len(out) >= LIMIT:
            break
    return _json(out)
