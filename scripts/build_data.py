"""Validate, merge and summarise researched incidents (Python stdlib only).

Reads  data/raw/*.json (raw incidents), data/raw/enrich_*.json (enrichments of existing incidents),
       data/districts.json, data/geo/kyiv_districts.geojson
Writes data/incidents.json, data/kyiv_strikes.kml (+ data/kml/kyiv_strikes_<year>.kml if a year > 2000 points)

Usage: python scripts/build_data.py [--lenient]
  --lenient  skip invalid records with a warning instead of failing
See docs/SPEC.md ("Модель даних", "Методика", "Telegram-джерела (етап 2)").

Enrichment files data/raw/enrich_*.json are arrays of
  {"match_id", "sources", optional "lat", "lon", "geo_precision", "place", "killed", "injured", "notes"}
applied after ids are assigned (ids never depend on enrichments): sources are unioned; location
(lat/lon/geo_precision/place) is replaced only if geo_precision is strictly more precise, then the
district is re-derived from the polygons; casualties take the max; notes are appended.
"""
import argparse
import datetime as dt
import difflib
import hashlib
import json
import math
import re
import sys
from html import escape
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"
RAW_DIR = DATA / "raw"
DISTRICTS_FILE = DATA / "districts.json"
GEO_FILE = DATA / "geo" / "kyiv_districts.geojson"
OUT_JSON = DATA / "incidents.json"
OUT_KML = DATA / "kyiv_strikes.kml"
KML_DIR = DATA / "kml"

START_DATE = dt.date(2022, 2, 24)
BBOX = {"lat": (50.2, 50.65), "lon": (30.2, 30.85)}
WEAPONS = {"missile", "drone", "mixed", "unknown"}
OUTCOMES = {"hit", "debris", "unknown"}
PRECISIONS = {"address", "neighborhood", "district"}
PRECISION_RANK = {"address": 0, "neighborhood": 1, "district": 2}
REQUIRED = ["date", "weapon", "outcome", "district", "place", "geo_precision", "sources"]
OPTIONAL = ["lat", "lon", "killed", "injured", "notes"]
DEDUPE_SIMILARITY = 0.8
DEDUPE_DISTANCE_M = 60.0
KML_LAYER_LIMIT = 2000
ENRICH_PREFIX = "enrich_"
ENRICH_REQUIRED = ["match_id", "sources"]
ENRICH_OPTIONAL = ["lat", "lon", "geo_precision", "place", "killed", "injured", "notes"]

# Source classification (SPEC "Telegram-джерела"): official / aggregator / media.
OFFICIAL_TG = {"vitaliy_klitschko", "va_kyiv"}
OFFICIAL_DOMAINS = ("kyivcity.gov.ua", "kmda.gov.ua", "kmva.gov.ua", "gp.gov.ua", "dsns.gov.ua", "mvs.gov.ua",
                    "npu.gov.ua", "police.gov.ua")
TG_HOSTS = {"t.me", "telegram.me", "telegram.dog"}
SOURCE_KINDS = ("official", "media", "aggregator")

WEAPON_UK = {"missile": "ракета", "drone": "дрон", "mixed": "ракети й дрони", "unknown": "невідомо"}
OUTCOME_UK = {"hit": "влучання", "debris": "уламки", "unknown": "невідомо"}
PRECISION_UK = {"address": "адреса/об'єкт", "neighborhood": "вулиця/мікрорайон", "district": "лише район"}


def warn(msg):
    print("WARNING: " + msg)


# ---------------------------------------------------------------- geometry

def ring_area_m2(ring):
    """Signed spherical area of a [lon, lat] ring (Chamberlain & Duquette 2007)."""
    r = 6371008.8
    s = 0.0
    for (x1, y1), (x2, y2) in zip(ring, ring[1:]):
        s += math.radians(x2 - x1) * (2 + math.sin(math.radians(y1)) + math.sin(math.radians(y2)))
    return s * r * r / 2.0


def point_in_ring(x, y, ring):
    inside = False
    for (x1, y1), (x2, y2) in zip(ring, ring[1:]):
        if (y1 > y) != (y2 > y) and x < x1 + (y - y1) * (x2 - x1) / (y2 - y1):
            inside = not inside
    return inside


def polygons_of(geom):
    if geom["type"] == "Polygon":
        return [geom["coordinates"]]
    if geom["type"] == "MultiPolygon":
        return geom["coordinates"]
    raise ValueError("unsupported geometry type %s" % geom["type"])


def point_in_geom(lon, lat, geom):
    for poly in polygons_of(geom):
        if point_in_ring(lon, lat, poly[0]) and not any(point_in_ring(lon, lat, h) for h in poly[1:]):
            return True
    return False


def haversine_m(lat1, lon1, lat2, lon2):
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * 6371008.8 * math.asin(math.sqrt(a))


def district_of(lat, lon, geo):
    for name, geom in geo.items():
        if point_in_geom(lon, lat, geom):
            return name
    return None


# ---------------------------------------------------------------- loading

def load_reference():
    districts = json.loads(DISTRICTS_FILE.read_text(encoding="utf-8"))
    fc = json.loads(GEO_FILE.read_text(encoding="utf-8"))
    geo = {f["properties"]["name"]: f["geometry"] for f in fc["features"]}
    names = [d["name"] for d in districts]
    if set(names) != set(geo) or len(names) != 10:
        raise SystemExit("ERROR: district names in %s and %s do not match" % (DISTRICTS_FILE, GEO_FILE))
    return districts, geo


def is_num(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def validate(rec, names, today):
    """Return a list of error strings for one raw record (empty if valid)."""
    if not isinstance(rec, dict):
        return ["record is not an object"]
    errs = []
    for k in REQUIRED:
        if k not in rec:
            errs.append("missing field '%s'" % k)
    unknown = set(rec) - set(REQUIRED) - set(OPTIONAL)
    if unknown:
        errs.append("unknown field(s): %s" % ", ".join(sorted(unknown)))
    d = rec.get("date")
    try:
        day = dt.date.fromisoformat(d) if isinstance(d, str) and len(d) == 10 else None
    except ValueError:
        day = None
    if "date" in rec:
        if day is None:
            errs.append("date %r is not ISO YYYY-MM-DD" % (d,))
        elif not START_DATE <= day <= today:
            errs.append("date %s outside %s..%s" % (d, START_DATE, today))
    if "weapon" in rec and rec["weapon"] not in WEAPONS:
        errs.append("weapon %r not in %s" % (rec["weapon"], sorted(WEAPONS)))
    if "outcome" in rec and rec["outcome"] not in OUTCOMES:
        errs.append("outcome %r not in %s" % (rec["outcome"], sorted(OUTCOMES)))
    if "geo_precision" in rec and rec["geo_precision"] not in PRECISIONS:
        errs.append("geo_precision %r not in %s" % (rec["geo_precision"], sorted(PRECISIONS)))
    if "district" in rec and rec["district"] is not None and rec["district"] not in names:
        errs.append("district %r is not one of the 10 district names (or null)" % (rec["district"],))
    if "place" in rec and (not isinstance(rec["place"], str) or not rec["place"].strip()):
        errs.append("place must be a non-empty string")
    lat, lon = rec.get("lat"), rec.get("lon")
    if (lat is None) != (lon is None):
        errs.append("lat and lon must both be set or both null")
    elif lat is not None:
        if not (is_num(lat) and is_num(lon)):
            errs.append("lat/lon must be numbers")
        elif not (BBOX["lat"][0] <= lat <= BBOX["lat"][1] and BBOX["lon"][0] <= lon <= BBOX["lon"][1]):
            errs.append("lat/lon %s,%s outside Kyiv bbox" % (lat, lon))
    for k in ("killed", "injured"):
        v = rec.get(k)
        if v is not None and not (isinstance(v, int) and not isinstance(v, bool) and v >= 0):
            errs.append("%s must be a non-negative integer or null" % k)
    if "notes" in rec and rec["notes"] is not None and not isinstance(rec["notes"], str):
        errs.append("notes must be a string")
    src = rec.get("sources")
    if "sources" in rec:
        if not isinstance(src, list) or not src:
            errs.append("sources must be a non-empty list")
        else:
            bad = [s for s in src if not (isinstance(s, str) and re.match(r"^https?://\S+$", s))]
            if bad:
                errs.append("invalid source URL(s): %s" % bad)
    return errs


def load_raw(names, today, lenient):
    files = sorted(f for f in RAW_DIR.glob("*.json") if not f.name.startswith(ENRICH_PREFIX))
    if not files:
        raise SystemExit("ERROR: no files in %s" % RAW_DIR)
    records, n_errors = [], 0
    for f in files:
        rel = f.relative_to(ROOT).as_posix()
        try:
            arr = json.loads(f.read_text(encoding="utf-8"))
        except json.JSONDecodeError as e:
            print("ERROR: %s: invalid JSON: %s" % (rel, e))
            n_errors += 1
            continue
        if not isinstance(arr, list):
            print("ERROR: %s: top level must be an array" % rel)
            n_errors += 1
            continue
        for i, rec in enumerate(arr):
            errs = validate(rec, names, today)
            if errs:
                n_errors += 1
                for e in errs:
                    print("%s: %s[%d]: %s" % ("WARNING (skipped)" if lenient else "ERROR", rel, i, e))
                continue
            r = {k: rec.get(k) for k in REQUIRED + OPTIONAL}
            if r["lat"] is not None:
                r["lat"], r["lon"] = round(r["lat"], 5), round(r["lon"], 5)
            r["notes"] = r["notes"] or ""
            r["_src"] = "%s[%d]" % (rel, i)
            records.append(r)
        print("read %s: %d records" % (rel, len(arr)))
    if n_errors and not lenient:
        raise SystemExit("ERROR: %d invalid record(s); fix them or run with --lenient" % n_errors)
    if n_errors:
        warn("%d invalid record(s) skipped" % n_errors)
    return records


def valid_sources(src):
    if not isinstance(src, list) or not src:
        return "sources must be a non-empty list"
    bad = [s for s in src if not (isinstance(s, str) and re.match(r"^https?://\S+$", s))]
    if bad:
        return "invalid source URL(s): %s" % bad
    return None


def validate_enrichment(rec):
    """Return a list of error strings for one enrichment record (match_id existence checked later)."""
    if not isinstance(rec, dict):
        return ["record is not an object"]
    errs = []
    for k in ENRICH_REQUIRED:
        if k not in rec:
            errs.append("missing field '%s'" % k)
    unknown = set(rec) - set(ENRICH_REQUIRED) - set(ENRICH_OPTIONAL)
    if unknown:
        errs.append("unknown field(s): %s" % ", ".join(sorted(unknown)))
    if "match_id" in rec and not (isinstance(rec["match_id"], str) and rec["match_id"].strip()):
        errs.append("match_id must be a non-empty string")
    if "sources" in rec:
        e = valid_sources(rec["sources"])
        if e:
            errs.append(e)
    lat, lon, gp = rec.get("lat"), rec.get("lon"), rec.get("geo_precision")
    if (lat is None) != (lon is None):
        errs.append("lat and lon must both be set or both absent/null")
    elif lat is not None:
        if not (is_num(lat) and is_num(lon)):
            errs.append("lat/lon must be numbers")
        elif not (BBOX["lat"][0] <= lat <= BBOX["lat"][1] and BBOX["lon"][0] <= lon <= BBOX["lon"][1]):
            errs.append("lat/lon %s,%s outside Kyiv bbox" % (lat, lon))
        if gp is None:
            errs.append("lat/lon given without geo_precision")
    if gp is not None:
        if gp not in PRECISIONS:
            errs.append("geo_precision %r not in %s" % (gp, sorted(PRECISIONS)))
        if lat is None:
            errs.append("geo_precision given without lat/lon")
    if rec.get("place") is not None and (not isinstance(rec["place"], str) or not rec["place"].strip()):
        errs.append("place must be a non-empty string")
    for k in ("killed", "injured"):
        v = rec.get(k)
        if v is not None and not (isinstance(v, int) and not isinstance(v, bool) and v >= 0):
            errs.append("%s must be a non-negative integer or null" % k)
    if rec.get("notes") is not None and not isinstance(rec["notes"], str):
        errs.append("notes must be a string")
    return errs


def load_enrichments(lenient):
    """Read and validate data/raw/enrich_*.json; return a list of valid enrichment dicts."""
    out, n_errors = [], 0
    for f in sorted(RAW_DIR.glob(ENRICH_PREFIX + "*.json")):
        rel = f.relative_to(ROOT).as_posix()
        try:
            arr = json.loads(f.read_text(encoding="utf-8"))
        except json.JSONDecodeError as e:
            print("ERROR: %s: invalid JSON: %s" % (rel, e))
            n_errors += 1
            continue
        if not isinstance(arr, list):
            print("ERROR: %s: top level must be an array" % rel)
            n_errors += 1
            continue
        for i, rec in enumerate(arr):
            errs = validate_enrichment(rec)
            if errs:
                n_errors += 1
                for e in errs:
                    print("%s: %s[%d]: %s" % ("WARNING (skipped)" if lenient else "ERROR", rel, i, e))
                continue
            e = {k: rec.get(k) for k in ENRICH_REQUIRED + ENRICH_OPTIONAL}
            if e["lat"] is not None:
                e["lat"], e["lon"] = round(e["lat"], 5), round(e["lon"], 5)
            e["_src"] = "%s[%d]" % (rel, i)
            out.append(e)
        print("read %s: %d enrichment(s)" % (rel, len(arr)))
    if n_errors and not lenient:
        raise SystemExit("ERROR: %d invalid enrichment record(s); fix them or run with --lenient" % n_errors)
    if n_errors:
        warn("%d invalid enrichment record(s) skipped" % n_errors)
    return out


def apply_enrichments(incidents, enrichments, geo, lenient):
    """Apply enrichments in place to incidents (after assign_ids; ids are not recomputed)."""
    by_id = {r["id"]: r for r in incidents}
    unknown = [e for e in enrichments if e["match_id"] not in by_id]
    for e in unknown:
        print("%s: %s: match_id %r not found in incidents" % (
            "WARNING (skipped)" if lenient else "ERROR", e["_src"], e["match_id"]))
    if unknown and not lenient:
        raise SystemExit("ERROR: %d enrichment(s) with unknown match_id; fix them or run with --lenient"
                         % len(unknown))
    n_src = n_loc = 0
    for e in enrichments:
        r = by_id.get(e["match_id"])
        if r is None:
            continue
        added = [s for s in e["sources"] if s not in r["sources"]]
        if added:
            r["sources"] = r["sources"] + added
            n_src += len(added)
        if e["geo_precision"] is not None:
            if PRECISION_RANK[e["geo_precision"]] < PRECISION_RANK[r["geo_precision"]]:
                r["lat"], r["lon"], r["geo_precision"] = e["lat"], e["lon"], e["geo_precision"]
                if e["place"]:
                    r["place"] = e["place"]
                n_loc += 1
                found = district_of(r["lat"], r["lon"], geo)
                if found and found != r["district"]:
                    print("info: %s: enrichment %s moved district '%s' -> '%s' (point %s,%s)" % (
                        r["id"], e["_src"], r["district"], found, r["lat"], r["lon"]))
                    r["district"] = found
                elif not found:
                    warn("%s: enrichment %s point %s,%s is not inside any Kyiv district; district '%s' kept"
                         % (r["id"], e["_src"], r["lat"], r["lon"], r["district"]))
            elif e["place"]:
                print("info: %s: enrichment %s location not more precise (%s vs %s); place/coords ignored" % (
                    r["id"], e["_src"], e["geo_precision"], r["geo_precision"]))
        elif e["place"]:
            warn("%s: enrichment %s has place but no geo_precision/lat/lon; place ignored" % (r["id"], e["_src"]))
        for k in ("killed", "injured"):
            vals = [v for v in (r[k], e[k]) if v is not None]
            r[k] = max(vals) if vals else None
        if e["notes"] and e["notes"] not in r["notes"]:
            r["notes"] = (r["notes"] + "; " + e["notes"]).strip("; ")
        r.setdefault("_enriched", []).append(e["_src"])
    if enrichments:
        print("applied %d enrichment(s): %d source(s) added, %d location upgrade(s), %d skipped" % (
            len(enrichments) - len(unknown), n_src, n_loc, len(unknown)))


def source_kind(url):
    """Classify a source URL as official / aggregator / media (SPEC "Telegram-джерела")."""
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    if host.startswith("www."):
        host = host[4:]
    if host in TG_HOSTS:
        segs = [p for p in parts.path.split("/") if p]
        if segs and segs[0] == "s":  # t.me/s/<channel>/<id> web preview
            segs = segs[1:]
        channel = segs[0].lower() if segs else ""
        return "official" if channel in OFFICIAL_TG else "aggregator"
    if any(host == d or host.endswith("." + d) for d in OFFICIAL_DOMAINS):
        return "official"
    return "media"


def classify_sources(incidents):
    for r in incidents:
        kinds = {source_kind(s) for s in r["sources"]}
        r["source_kinds"] = sorted(kinds)
        r["confirmed"] = bool(kinds & {"official", "media"})


# ---------------------------------------------------------------- processing

def assign_districts(records, geo):
    """Fill/check districts from coordinates; return records that can be placed in a district.

    - district null + point inside a polygon -> polygon district.
    - geo_precision "address" + point in a different polygon -> polygon district wins (map must agree
      with the stats), logged as info.
    - other precisions + mismatch -> warning only, given district kept.
    - district null and no coordinates -> reported and dropped.
    """
    kept = []
    for r in records:
        if r["lat"] is None:
            if r["district"] is None:
                warn("%s: no district and no coordinates; dropped (%s)" % (r["_src"], r["place"]))
                continue
            kept.append(r)
            continue
        kept.append(r)
        found = district_of(r["lat"], r["lon"], geo)
        if r["district"] is None:
            if found:
                r["district"] = found
                print("assigned district %s to %s (%s)" % (found, r["_src"], r["place"]))
            else:
                warn("%s: point %s,%s is not inside any Kyiv district; district stays null"
                     % (r["_src"], r["lat"], r["lon"]))
        elif found != r["district"]:
            if found and r["geo_precision"] == "address":
                print("info: %s: district '%s' replaced by polygon district '%s' (address point %s,%s)" % (
                    r["_src"], r["district"], found, r["lat"], r["lon"]))
                r["district"] = found
            else:
                warn("%s: district '%s' but point %s,%s falls in %s" % (
                    r["_src"], r["district"], r["lat"], r["lon"], found or "no district (outside city)"))
    return kept


_ABBR = re.compile(r"\b(вул|вулиця|просп|проспект|пр-т|пров|провулок|бульв|бульвар|б-р|пл|площа|наб|"
                   r"набережна|шосе|ш|буд|будинок|м|р-н|район|мкр|житловий|масив|ж\/м)\b\.?")


def norm_place(s):
    s = s.lower().replace("’", "'").replace("ʼ", "'").replace("`", "'")
    s = _ABBR.sub(" ", s)
    s = re.sub(r"[^\w']+", " ", s)
    return " ".join(s.split())


def is_duplicate(a, b):
    if a["date"] != b["date"] or a["district"] != b["district"]:
        return False
    if difflib.SequenceMatcher(None, norm_place(a["place"]), norm_place(b["place"])).ratio() >= DEDUPE_SIMILARITY:
        return True
    if a["lat"] is not None and b["lat"] is not None:
        return haversine_m(a["lat"], a["lon"], b["lat"], b["lon"]) < DEDUPE_DISTANCE_M
    return False


def merge_group(group):
    # primary = most precise location, then the one with coordinates, then first seen
    group = sorted(group, key=lambda r: (PRECISION_RANK[r["geo_precision"]], r["lat"] is None))
    m = dict(group[0])
    for r in group[1:]:
        for s in r["sources"]:
            if s not in m["sources"]:
                m["sources"] = m["sources"] + [s]
        for k in ("killed", "injured"):
            vals = [v for v in (m[k], r[k]) if v is not None]
            m[k] = max(vals) if vals else None
        if m["weapon"] != r["weapon"]:
            if m["weapon"] == "unknown":
                m["weapon"] = r["weapon"]
            elif r["weapon"] != "unknown":
                m["weapon"] = "mixed"
        if m["outcome"] == "unknown" and r["outcome"] != "unknown":
            m["outcome"] = r["outcome"]
        elif r["outcome"] not in ("unknown", m["outcome"]):
            warn("dedupe %s + %s: outcome conflict (%s vs %s), keeping %s" % (
                m["_src"], r["_src"], m["outcome"], r["outcome"], m["outcome"]))
        if r["notes"] and r["notes"] not in m["notes"]:
            m["notes"] = (m["notes"] + "; " + r["notes"]).strip("; ")
    m["_merged"] = [r["_src"] for r in group]
    return m


def dedupe(records):
    parent = list(range(len(records)))

    def find(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    buckets = {}
    for i, r in enumerate(records):
        buckets.setdefault((r["date"], r["district"]), []).append(i)
    for idx in buckets.values():
        for a in range(len(idx)):
            for b in range(a + 1, len(idx)):
                if is_duplicate(records[idx[a]], records[idx[b]]):
                    parent[find(idx[a])] = find(idx[b])
    groups = {}
    for i in range(len(records)):
        groups.setdefault(find(i), []).append(records[i])
    out = []
    for g in groups.values():
        if len(g) > 1:
            print("merged duplicates: %s" % ", ".join(r["_src"] for r in g))
        out.append(merge_group(g) if len(g) > 1 else g[0])
    return out


def assign_ids(incidents):
    incidents.sort(key=lambda r: (r["date"], r["district"] or "", norm_place(r["place"])))
    seen = set()
    for r in incidents:
        key = "|".join([r["date"], r["district"] or "", norm_place(r["place"])])
        base = "%s-%s" % (r["date"], hashlib.sha1(key.encode("utf-8")).hexdigest()[:6])
        rid, n = base, 2
        while rid in seen:
            rid, n = "%s-%d" % (base, n), n + 1
        seen.add(rid)
        r["id"] = rid


def average_ranks(values):
    """1-based ranks, lowest value = 1, ties share the average rank."""
    order = sorted(range(len(values)), key=lambda i: values[i])
    ranks = [0.0] * len(values)
    i = 0
    while i < len(order):
        j = i
        while j + 1 < len(order) and values[order[j + 1]] == values[order[i]]:
            j += 1
        for k in range(i, j + 1):
            ranks[order[k]] = (i + j) / 2.0 + 1
        i = j + 1
    return ranks


def district_stats(incidents, districts, today):
    years = list(range(START_DATE.year, today.year + 1))
    stats = []
    for d in districts:
        own = [r for r in incidents if r["district"] == d["name"]]
        by_year = {str(y): 0 for y in years}
        for r in own:
            by_year[r["date"][:4]] += 1
        stats.append({
            "name": d["name"],
            "count": len(own),
            "confirmed": sum(bool(r["confirmed"]) for r in own),
            "hits": sum(r["outcome"] == "hit" for r in own),
            "debris": sum(r["outcome"] == "debris" for r in own),
            "killed": sum(r["killed"] or 0 for r in own),
            "injured": sum(r["injured"] or 0 for r in own),
            "area_km2": d["area_km2"],
            "population": d["population"],
            "per_km2": round(len(own) / d["area_km2"], 4),
            "per_100k": round(len(own) / d["population"] * 1e5, 3),
            "by_year": by_year,
        })
    r_km2 = average_ranks([s["per_km2"] for s in stats])
    r_100k = average_ranks([s["per_100k"] for s in stats])
    for s, a, b in zip(stats, r_km2, r_100k):
        s["safety_score"] = 0.5 * a + 0.5 * b
    for rank, s in enumerate(sorted(stats, key=lambda s: (s["safety_score"], s["per_km2"], s["name"])), 1):
        s["safety_rank"] = rank  # 1 = lowest combined density
    return stats


# ---------------------------------------------------------------- KML

def kml_color(t, alpha=0x99):
    """Yellow (t=0) -> red (t=1) as KML aabbggrr."""
    g = int(round(255 * (1 - max(0.0, min(1.0, t)))))
    return "%02x%02x%02x%02x" % (alpha, 0, g, 255)


def cdata(s):
    return "<![CDATA[" + s.replace("]]>", "]]]]><![CDATA[>") + "]]>"


def placemark(r):
    cas = []
    if r["killed"] is not None:
        cas.append("загиблі: %d" % r["killed"])
    if r["injured"] is not None:
        cas.append("поранені: %d" % r["injured"])
    links = "<br>".join('<a href="%s">%s</a>' % (escape(s), escape(s)) for s in r["sources"])
    desc = ("<b>%s</b><br>Тип: %s<br>Наслідок: %s<br>Район: %s<br>Жертви: %s<br>Точність: %s<br>%s"
            "%sДжерела:<br>%s") % (
        escape(r["place"]), WEAPON_UK[r["weapon"]], OUTCOME_UK[r["outcome"]], escape(r["district"] or "—"),
        ", ".join(cas) or "невідомо", PRECISION_UK[r["geo_precision"]],
        ("Примітки: %s<br>" % escape(r["notes"])) if r["notes"] else "",
        "" if r["confirmed"] else "<i>Непідтверджено: лише агрегатори</i><br>", links)
    style = "#%s-%s%s" % (r["weapon"], r["outcome"], "" if r["confirmed"] else "-unconfirmed")
    name = "%s — %s" % (r["date"], r["place"])
    if not r["confirmed"]:
        name += " (непідтверджено)"
    return ("<Placemark><name>%s</name><description>%s</description><TimeStamp><when>%s</when></TimeStamp>"
            "<styleUrl>%s</styleUrl><Point><coordinates>%.5f,%.5f,0</coordinates></Point></Placemark>") % (
        escape(name), cdata(desc), r["date"], style, r["lon"], r["lat"])


def point_styles():
    colors = {"missile": "ff2020d0", "drone": "ffd07020", "mixed": "ffa020a0", "unknown": "ff808080"}
    icons = {"hit": "http://maps.google.com/mapfiles/kml/shapes/placemark_circle.png",
             "debris": "http://maps.google.com/mapfiles/kml/shapes/open-diamond.png",
             "unknown": "http://maps.google.com/mapfiles/kml/shapes/placemark_circle.png"}
    out = []
    hollow = "http://maps.google.com/mapfiles/kml/shapes/donut.png"  # unconfirmed (aggregator-only) sources
    for w, c in colors.items():
        for o, icon in icons.items():
            out.append('<Style id="%s-%s"><IconStyle><color>%s</color><scale>1.0</scale><Icon><href>%s</href>'
                       '</Icon></IconStyle></Style>' % (w, o, c, icon))
            out.append('<Style id="%s-%s-unconfirmed"><IconStyle><color>%s</color><scale>0.9</scale><Icon><href>%s'
                       '</href></Icon></IconStyle></Style>' % (w, o, c, hollow))
    return "".join(out)


def ring_kml(ring):
    return "<LinearRing><coordinates>%s</coordinates></LinearRing>" % " ".join(
        "%.5f,%.5f,0" % (x, y) for x, y in ring)


def district_folder(stats, geo):
    vals = [s["per_km2"] for s in stats]
    lo, hi = min(vals), max(vals)
    parts = ["<Folder><name>Райони</name>"]
    for s in stats:
        t = (s["per_km2"] - lo) / (hi - lo) if hi > lo else 0.0
        polys = []
        for poly in polygons_of(geo[s["name"]]):
            inner = "".join("<innerBoundaryIs>%s</innerBoundaryIs>" % ring_kml(h) for h in poly[1:])
            polys.append("<Polygon><outerBoundaryIs>%s</outerBoundaryIs>%s</Polygon>" % (ring_kml(poly[0]), inner))
        geom = polys[0] if len(polys) == 1 else "<MultiGeometry>%s</MultiGeometry>" % "".join(polys)
        desc = ("Випадків: %d (влучання %d, уламки %d)<br>На км²: %.3f<br>На 100 тис.: %.2f<br>"
                "Загиблі: %d, поранені: %d<br>Рейтинг безпечності: %d з 10 (1 = найменша щільність)") % (
            s["count"], s["hits"], s["debris"], s["per_km2"], s["per_100k"], s["killed"], s["injured"],
            s["safety_rank"])
        parts.append(
            "<Placemark><name>%s</name><description>%s</description><Style><LineStyle><color>ff3060c0</color>"
            "<width>1.5</width></LineStyle><PolyStyle><color>%s</color></PolyStyle></Style>%s</Placemark>"
            % (escape(s["name"]), cdata(desc), kml_color(t), geom))
    parts.append("</Folder>")
    return "".join(parts)


def kml_document(title, year_groups, districts_xml):
    body = []
    for year, items in year_groups:
        body.append("<Folder><name>%s (%d)</name>%s</Folder>" % (year, len(items), "".join(placemark(r) for r in items)))
    return ('<?xml version="1.0" encoding="UTF-8"?>\n<kml xmlns="http://www.opengis.net/kml/2.2"><Document>'
            "<name>%s</name><description>%s</description>%s%s%s</Document></kml>\n") % (
        escape(title),
        cdata("Влучання та падіння уламків ракет і дронів у Києві з 24.02.2022. Дані неповні: "
              "влада не завжди називає місця. Згенеровано scripts/build_data.py."),
        point_styles(), "".join(body), districts_xml)


def write_kml(incidents, stats, geo):
    located = [r for r in incidents if r["lat"] is not None]
    years = {}
    for r in located:
        years.setdefault(r["date"][:4], []).append(r)
    groups = sorted(years.items())
    dxml = district_folder(stats, geo)
    OUT_KML.write_text(kml_document("Обстріли Києва", groups, dxml), encoding="utf-8")
    print("wrote %s (%d placemarks, %d without coordinates omitted)" % (
        OUT_KML.relative_to(ROOT).as_posix(), len(located), len(incidents) - len(located)))
    if any(len(v) > KML_LAYER_LIMIT for _, v in groups):
        KML_DIR.mkdir(exist_ok=True)
        for year, items in groups:
            p = KML_DIR / ("kyiv_strikes_%s.kml" % year)
            p.write_text(kml_document("Обстріли Києва %s" % year, [(year, items)], dxml), encoding="utf-8")
            print("wrote %s (%d placemarks)" % (p.relative_to(ROOT).as_posix(), len(items)))


# ---------------------------------------------------------------- main

def main():
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except AttributeError:
        pass
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--lenient", action="store_true", help="skip invalid records instead of failing")
    args = ap.parse_args()

    today = dt.date.today()
    districts, geo = load_reference()
    records = load_raw([d["name"] for d in districts], today, args.lenient)
    enrichments = load_enrichments(args.lenient)
    n_raw = len(records)
    records = assign_districts(records, geo)
    if len(records) < n_raw:
        warn("%d record(s) dropped: no district and no coordinates" % (n_raw - len(records)))
    incidents = dedupe(records)
    assign_ids(incidents)  # ids from pre-enrichment records -> stable for enrich_*.json match_id
    apply_enrichments(incidents, enrichments, geo, args.lenient)
    classify_sources(incidents)
    stats = district_stats(incidents, districts, today)

    out_incidents = []
    for r in incidents:
        o = {"id": r["id"]}
        o.update({k: r[k] for k in REQUIRED + OPTIONAL})
        o["source_kinds"] = r["source_kinds"]
        o["confirmed"] = r["confirmed"]
        if len(r.get("_merged", [])) > 1:
            o["merged_from"] = len(r["_merged"])
        out_incidents.append(o)
    unassigned = sum(r["district"] is None for r in incidents)
    n_confirmed = sum(r["confirmed"] for r in incidents)
    result = {
        "generated": dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat(),
        "period": {"from": START_DATE.isoformat(), "to": today.isoformat()},
        "incident_count": len(out_incidents),
        "unassigned_count": unassigned,
        "confirmed_count": n_confirmed,
        "incidents": out_incidents,
        "district_stats": stats,
    }
    OUT_JSON.write_text(json.dumps(result, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    print("wrote %s: %d incidents from %d raw records (%d without district)" % (
        OUT_JSON.relative_to(ROOT).as_posix(), len(out_incidents), n_raw, unassigned))
    print("confirmed (official/media source): %d, unconfirmed (aggregators only): %d" % (
        n_confirmed, len(out_incidents) - n_confirmed))
    write_kml(incidents, stats, geo)
    print("district ranking (1 = lowest combined density):")
    for s in sorted(stats, key=lambda s: s["safety_rank"]):
        print("  %2d. %-15s count=%-4d confirmed=%-4d per_km2=%.3f per_100k=%.2f" % (
            s["safety_rank"], s["name"], s["count"], s["confirmed"], s["per_km2"], s["per_100k"]))


if __name__ == "__main__":
    main()
