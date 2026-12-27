from bookhunting import db
from bookhunting.commands import handle_callback, handle_command
from bookhunting.config import SearchSpec


def listing(ext="1", price=10.0):
    return {"source": "ebay", "external_id": ext, "title": "Akira 1 Glénat EO", "url": "https://ebay.fr/itm/1",
            "price": price, "shipping": 3.0, "currency": "EUR", "category": "Manga"}


def test_dedup_and_price_drop():
    conn = db.connect(":memory:")
    lid, state, _ = db.upsert_listing(conn, listing())
    assert state == "new"
    lid2, state, _ = db.upsert_listing(conn, listing())
    assert (lid2, state) == (lid, "seen")
    _, state, old = db.upsert_listing(conn, listing(price=7.0))
    assert state == "price_drop" and old == 10.0
    assert conn.execute("SELECT COUNT(*) FROM listings").fetchone()[0] == 1
    assert conn.execute("SELECT COUNT(*) FROM price_history").fetchone()[0] == 2


def test_yaml_sync_does_not_overwrite_telegram_changes():
    conn = db.connect(":memory:")
    spec = SearchSpec(name="A", query="a", max_price=50)
    db.sync_yaml_searches(conn, [spec])
    s = db.find_search(conn, "A")
    db.update_search(conn, s["id"], max_price=99)
    db.sync_yaml_searches(conn, [spec])
    assert db.find_search(conn, "A")["max_price"] == 99


def test_commands_flow():
    conn = db.connect(":memory:")
    assert "ajoutée" in handle_command(conn, "/ajouter Akira | akira glenat | 80 | Manga")
    s = db.find_search(conn, "Akira")
    assert s["category"] == "Manga" and s["max_price"] == 80 and s["mode"] == "wishlist"
    assert "60" in handle_command(conn, f"/budget {s['id']} 60")
    assert "pause" in handle_command(conn, f"/pause {s['id']}")
    assert db.find_search(conn, "Akira")["active"] == 0
    assert "Akira" in handle_command(conn, "/wishlist")
    assert "supprimée" in handle_command(conn, f"/supprimer {s['id']}")


def test_buttons():
    conn = db.connect(":memory:")
    lid, _, _ = db.upsert_listing(conn, listing())
    assert "achetée" in handle_callback(conn, f"bought:{lid}")
    assert db.get_listing(conn, lid)["status"] == "bought"
    assert conn.execute("SELECT purchase_price FROM acquisitions").fetchone()[0] == 10.0
    assert "Wishlist" in handle_callback(conn, f"wish:{lid}") or "wishlist" in handle_callback(conn, f"wish:{lid}")


def test_statut():
    conn = db.connect(":memory:")
    assert "Aucun" in handle_command(conn, "/statut")
    rid = db.start_run(conn)
    db.finish_run(conn, rid, "partial", errors=["eBay KO"], items_seen=3)
    out = handle_command(conn, "/statut")
    assert "3 annonces vues" in out and "eBay KO" in out


def test_add_list_bulk():
    from bookhunting.commands import add_list, parse_line
    assert parse_line("Akira tome 1 80€") == ("Akira tome 1", 80.0)
    assert parse_line("Tintin 12") == ("Tintin 12", None)
    assert parse_line("- Voyage au bout de la nuit | 150") == ("Voyage au bout de la nuit", 150.0)
    conn = db.connect(":memory:")
    out = add_list(conn, "Akira tome 1 80€\nCéline Voyage au bout de la nuit EO\n\nTintin 12\n9782505011002")
    assert "4 livre(s) ajouté(s)" in out and "1 ISBN" in out
    akira = db.find_search(conn, "Akira tome 1")
    assert akira["max_price"] == 80 and akira["category"] == "Manga" and akira["mode"] == "wishlist"
    assert "déjà présent" in add_list(conn, "Akira tome 1")
    assert "2 livre(s)" in handle_command(conn, "/liste\nLe Petit Prince EO\nMaus Art Spiegelman")


def test_no_alert_without_value():
    from bookhunting import intel
    assert intel.alert_value({"offer": {}, "gap": None}) is None
    ref = {"isbn": "9782505011002"}
    # même ISBN, 3 prix : accepté
    assert intel.alert_value({"offer": {"isbn": "9782505011002"}, "ref": ref, "value": 80.0, "n_values": 3}) == 80.0
    # rapprochement par titre (annonce sans ISBN) : refusé
    assert intel.alert_value({"offer": {}, "ref": ref, "value": 80.0, "n_values": 3}) is None
    # marché spécialiste trouvé par le titre : refusé
    assert intel.alert_value({"kind": "marche_specialiste", "offer": {}, "market": {"price_eur": 1027}}) is None


def test_groups_frequency_and_retired(tmp_path):
    from datetime import datetime, timedelta, timezone
    from bookhunting.config import load_yaml_searches, retired_searches
    y = tmp_path / "s.yaml"
    y.write_text("""
defaults: {marketplaces: [EBAY_FR], max_price: 150}
searches:
  - {name: Livres photo & catalogues, query: photobook}
retired: [Livres photo & catalogues, Daido Moriyama first edition]
search_groups:
  - prefix: Photo
    category: Photobook
    every_hours: 24
    marketplaces: [EBAY_FR, EBAY_GB]
    ebay_category_ids: ""
    queries:
      - Larry Clark Tulsa 1971
      - {label: Fukase, query: fukase ravens}
""", encoding="utf-8")
    data, specs = load_yaml_searches(y)
    tulsa = next(s for s in specs if s.name == "Photo · Larry Clark Tulsa 1971")
    assert tulsa.every_hours == 24 and tulsa.marketplaces == ["EBAY_FR", "EBAY_GB"]
    assert tulsa.ebay_category_ids == "" and tulsa.mode == "wishlist" and tulsa.max_price == 150
    assert any(s.name == "Photo · Fukase" and s.query == "fukase ravens" for s in specs)

    conn = db.connect(":memory:")
    db.add_search(conn, "Moriyama", "Daido Moriyama first edition")     # ajoutée depuis Telegram
    db.sync_yaml_searches(conn, specs)
    assert db.retire_searches(conn, retired_searches(data)) == 2
    assert db.find_search(conn, "Livres photo & catalogues") is None and db.find_search(conn, "Moriyama") is None

    s = db.find_search(conn, "Photo · Larry Clark Tulsa 1971")
    assert db.search_due(s)                      # jamais lancée
    db.mark_search_run(conn, s["id"])
    s = db.find_search(conn, s["name"])
    assert not db.search_due(s)
    later = datetime.now(timezone.utc) + timedelta(hours=23, minutes=40)
    assert db.search_due(s, later)               # tolérance de 30 min


def test_long_wishlist_is_summarised():
    conn = db.connect(":memory:")
    for i in range(80):
        db.add_search(conn, f"Porsche manuel {i}", f"porsche workshop manual original {i}", category="Doc auto")
    db.add_search(conn, "Akira", "akira glenat", category="Manga")
    out = handle_command(conn, "/wishlist")
    assert "81 recherches" in out and "Doc auto : 80" in out and len(out) < 4096
    assert "Akira" in handle_command(conn, "/wishlist manga")
    out = handle_command(conn, "/wishlist auto")
    assert "Porsche manuel 0" in out and len(out) < 4096


def test_migration_adds_frequency_columns(tmp_path):
    import sqlite3
    p = tmp_path / "old.db"
    old = sqlite3.connect(p)
    old.execute("CREATE TABLE searches (id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE, query TEXT NOT NULL,"
                " mode TEXT NOT NULL DEFAULT 'opportunity', category TEXT NOT NULL DEFAULT 'Livre', max_price REAL,"
                " marketplaces TEXT NOT NULL DEFAULT '[\"EBAY_FR\"]', ebay_category_ids TEXT NOT NULL DEFAULT '267',"
                " active INTEGER NOT NULL DEFAULT 1, origin TEXT NOT NULL DEFAULT 'yaml',"
                " created_at TEXT NOT NULL, updated_at TEXT NOT NULL)")
    old.commit()
    old.close()
    conn = db.connect(p)
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(searches)")}
    assert {"every_hours", "last_run"} <= cols
