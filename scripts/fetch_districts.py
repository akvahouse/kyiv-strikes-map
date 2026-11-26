"""Fetch Kyiv's 10 raion boundaries from OpenStreetMap (Overpass API) and write
data/geo/kyiv_districts.geojson. Python stdlib only.

Usage:
  python scripts/fetch_districts.py               # query Overpass
  python scripts/fetch_districts.py cached.json   # convert a saved Overpass response

In OSM the Kyiv raions are boundary=administrative, admin_level=10, place=borough.
Data (c) OpenStreetMap contributors, ODbL.
"""
import json
import math
import sys
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "data" / "geo" / "kyiv_districts.geojson"
OVERPASS = "https://overpass-api.de/api/interpreter"
QUERY = """[out:json][timeout:180];
rel(50.2,30.2,50.65,30.85)["boundary"="administrative"]["admin_level"="10"]["place"="borough"];
out geom;"""
NAMES = ["Голосіївський", "Дарницький", "Деснянський", "Дніпровський", "Оболонський",
         "Печерський", "Подільський", "Святошинський", "Солом'янський", "Шевченківський"]


def fetch():
    body = urllib.parse.urlencode({"data": QUERY}).encode()
    req = urllib.request.Request(OVERPASS, data=body, headers={"User-Agent": "kyiv-heatmap-script/1.0"})
    with urllib.request.urlopen(req, timeout=300) as r:
        return json.load(r)


def assemble(ways):
    """Join way coordinate lists end-to-end into closed rings."""
    ways = [w[:] for w in ways if len(w) >= 2]
    rings = []
    while ways:
        ring = ways.pop(0)
        while ring[0] != ring[-1]:
            for i, w in enumerate(ways):
                if w[0] == ring[-1]:
                    ring += w[1:]
                elif w[-1] == ring[-1]:
                    ring += w[::-1][1:]
                elif w[-1] == ring[0]:
                    ring = w[:-1] + ring
                elif w[0] == ring[0]:
                    ring = w[::-1][:-1] + ring
                else:
                    continue
                ways.pop(i)
                break
            else:
                raise ValueError("cannot close ring (%d open ways left)" % len(ways))
        rings.append(ring)
    return rings


def ring_area_m2(ring):
    """Signed area of a lon/lat ring on a sphere (Chamberlain & Duquette 2007)."""
    R = 6371008.8
    s = 0.0
    for (x1, y1), (x2, y2) in zip(ring, ring[1:]):
        s += math.radians(x2 - x1) * (2 + math.sin(math.radians(y1)) + math.sin(math.radians(y2)))
    return s * R * R / 2.0


def point_in_ring(x, y, ring):
    inside = False
    for (x1, y1), (x2, y2) in zip(ring, ring[1:]):
        if (y1 > y) != (y2 > y) and x < x1 + (y - y1) * (x2 - x1) / (y2 - y1):
            inside = not inside
    return inside


def dedupe(ring):
    out = [ring[0]]
    for p in ring[1:]:
        if p != out[-1]:
            out.append(p)
    return out


def convert(data):
    feats = []
    for el in data["elements"]:
        name = el["tags"].get("name:uk") or el["tags"]["name"]
        short = name.replace(" район", "").replace("’", "'").replace("ʼ", "'")
        if short not in NAMES:
            raise ValueError("unexpected district name %r" % name)
        outer, inner = [], []
        for m in el["members"]:
            if m["type"] != "way" or "geometry" not in m:
                continue
            coords = [(round(p["lon"], 5), round(p["lat"], 5)) for p in m["geometry"]]
            if m["role"] == "inner":
                inner.append(coords)
            elif m["role"] in ("outer", ""):
                outer.append(coords)
        outers = [dedupe(r) for r in assemble(outer)]
        inners = [dedupe(r) for r in assemble(inner)] if inner else []
        polys = []
        for r in outers:
            if ring_area_m2(r) < 0:  # GeoJSON RFC 7946: exterior counter-clockwise
                r = r[::-1]
            polys.append([r])
        for h in inners:
            if ring_area_m2(h) > 0:
                h = h[::-1]
            for p in polys:
                if point_in_ring(h[0][0], h[0][1], p[0]):
                    p.append(h)
                    break
        geom = ({"type": "Polygon", "coordinates": polys[0]} if len(polys) == 1
                else {"type": "MultiPolygon", "coordinates": polys})
        feats.append({"type": "Feature",
                      "properties": {"name": short, "osm_relation": el["id"],
                                     "katotth": el["tags"].get("katotth")},
                      "geometry": geom})
    feats.sort(key=lambda f: NAMES.index(f["properties"]["name"]))
    if [f["properties"]["name"] for f in feats] != NAMES:
        raise ValueError("expected exactly the 10 districts, got %s" % [f["properties"]["name"] for f in feats])
    return {"type": "FeatureCollection",
            "attribution": "Data (c) OpenStreetMap contributors, ODbL 1.0 (openstreetmap.org/copyright)",
            "features": feats}


def main():
    if len(sys.argv) > 1:
        data = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
    else:
        data = fetch()
    fc = convert(data)
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(fc, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    for f in fc["features"]:
        g = f["geometry"]
        polys = g["coordinates"] if g["type"] == "MultiPolygon" else [g["coordinates"]]
        area = sum(ring_area_m2(p[0]) + sum(ring_area_m2(h) for h in p[1:]) for p in polys) / 1e6
        print("%-16s %8.2f km2  %s rings" % (f["properties"]["name"], area, sum(len(p) for p in polys)))
    print("wrote %s (%d bytes)" % (OUT, OUT.stat().st_size))


if __name__ == "__main__":
    main()
