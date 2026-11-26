# filemap
- CLAUDE.md — agent rules, commands
- docs/SPEC.md — goals, data schema, methodology, UI spec
- docs/PLAN.md — task list and status
- data/raw/ — per-period researched incidents (input to build_data.py)
- data/geo/kyiv_districts.geojson — 10 district boundaries
- data/districts.json — district area/population
- data/incidents.json — generated merged dataset + stats (do not edit by hand)
- scripts/build_data.py — validate, dedupe, assign districts, compute stats
- src/ — the map page (index.html, app.js, style.css)
