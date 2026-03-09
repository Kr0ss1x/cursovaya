# Dota 2 Hero Finder

Complete Flask web application for searching Dota 2 heroes, filtering them, saving favorites, and comparing two heroes side by side.

## Features
- Search by hero name
- Filter by role, attack type, and primary attribute
- Sort by attack, speed, armor, or name
- Hero detail pages with stats
- Favorites stored in SQLite
- Two-hero comparison page
- Automatic sync from OpenDota API
- Local seed dataset fallback for offline first launch

## Run
```bash
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
python app.py
```
Then open `http://127.0.0.1:5000`.

## Notes
On first launch the app tries to load full hero data from OpenDota. If the API is unavailable, it starts with the included seed dataset and will refresh later when the API becomes reachable.
