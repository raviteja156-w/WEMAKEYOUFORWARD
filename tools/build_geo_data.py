#!/usr/bin/env python3
"""
Build the worldwide location dataset used by the JOBFLEX location pickers.

Sources (open data, downloaded from GitHub):
  * dr5hn/countries-states-cities-database  -> countries, states/provinces, cities (+ US-style counties)
  * zauberware/postal-codes-json-xml-csv    -> GeoNames postal data: district (admin2) + localities/areas

Output (written to ./data/geo):
  countries.json        [{c, n, d(dial), i3, r(region), p(population)}]
  <ISO2>.json.gz        {labels:[state,district,city], states:[{n, d:[{n, c:[...]}], c:[...]}]}
  places_index.json.gz  global city index for "type HYD -> Hyderabad" search

Usage:  python tools/build_geo_data.py  [--cache /tmp/geo]
The generated files are committed with the app, so this only needs re-running to refresh the data.
"""
import argparse, collections, difflib, gzip, io, json, os, re, sys, urllib.request, zipfile
import numpy as np
from scipy.spatial import cKDTree

RAW = "https://raw.githubusercontent.com"
CSC = RAW + "/dr5hn/countries-states-cities-database/master/json/countries%2Bstates%2Bcities.json"
STATES = RAW + "/dr5hn/countries-states-cities-database/master/json/states.json"
POSTAL = RAW + "/zauberware/postal-codes-json-xml-csv/master/data/{cc}.zip"

# Level names per country: [state-level, district-level, city-level]. Anything not listed is derived.
LABELS = {
    "IN": ["State / UT", "District", "City / Area"], "US": ["State", "County", "City"],
    "AU": ["State / Territory", "Region / Council", "City / Suburb"], "GB": ["Nation / Region", "County / Area", "City / Town"],
    "CA": ["Province / Territory", "Region / County", "City"], "DE": ["State", "District (Kreis)", "City"],
    "FR": ["Region", "Department", "City / Commune"], "ES": ["Community", "Province", "City"],
    "IT": ["Region", "Province", "City / Comune"], "NL": ["Province", "Municipality", "City"],
    "BR": ["State", "Region", "City"], "MX": ["State", "Municipality", "City"], "PK": ["Province", "District", "City / Area"],
    "BD": ["Division", "District", "City / Area"], "LK": ["Province", "District", "City / Area"], "NP": ["Province", "District", "City / Area"],
    "ZA": ["Province", "District", "City / Town"], "NG": ["State", "LGA", "City / Town"], "AE": ["Emirate", "Area", "City / Area"],
    "NZ": ["Region", "District", "City / Suburb"], "IE": ["Province", "County", "City / Town"], "JP": ["Prefecture", "District", "City"],
    "CN": ["Province", "Prefecture", "City"], "ID": ["Province", "Regency", "City"], "PH": ["Province", "Municipality", "City"],
    "MY": ["State", "District", "City"], "SG": ["Region", "District", "Area"], "RU": ["Region", "District", "City"],
}
TYPE_LABEL = {"state": "State", "province": "Province", "region": "Region", "territory": "Territory", "county": "County",
              "prefecture": "Prefecture", "emirate": "Emirate", "department": "Department", "district": "District",
              "governorate": "Governorate", "canton": "Canton", "division": "Division", "parish": "Parish"}


def fetch(url, cache, name):
    path = os.path.join(cache, name)
    if not os.path.exists(path) or os.path.getsize(path) < 300:
        print("  downloading", url)
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "jobflex-geo-build"})
            with urllib.request.urlopen(req, timeout=300) as r, open(path, "wb") as f:
                f.write(r.read())
        except Exception as exc:
            print("   (not available:", exc, ")"); return None
    return path


def norm(s):
    s = (s or "").lower().replace("&", " and ")
    s = re.sub(r"\b(state|province|region|territory|union territory|prefecture|department|county|district|of|the)\b", " ", s)
    return re.sub(r"[^a-z0-9]+", "", s)


def tidy(s):
    s = re.sub(r"\s+", " ", (s or "").replace("\u00a0", " ")).strip()
    return s.title() if s.isupper() and len(s) > 3 else s


def main():
    ap = argparse.ArgumentParser(); ap.add_argument("--cache", default="/tmp/geo"); ap.add_argument("--out", default=os.path.join(os.path.dirname(__file__), "..", "data", "geo"))
    a = ap.parse_args(); os.makedirs(a.cache, exist_ok=True); os.makedirs(a.out, exist_ok=True); os.makedirs(os.path.join(a.cache, "postal"), exist_ok=True)

    print("Loading base dataset ..."); world = json.load(open(fetch(CSC, a.cache, "csc.json"), encoding="utf-8"))
    st_flat = json.load(open(fetch(STATES, a.cache, "states.json"), encoding="utf-8"))
    counties = collections.defaultdict(dict)                         # state_id -> {county_id: name}
    county_name = {}
    for s in st_flat:
        if str(s.get("level")) == "2" and s.get("parent_id"):
            counties[s["parent_id"]][s["id"]] = s["name"]; county_name[s["id"]] = s["name"]

    import geonamescache, unicodedata
    def fold(t): return unicodedata.normalize("NFKD", t or "").encode("ascii", "ignore").decode("ascii").lower().strip()
    gc_cities = geonamescache.GeonamesCache().get_cities()
    by_cc = collections.defaultdict(list)
    for g in gc_cities.values(): by_cc[g["countrycode"]].append(g)
    countries_out, index = [], []
    for c in sorted(world, key=lambda x: x["name"]):
        cc = c["iso2"]; states = c.get("states") or []
        st = []
        for s in states:
            st.append({"id": s["id"], "name": tidy(s["name"]), "type": (s.get("type") or "").lower(), "lat": float(s["latitude"] or 0), "lng": float(s["longitude"] or 0),
                       "districts": collections.defaultdict(set), "cities": set(), "raw_cities": s.get("cities") or []})
        # ---------- postal data (district + areas) ----------
        postal_path = fetch(POSTAL.format(cc=cc), os.path.join(a.cache, "postal"), cc + ".zip")
        rows = []
        if postal_path:
            try:
                with zipfile.ZipFile(postal_path) as z:
                    jn = next(n for n in z.namelist() if n.endswith(".json")); rows = json.loads(z.read(jn).decode("utf-8"))
            except Exception as exc:
                print("   postal read failed", cc, exc)
        use_col = None
        if rows:
            n = len(rows); prov = sum(1 for r in rows if (r.get("province") or "").strip()); comm = sum(1 for r in rows if (r.get("community") or "").strip())
            use_col = "province" if prov >= 0.6 * n else ("community" if comm >= 0.6 * n else None)
        tree = None; row_state = []; row_dist = []
        if rows and st:
            names = {norm(s["name"]): i for i, s in enumerate(st)}
            cent = np.array([[s["lat"], s["lng"]] for s in st]); ctree = cKDTree(cent) if len(st) > 1 else None
            for r in rows:
                key = norm(r.get("state")); i = names.get(key)
                if i is None and key:
                    m = difflib.get_close_matches(key, list(names), n=1, cutoff=0.82); i = names[m[0]] if m else None
                if i is None:
                    try: lat, lng = float(r["latitude"]), float(r["longitude"]); i = int(ctree.query([lat, lng])[1]) if ctree is not None else 0
                    except Exception: i = 0
                row_state.append(i); d = tidy(r.get(use_col) or "") if use_col else ""
                row_dist.append(d); place = tidy(r.get("place"))
                if place:
                    if d: st[i]["districts"][d].add(place)
                    else: st[i]["cities"].add(place)
            pts = collections.defaultdict(list)
            for k, r in enumerate(rows):
                try: pts[row_state[k]].append((float(r["latitude"]), float(r["longitude"]), k))
                except Exception: pass
            if use_col:                                          # one KD-tree per state so cities never borrow a neighbouring state's district
                tree = {i: (cKDTree(np.array([[q[0], q[1]] for q in v])), [q[2] for q in v]) for i, v in pts.items() if v}
        elif rows and not st:                                    # country without states: group by postal state names
            st = [{"id": -1, "name": "", "type": "", "lat": 0, "lng": 0, "districts": collections.defaultdict(set), "cities": set(), "raw_cities": c.get("cities") or []}]
            for r in rows:
                d = tidy(r.get(use_col) or "") if use_col else ""; place = tidy(r.get("place"))
                if place: (st[0]["districts"][d] if d else st[0]["cities"]).add(place)
        if not st and (c.get("cities")):
            st = [{"id": -1, "name": "", "type": "", "lat": 0, "lng": 0, "districts": collections.defaultdict(set), "cities": set(), "raw_cities": c["cities"]}]
        # ---------- dr5hn cities -> district ----------
        for si, s in enumerate(st):
            for city in s["raw_cities"]:
                nm = tidy(city["name"])
                if not nm: continue
                dist = county_name.get(city.get("county_id")) if city.get("county_id") else None
                if not dist and tree and si in tree:
                    try:
                        dd, ix = tree[si][0].query([float(city["latitude"]), float(city["longitude"])])
                        if dd < 0.6: dist = row_dist[tree[si][1][ix]] or None
                    except Exception: pass
                (s["districts"][dist] if dist else s["cities"]).add(nm)
                index.append((nm, s["name"], cc, dist or ""))
        # ---------- labels ----------
        has_dist = any(s["districts"] for s in st)
        tcount = collections.Counter(s["type"] for s in st if s["type"])
        base = TYPE_LABEL.get(tcount.most_common(1)[0][0], "State / Region") if tcount else "Region"
        lab = LABELS.get(cc) or [base, "District / County", "City / Area"]
        if not has_dist: lab = [lab[0], "", lab[2] if cc in LABELS else "City / Town"]
        out_states = []
        for s in sorted(st, key=lambda x: x["name"]):
            ds = [{"n": d, "c": sorted(v)} for d, v in sorted(s["districts"].items()) if d]
            out_states.append({"n": s["name"], "d": ds, "c": sorted(s["cities"])})
        if not any(s["n"] or s["d"] or s["c"] for s in out_states): out_states = []
        countries_out.append({"c": cc, "n": c["name"], "d": (c.get("phonecode") or "").replace("+", "").split("-")[0].split(" ")[0], "i3": c["iso3"], "r": c.get("region") or "", "p": c.get("population") or 0, "e": c.get("emoji") or "", "has": bool(out_states)})
        # major cities of this country ordered by population -> used to rank typeahead results ("mel" -> Melbourne first)
        known = {}
        for s_ in out_states:
            for nm in s_["c"]: known.setdefault(fold(nm), nm)
            for d_ in s_["d"]:
                for nm in d_["c"]: known.setdefault(fold(nm), nm)
        top, seen_top = [], set()
        for g in sorted(by_cc.get(cc, []), key=lambda g: -g["population"]):
            k = fold(g["name"])
            if k in known and k not in seen_top:
                top.append(known[k]); seen_top.add(k)
            if len(top) >= 400: break
        with gzip.open(os.path.join(a.out, cc + ".json.gz"), "wt", encoding="utf-8", compresslevel=9) as f:
            json.dump({"code": cc, "name": c["name"], "labels": lab, "top": top, "states": out_states}, f, ensure_ascii=False, separators=(",", ":"))
        print(f"{cc} {c['name'][:28]:<28} states={len(out_states):>4} districts={sum(len(s['d']) for s in out_states):>5} names={sum(len(d['c']) for s in out_states for d in s['d']) + sum(len(s['c']) for s in out_states):>7}")

    json.dump(countries_out, open(os.path.join(a.out, "countries.json"), "w", encoding="utf-8"), ensure_ascii=False, separators=(",", ":"))
    # ---- popularity (GeoNames cities >15k) + common aliases (Bangalore, Bombay, Calcutta ...) ----
    gc = gc_cities
    popmap = collections.defaultdict(int)
    for g in gc.values():
        key = (fold(g["name"]), g["countrycode"]); popmap[key] = max(popmap[key], g["population"])
    # curated well-known alternative / former names -> (official dataset name, country)
    ALIASES = {"Bangalore": ("Bengaluru", "IN"), "Bombay": ("Mumbai", "IN"), "Calcutta": ("Kolkata", "IN"), "Madras": ("Chennai", "IN"),
               "Poona": ("Pune", "IN"), "Trivandrum": ("Thiruvananthapuram", "IN"), "Cochin": ("Kochi", "IN"), "Mysore": ("Mysuru", "IN"),
               "Baroda": ("Vadodara", "IN"), "Benares": ("Varanasi", "IN"), "Banaras": ("Varanasi", "IN"), "Gurgaon": ("Gurugram", "IN"),
               "Allahabad": ("Prayagraj", "IN"), "Vizag": ("Visakhapatnam", "IN"), "Pondicherry": ("Puducherry", "IN"),
               "Peking": ("Beijing", "CN"), "Saigon": ("Ho Chi Minh City", "VN"), "Rangoon": ("Yangon", "MM"), "NYC": ("New York City", "US"),
               "Tokio": ("Tokyo", "JP"), "Kiev": ("Kyiv", "UA"), "Cologne": ("Köln", "DE"), "Munich": ("München", "DE")}
    alias_by_target = collections.defaultdict(list)
    for alias, (official, acc) in ALIASES.items(): alias_by_target[(fold(official), acc)].append(alias)
    full = []
    for name, state, cc, dist in index:
        p = popmap.get((fold(name), cc), 0)
        full.append((name, state, cc, dist, p // 1000))
        for alt in alias_by_target.get((fold(name), cc), ()):
            full.append((alt, state, cc, dist, p // 1000))
    index = full
    index.sort(key=lambda t: (fold(t[0]), -t[4]))                    # sorted by accent-folded name -> bisect prefix search
    with gzip.open(os.path.join(a.out, "places_index.json.gz"), "wt", encoding="utf-8", compresslevel=9) as f:
        json.dump(index, f, ensure_ascii=False, separators=(",", ":"))
    print("done:", len(countries_out), "countries,", len(index), "indexed cities")


if __name__ == "__main__":
    main()
