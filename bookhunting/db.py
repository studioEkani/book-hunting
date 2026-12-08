"""Base MASTER en SQLite.

Principe : on n'écrase jamais, on enrichit. Les tables distinguent
l'oeuvre (works), l'édition (editions), l'annonce (listings) et
l'exemplaire acheté (acquisitions).
"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS works (
    id INTEGER PRIMARY KEY,
    title TEXT NOT NULL,
    author TEXT,
    category TEXT,                -- Livre, Manga, BD, Comics
    notes TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS editions (
    id INTEGER PRIMARY KEY,
    work_id INTEGER REFERENCES works(id),
    publisher TEXT,
    year INTEGER,
    isbn TEXT,
    edition_label TEXT,           -- EO, 1er tirage, tirage de tête...
    rarity_source TEXT,           -- référence documentée (BnF, BDGest...) ; jamais inventée
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS searches (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL UNIQUE,
    query TEXT NOT NULL,
    mode TEXT NOT NULL DEFAULT 'opportunity',
    category TEXT NOT NULL DEFAULT 'Livre',
    max_price REAL,
    marketplaces TEXT NOT NULL DEFAULT '["EBAY_FR"]',
    ebay_category_ids TEXT NOT NULL DEFAULT '267',
    active INTEGER NOT NULL DEFAULT 1,
    origin TEXT NOT NULL DEFAULT 'yaml',   -- yaml | telegram
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS listings (
    id INTEGER PRIMARY KEY,
    source TEXT NOT NULL,
    external_id TEXT NOT NULL,
    title TEXT NOT NULL,
    url TEXT NOT NULL,
    image_url TEXT,
    price REAL,
    shipping REAL,
    currency TEXT,
    condition TEXT,
    seller TEXT,
    buying_option TEXT,
    location TEXT,
    category TEXT,
    search_name TEXT,
    priority TEXT,
    score INTEGER,
    reasons TEXT,                 -- JSON list
    status TEXT NOT NULL DEFAULT 'new',  -- new | alerted | ignored | bought | wishlist
    listed_at TEXT,
    first_seen TEXT NOT NULL,
    last_seen TEXT NOT NULL,
    raw TEXT,
    UNIQUE(source, external_id)
);

CREATE TABLE IF NOT EXISTS price_history (
    id INTEGER PRIMARY KEY,
    listing_id INTEGER NOT NULL REFERENCES listings(id),
    price REAL,
    shipping REAL,
    kind TEXT NOT NULL DEFAULT 'affiche',  -- affiche (prix demandé) | realise (vente conclue)
    seen_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS alerts (
    id INTEGER PRIMARY KEY,
    listing_id INTEGER NOT NULL REFERENCES listings(id),
    kind TEXT NOT NULL,            -- new | price_drop
    priority TEXT,
    telegram_message_id INTEGER,
    sent_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS acquisitions (
    id INTEGER PRIMARY KEY,
    listing_id INTEGER REFERENCES listings(id),
    edition_id INTEGER REFERENCES editions(id),
    purchase_price REAL,
    purchase_shipping REAL,
    purchased_at TEXT NOT NULL,
    resale_price REAL,
    resale_fees REAL,
    resold_at TEXT,
    notes TEXT
);

CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    status TEXT,
    searches_run INTEGER DEFAULT 0,
    items_seen INTEGER DEFAULT 0,
    new_listings INTEGER DEFAULT 0,
    alerts_sent INTEGER DEFAULT 0,
    errors TEXT
);

CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT
);
"""


def now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def connect(path: Path | str) -> sqlite3.Connection:
    if str(path) != ":memory:":
        Path(path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.executescript(SCHEMA)
    return conn


# ---------- settings ----------
def get_setting(conn, key, default=None):
    row = conn.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    return row["value"] if row else default


def set_setting(conn, key, value):
    conn.execute("INSERT INTO settings(key, value) VALUES(?, ?) "
                 "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, str(value)))
    conn.commit()


# ---------- searches ----------
def sync_yaml_searches(conn, specs) -> None:
    """Ajoute les recherches du YAML absentes de la base. Ne modifie pas celles
    déjà présentes : les changements faits depuis Telegram (budget, pause) priment."""
    ts = now()
    for s in specs:
        conn.execute(
            "INSERT OR IGNORE INTO searches(name, query, mode, category, max_price, marketplaces,"
            " ebay_category_ids, active, origin, created_at, updated_at)"
            " VALUES(?,?,?,?,?,?,?,?, 'yaml', ?, ?)",
            (s.name, s.query, s.mode, s.category, s.max_price, json.dumps(s.marketplaces),
             s.ebay_category_ids, int(s.active), ts, ts))
    conn.commit()


def add_search(conn, name, query, mode="wishlist", category="Livre", max_price=None,
               marketplaces=("EBAY_FR",)) -> bool:
    ts = now()
    cur = conn.execute(
        "INSERT OR IGNORE INTO searches(name, query, mode, category, max_price, marketplaces,"
        " active, origin, created_at, updated_at) VALUES(?,?,?,?,?,?,1,'telegram',?,?)",
        (name, query, mode, category, max_price, json.dumps(list(marketplaces)), ts, ts))
    conn.commit()
    return cur.rowcount == 1


def active_searches(conn):
    return conn.execute("SELECT * FROM searches WHERE active=1 ORDER BY mode DESC, id").fetchall()


def find_search(conn, ref: str):
    if ref.isdigit():
        return conn.execute("SELECT * FROM searches WHERE id=?", (int(ref),)).fetchone()
    return conn.execute("SELECT * FROM searches WHERE name=? COLLATE NOCASE", (ref,)).fetchone()


def update_search(conn, search_id, **fields):
    if not fields:
        return
    cols = ", ".join(f"{k}=?" for k in fields)
    conn.execute(f"UPDATE searches SET {cols}, updated_at=? WHERE id=?",
                 (*fields.values(), now(), search_id))
    conn.commit()


def delete_search(conn, search_id):
    conn.execute("DELETE FROM searches WHERE id=?", (search_id,))
    conn.commit()


# ---------- listings ----------
def upsert_listing(conn, item: dict) -> tuple[int, str, float | None]:
    """Insère ou met à jour une annonce (dédoublonnage par source + id externe).

    Retourne (listing_id, état, ancien_prix) où état vaut 'new', 'price_drop',
    'price_up' ou 'seen'."""
    ts = now()
    row = conn.execute("SELECT id, price, shipping FROM listings WHERE source=? AND external_id=?",
                       (item["source"], item["external_id"])).fetchone()
    if row is None:
        cur = conn.execute(
            "INSERT INTO listings(source, external_id, title, url, image_url, price, shipping, currency,"
            " condition, seller, buying_option, location, category, search_name, listed_at,"
            " first_seen, last_seen, raw) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (item["source"], item["external_id"], item["title"], item["url"], item.get("image_url"),
             item.get("price"), item.get("shipping"), item.get("currency"), item.get("condition"),
             item.get("seller"), item.get("buying_option"), item.get("location"), item.get("category"),
             item.get("search_name"), item.get("listed_at"), ts, ts, json.dumps(item.get("raw", {}))))
        lid = cur.lastrowid
        conn.execute("INSERT INTO price_history(listing_id, price, shipping, seen_at) VALUES(?,?,?,?)",
                     (lid, item.get("price"), item.get("shipping"), ts))
        conn.commit()
        return lid, "new", None

    lid, old_price = row["id"], row["price"]
    state = "seen"
    new_price = item.get("price")
    conn.execute("UPDATE listings SET last_seen=?, price=?, shipping=?, image_url=COALESCE(?, image_url)"
                 " WHERE id=?", (ts, new_price, item.get("shipping"), item.get("image_url"), lid))
    if new_price is not None and old_price is not None and abs(new_price - old_price) > 0.009:
        state = "price_drop" if new_price < old_price else "price_up"
        conn.execute("INSERT INTO price_history(listing_id, price, shipping, seen_at) VALUES(?,?,?,?)",
                     (lid, new_price, item.get("shipping"), ts))
    conn.commit()
    return lid, state, old_price


def set_listing_score(conn, lid, priority, score, reasons):
    conn.execute("UPDATE listings SET priority=?, score=?, reasons=? WHERE id=?",
                 (priority, score, json.dumps(reasons, ensure_ascii=False), lid))
    conn.commit()


def set_listing_status(conn, lid, status):
    conn.execute("UPDATE listings SET status=? WHERE id=?", (status, lid))
    conn.commit()


def get_listing(conn, lid):
    return conn.execute("SELECT * FROM listings WHERE id=?", (lid,)).fetchone()


def latest_opportunities(conn, limit=10):
    return conn.execute(
        "SELECT * FROM listings WHERE priority IN ('P1','P2','P3') AND status NOT IN ('ignored')"
        " ORDER BY first_seen DESC, priority LIMIT ?", (limit,)).fetchall()


def record_alert(conn, lid, kind, priority, message_id):
    conn.execute("INSERT INTO alerts(listing_id, kind, priority, telegram_message_id, sent_at)"
                 " VALUES(?,?,?,?,?)", (lid, kind, priority, message_id, now()))
    conn.execute("UPDATE listings SET status='alerted' WHERE id=? AND status='new'", (lid,))
    conn.commit()


def already_alerted(conn, lid, kind="new") -> bool:
    return conn.execute("SELECT 1 FROM alerts WHERE listing_id=? AND kind=?", (lid, kind)).fetchone() is not None


def record_purchase(conn, lid, price=None, shipping=None):
    l = get_listing(conn, lid)
    conn.execute("INSERT INTO acquisitions(listing_id, purchase_price, purchase_shipping, purchased_at)"
                 " VALUES(?,?,?,?)", (lid, price if price is not None else (l["price"] if l else None),
                                     shipping if shipping is not None else (l["shipping"] if l else None), now()))
    set_listing_status(conn, lid, "bought")


# ---------- runs ----------
def start_run(conn) -> int:
    cur = conn.execute("INSERT INTO runs(started_at, status) VALUES(?, 'running')", (now(),))
    conn.commit()
    return cur.lastrowid


def finish_run(conn, run_id, status, **stats):
    errors = stats.pop("errors", None)
    conn.execute(
        "UPDATE runs SET finished_at=?, status=?, searches_run=?, items_seen=?, new_listings=?,"
        " alerts_sent=?, errors=? WHERE id=?",
        (now(), status, stats.get("searches_run", 0), stats.get("items_seen", 0),
         stats.get("new_listings", 0), stats.get("alerts_sent", 0),
         json.dumps(errors, ensure_ascii=False) if errors else None, run_id))
    conn.commit()
