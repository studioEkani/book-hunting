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
