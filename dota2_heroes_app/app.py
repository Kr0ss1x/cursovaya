from __future__ import annotations

import json
import os
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.request import urlopen

from flask import Flask, abort, flash, g, redirect, render_template, request, url_for

BASE_DIR = Path(__file__).resolve().parent
DB_PATH = BASE_DIR / "instance" / "heroes.sqlite3"
SEED_PATH = BASE_DIR / "data" / "seed_heroes.json"
API_URL = "https://api.opendota.com/api/heroStats"
CACHE_HOURS = 24

PRIMARY_ATTR_LABELS = {
    "str": "Strength",
    "agi": "Agility",
    "int": "Intelligence",
    "all": "Universal",
}


def create_app() -> Flask:
    app = Flask(__name__)
    app.config["SECRET_KEY"] = os.getenv("SECRET_KEY", "dev-secret-key")
    app.config["DATABASE"] = str(DB_PATH)
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)

    @app.before_request
    def before_request() -> None:
        g.db = get_db(app.config["DATABASE"])
        initialize_db(g.db)
        sync_if_needed(g.db)

    @app.teardown_request
    def teardown_request(exception: Exception | None) -> None:
        db = g.pop("db", None)
        if db is not None:
            db.close()

    @app.context_processor
    def inject_globals() -> dict[str, Any]:
        favorites_count = 0
        compare_count = 0
        if hasattr(g, "db"):
            favorites_count = count_favorites(g.db)
            compare_count = count_compare_items(g.db)
        return {
            "primary_attr_labels": PRIMARY_ATTR_LABELS,
            "favorites_count": favorites_count,
            "compare_count": compare_count,
            "current_year": datetime.now().year,
        }

    @app.route("/")
    def index() -> str:
        search = request.args.get("search", "").strip()
        role = request.args.get("role", "").strip()
        attack_type = request.args.get("attack_type", "").strip()
        primary_attr = request.args.get("primary_attr", "").strip()
        sort = request.args.get("sort", "name")
        heroes = get_filtered_heroes(g.db, search=search, role=role, attack_type=attack_type, primary_attr=primary_attr, sort=sort)
        roles = get_all_roles(g.db)
        return render_template("index.html", heroes=heroes, roles=roles, filters={"search": search, "role": role, "attack_type": attack_type, "primary_attr": primary_attr, "sort": sort})

    @app.route("/hero/<int:hero_id>")
    def hero_detail(hero_id: int) -> str:
        hero = get_hero_by_id(g.db, hero_id)
        if not hero:
            abort(404)
        return render_template("hero_detail.html", hero=hero, similar_heroes=get_similar_heroes(g.db, hero, limit=4), is_favorite=is_favorite(g.db, hero_id), in_compare=is_in_compare(g.db, hero_id))

    @app.route("/favorites")
    def favorites() -> str:
        return render_template("favorites.html", heroes=get_favorite_heroes(g.db))

    @app.post("/favorites/toggle/<int:hero_id>")
    def toggle_favorite(hero_id: int):
        hero = get_hero_by_id(g.db, hero_id)
        if not hero:
            abort(404)
        if is_favorite(g.db, hero_id):
            g.db.execute("DELETE FROM favorites WHERE hero_id = ?", (hero_id,))
            flash(f"{hero['localized_name']} removed from favorites.", "info")
        else:
            g.db.execute("INSERT INTO favorites (hero_id) VALUES (?)", (hero_id,))
            flash(f"{hero['localized_name']} added to favorites.", "success")
        g.db.commit()
        return redirect(request.referrer or url_for("index"))

    @app.post("/compare/toggle/<int:hero_id>")
    def toggle_compare(hero_id: int):
        hero = get_hero_by_id(g.db, hero_id)
        if not hero:
            abort(404)
        if is_in_compare(g.db, hero_id):
            g.db.execute("DELETE FROM compare_list WHERE hero_id = ?", (hero_id,))
            flash(f"{hero['localized_name']} removed from comparison.", "info")
        else:
            if count_compare_items(g.db) >= 2:
                flash("You can compare only two heroes at a time.", "warning")
                return redirect(request.referrer or url_for("index"))
            g.db.execute("INSERT INTO compare_list (hero_id) VALUES (?)", (hero_id,))
            flash(f"{hero['localized_name']} added to comparison.", "success")
        g.db.commit()
        return redirect(request.referrer or url_for("index"))

    @app.route("/compare")
    def compare() -> str:
        return render_template("compare.html", heroes=get_compare_heroes(g.db))

    @app.post("/compare/clear")
    def clear_compare():
        g.db.execute("DELETE FROM compare_list")
        g.db.commit()
        flash("Comparison list cleared.", "info")
        return redirect(url_for("compare"))

    @app.post("/refresh")
    def refresh_data():
        synced = sync_heroes(g.db, force=False)
        flash("Hero data has been refreshed." if synced else "Using cached or seed data; remote update unavailable.", "success" if synced else "warning")
        return redirect(request.referrer or url_for("index"))

    @app.errorhandler(404)
    def not_found(error):
        return render_template("404.html"), 404

    return app


def get_db(path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    return conn


def initialize_db(db: sqlite3.Connection) -> None:
    db.executescript(
        """
        CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS heroes (
            id INTEGER PRIMARY KEY,
            name TEXT NOT NULL,
            localized_name TEXT NOT NULL,
            primary_attr TEXT NOT NULL,
            attack_type TEXT NOT NULL,
            roles TEXT NOT NULL,
            img TEXT,
            icon TEXT,
            base_health REAL,
            base_mana REAL,
            base_armor REAL,
            move_speed REAL,
            base_attack_min REAL,
            base_attack_max REAL,
            base_str REAL,
            base_agi REAL,
            base_int REAL,
            str_gain REAL,
            agi_gain REAL,
            int_gain REAL,
            attack_range REAL,
            legs INTEGER,
            lore TEXT DEFAULT ''
        );
        CREATE TABLE IF NOT EXISTS favorites (hero_id INTEGER PRIMARY KEY, created_at TEXT DEFAULT CURRENT_TIMESTAMP);
        CREATE TABLE IF NOT EXISTS compare_list (hero_id INTEGER PRIMARY KEY, created_at TEXT DEFAULT CURRENT_TIMESTAMP);
        """
    )
    db.commit()


def sync_if_needed(db: sqlite3.Connection) -> None:
    last_sync = get_meta(db, "last_sync")
    hero_count = db.execute("SELECT COUNT(*) FROM heroes").fetchone()[0]
    if hero_count == 0:
        sync_heroes(db, force=True)
        return
    if last_sync:
        if datetime.utcnow() - datetime.fromisoformat(last_sync) < timedelta(hours=CACHE_HOURS):
            return
    sync_heroes(db, force=False)


def load_seed() -> list[dict[str, Any]]:
    return json.loads(SEED_PATH.read_text(encoding="utf-8"))


def sync_heroes(db: sqlite3.Connection, force: bool = False) -> bool:
    payload: list[dict[str, Any]] | None = None
    try:
        with urlopen(API_URL, timeout=20) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except Exception:
        if SEED_PATH.exists():
            payload = load_seed()
        elif force:
            raise
        else:
            return False
    if not isinstance(payload, list) or not payload:
        return False
    db.execute("DELETE FROM heroes")
    insert_sql = """INSERT INTO heroes (
        id, name, localized_name, primary_attr, attack_type, roles, img, icon, base_health, base_mana, base_armor, move_speed,
        base_attack_min, base_attack_max, base_str, base_agi, base_int, str_gain, agi_gain, int_gain, attack_range, legs, lore
    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"""
    for hero in payload:
        db.execute(insert_sql, (
            hero.get("id"), hero.get("name", ""), hero.get("localized_name", "Unknown Hero"), hero.get("primary_attr", "all"), hero.get("attack_type", "Unknown"),
            ", ".join(hero.get("roles", [])), hero.get("img", ""), hero.get("icon", ""), hero.get("base_health", 0), hero.get("base_mana", 0), hero.get("base_armor", 0), hero.get("move_speed", 0),
            hero.get("base_attack_min", 0), hero.get("base_attack_max", 0), hero.get("base_str", 0), hero.get("base_agi", 0), hero.get("base_int", 0), hero.get("str_gain", 0), hero.get("agi_gain", 0), hero.get("int_gain", 0),
            hero.get("attack_range", 0), hero.get("legs", 2), hero.get("lore", "") or ""
        ))
    set_meta(db, "last_sync", datetime.utcnow().isoformat())
    db.commit()
    return True


def get_meta(db: sqlite3.Connection, key: str) -> str | None:
    row = db.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    return row[0] if row else None


def set_meta(db: sqlite3.Connection, key: str, value: str) -> None:
    db.execute("INSERT INTO meta (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value", (key, value))


def build_image_url(path: str | None) -> str:
    if not path:
        return "https://cdn.cloudflare.steamstatic.com/apps/dota2/images/dota_react/heroes/default.png"
    if path.startswith(("http://", "https://")):
        return path
    if path.startswith("/"):
        return f"https://cdn.cloudflare.steamstatic.com{path}"
    return f"https://cdn.cloudflare.steamstatic.com/{path}"


def row_to_hero(row: sqlite3.Row) -> dict[str, Any]:
    hero = dict(row)
    hero["roles_list"] = [item.strip() for item in hero["roles"].split(",") if item.strip()]
    hero["primary_attr_label"] = PRIMARY_ATTR_LABELS.get(hero["primary_attr"], hero["primary_attr"])
    hero["img_url"] = build_image_url(hero.get("img"))
    hero["icon_url"] = build_image_url(hero.get("icon"))
    hero["power_score"] = round((hero.get("base_attack_max") or 0) + (hero.get("move_speed") or 0) / 5 + (hero.get("base_armor") or 0) * 4, 1)
    return hero


def get_filtered_heroes(db: sqlite3.Connection, *, search: str = "", role: str = "", attack_type: str = "", primary_attr: str = "", sort: str = "name") -> list[dict[str, Any]]:
    query = "SELECT * FROM heroes WHERE 1=1"
    params: list[Any] = []
    if search:
        query += " AND (localized_name LIKE ? OR name LIKE ?)"
        like = f"%{search}%"
        params.extend([like, like])
    if role:
        query += " AND roles LIKE ?"
        params.append(f"%{role}%")
    if attack_type:
        query += " AND attack_type = ?"
        params.append(attack_type)
    if primary_attr:
        query += " AND primary_attr = ?"
        params.append(primary_attr)
    order_map = {
        "name": "localized_name COLLATE NOCASE ASC",
        "attack": "base_attack_max DESC, localized_name ASC",
        "speed": "move_speed DESC, localized_name ASC",
        "armor": "base_armor DESC, localized_name ASC",
        "roles": "LENGTH(roles) DESC, localized_name ASC",
    }
    rows = db.execute(query + f" ORDER BY {order_map.get(sort, order_map['name'])}", params).fetchall()
    return [row_to_hero(row) for row in rows]


def get_all_roles(db: sqlite3.Connection) -> list[str]:
    roles: set[str] = set()
    for row in db.execute("SELECT roles FROM heroes").fetchall():
        roles.update(role.strip() for role in row[0].split(",") if role.strip())
    return sorted(roles)


def get_hero_by_id(db: sqlite3.Connection, hero_id: int) -> dict[str, Any] | None:
    row = db.execute("SELECT * FROM heroes WHERE id = ?", (hero_id,)).fetchone()
    return row_to_hero(row) if row else None


def get_similar_heroes(db: sqlite3.Connection, hero: dict[str, Any], limit: int = 4) -> list[dict[str, Any]]:
    rows = db.execute("SELECT * FROM heroes WHERE id != ? AND primary_attr = ? ORDER BY ABS(move_speed - ?) ASC, ABS(base_attack_max - ?) ASC LIMIT ?", (hero["id"], hero["primary_attr"], hero["move_speed"], hero["base_attack_max"], limit)).fetchall()
    return [row_to_hero(row) for row in rows]


def is_favorite(db: sqlite3.Connection, hero_id: int) -> bool:
    return db.execute("SELECT 1 FROM favorites WHERE hero_id = ?", (hero_id,)).fetchone() is not None


def count_favorites(db: sqlite3.Connection) -> int:
    return db.execute("SELECT COUNT(*) FROM favorites").fetchone()[0]


def get_favorite_heroes(db: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = db.execute("SELECT h.* FROM heroes h JOIN favorites f ON f.hero_id = h.id ORDER BY h.localized_name COLLATE NOCASE ASC").fetchall()
    return [row_to_hero(row) for row in rows]


def is_in_compare(db: sqlite3.Connection, hero_id: int) -> bool:
    return db.execute("SELECT 1 FROM compare_list WHERE hero_id = ?", (hero_id,)).fetchone() is not None


def count_compare_items(db: sqlite3.Connection) -> int:
    return db.execute("SELECT COUNT(*) FROM compare_list").fetchone()[0]


def get_compare_heroes(db: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = db.execute("SELECT h.* FROM heroes h JOIN compare_list c ON c.hero_id = h.id ORDER BY c.created_at ASC").fetchall()
    return [row_to_hero(row) for row in rows]


app = create_app()

if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port, debug=False)
