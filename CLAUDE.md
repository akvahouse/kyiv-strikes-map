# Kyiv strike heatmap

Static Leaflet page + Python stdlib data scripts. Spec: docs/SPEC.md, tasks: docs/PLAN.md, navigation: filemap.md.

## Commands
- Build data: `python scripts/build_data.py` (reads data/raw/*.json → data/incidents.json)
- Preview: `python -m http.server 8000` from repo root, open http://localhost:8000/src/

## Conventions
- UI text and district names in Ukrainian; district names must match data/districts.json exactly.
- Coordinates rounded to 3 decimals; never more precise than street/object level.
- Every incident needs ≥1 source URL; Kyiv city only (no oblast).
- No build step, no npm: libraries from CDN (unpkg) with pinned versions.
- Python: stdlib only.
- Update filemap.md when adding or moving files.
