from bookhunting import db, pricegap
from bookhunting.commands import handle_callback, handle_command


def offer(src, oid, total, kind="affiche"):
    return {"source": src, "offer_id": oid, "total_eur": total, "kind": kind, "title": "x", "url": f"https://e/{oid}"}


def test_isbn_normalization():
    assert pricegap.normalize_isbn("2-07-036002-4") == "9782070360024"
    assert pricegap.normalize_isbn("978-2-07-036002-4") == "9782070360024"
    assert pricegap.normalize_isbn("9782070360025") is None          # mauvaise clé
    assert pricegap.find_isbn("Camus L'étranger ISBN 2070360024 Folio") == "9782070360024"


def test_gap_needs_three_offers():
    g = pricegap.compute_gap([offer("a", 1, 8), offer("b", 2, 100)])
    assert g.priority is None and g.gap_eur is None


def test_gap_detects_cheap_copy():
    offers = [offer("ammareal", 1, 8), offer("ebay:EBAY_FR", 2, 100), offer("ebay:EBAY_DE", 3, 140),
              offer("ebay:EBAY_BE", 4, 180), offer("googlebooks", "n", 19, kind="neuf")]
    g = pricegap.compute_gap(offers)
    assert g.cheapest["source"] == "ammareal"
    assert g.reference == 140 and g.gap_eur == 132 and g.priority == "P1"
    assert g.new_price == 19        # info seulement, pas dans la médiane


def test_small_gap_no_alert():
    g = pricegap.compute_gap([offer("a", 1, 18), offer("b", 2, 20), offer("c", 3, 21)])
    assert g.priority is None


def test_alert_dedup():
    conn = db.connect(":memory:")
    wid, _ = pricegap.add_watch(conn, "9782070360024")
    offers = [offer("x", 1, 8), offer("y", 2, 100), offer("z", 3, 120), offer("w", 4, 110)]
    pricegap.save_offers(conn, wid, offers, deactivate_missing=False)
    g = pricegap.compute_gap(pricegap.active_offers(conn, wid))
    assert pricegap.should_alert(conn, wid, g)
    gid = pricegap.record_gap(conn, wid, g)
    conn.execute("UPDATE price_gaps SET alerted=1 WHERE id=?", (gid,))
    g2 = pricegap.compute_gap(pricegap.active_offers(conn, wid))
    assert not pricegap.should_alert(conn, wid, g2)       # même offre, même prix : pas de 2e alerte


def test_ebay_offers_disappear_but_shop_offers_stay():
    conn = db.connect(":memory:")
    wid, _ = pricegap.add_watch(conn, "9782070360024")
    pricegap.save_offers(conn, wid, [offer("ammareal", "a", 8)], deactivate_missing=False)
    pricegap.save_offers(conn, wid, [offer("ebay:EBAY_FR", "e1", 90)])
    pricegap.save_offers(conn, wid, [])                    # eBay ne renvoie plus rien
    active = {o["source"] for o in pricegap.active_offers(conn, wid)}
    assert active == {"ammareal"}


class FakeEbay:
    def __init__(self, items):
        self.items = items

    def search(self, query, mkt, **kw):
        return self.items.get(mkt, [])


def ebay_item(i, price, ship=0.0, cur="EUR", title="L'étranger Camus"):
    return {"external_id": f"v1|{i}", "title": title, "price": price, "shipping": ship, "currency": cur,
            "url": f"https://ebay/{i}", "condition": "Occasion", "buying_option": "FIXED_PRICE"}


def test_full_run_writes_gap_and_prints_alert(capsys):
    conn = db.connect(":memory:")
    db.set_setting(conn, "fx_rates", '{"date": "%s", "rates": {"EUR": 1.0, "GBP": 0.85}}'
                   % db.now()[:10])
    pricegap.add_watch(conn, "9782070360024", label="L'étranger")
    ebay = FakeEbay({"EBAY_FR": [ebay_item(1, 5, 3), ebay_item(2, 90, 5), ebay_item(3, 120, 0),
                                 ebay_item(9, 2, 0, title="L'étranger Camus fac-similé")],
                     "EBAY_DE": [ebay_item(4, 110, 10)]})
    stats = pricegap.run(conn, ebay, marketplaces=["EBAY_FR", "EBAY_DE"], gbooks_key="", http=None)
    assert stats["watches_checked"] == 1 and stats["gaps_found"] == 1
    gap = conn.execute("SELECT * FROM price_gaps").fetchone()
    assert gap["cheapest_total"] == 8 and gap["reference_value"] == 120 and gap["priority"] == "P1"
    assert "8 € sur" in (o := capsys.readouterr().out) and "vaut ~120 €" in o


def test_gap_commands():
    conn = db.connect(":memory:")
    assert "Ajouté" in handle_command(conn, "/suivre 978-2-07-036002-4 | 50")
    assert "Déjà suivi" in handle_command(conn, "/suivre 2070360024")
    assert "livres surveillés" in handle_command(conn, "/suivis")
    assert "ajouté" in handle_command(conn, "/offre E1 45 chasse-aux-livres https://cal.fr/x")
    assert "45.00 €" in handle_command(conn, "/ecart 1")
    assert "n'est plus comparé" in handle_command(conn, "/nesuivre 1")
    assert "plus comparé" in handle_callback(conn, "unwatch:1")


def test_isbn_only_and_dispersion_rules():
    # 2 comparables seulement et 400 fois plus chers : pas d'alerte (autre édition)
    assert pricegap.compute_gap([offer("a", 1, 2.4), offer("b", 2, 1000), offer("c", 3, 1050)]).priority is None
    # même titre, éditions mélangées (poches à 2-10 € et une EO à 1 000 €) : dispersé -> pas d'alerte
    g = pricegap.compute_gap([offer("a", 1, 2.4), offer("b", 2, 3), offer("c", 3, 1000), offer("d", 4, 1027)])
    assert g.priority is None and any("dispersés" in r for r in g.reasons)


def test_two_comparables_alert_with_warning():
    g = pricegap.compute_gap([offer("a", 1, 7), offer("b", 2, 35), offer("c", 3, 37)])
    assert g.priority == "P2" and g.reference == 36
    text = pricegap.format_gap_alert({"label": "x", "isbn": "9782070360024"}, g)
    assert "seulement 2 prix comparables" in text
    g3 = pricegap.compute_gap([offer("a", 1, 7), offer("b", 2, 35), offer("c", 3, 36), offer("d", 4, 37)])
    assert "comparables" not in pricegap.format_gap_alert({"label": "x", "isbn": "9782070360024"}, g3)


def test_net_margin_rule_decides_alone():
    # 2 comparables : jamais « opportunité forte »
    assert pricegap.compute_gap([offer("a", 1, 40), offer("b", 2, 150), offer("c", 3, 160)]).priority == "P2"
    # 45 € pour une valeur de 69 € : marge nette 30 %, écart brut 35 % (ancien seuil caché : 40 %)
    assert pricegap.compute_gap([offer("a", 1, 45), offer("b", 2, 60), offer("c", 3, 78)]).priority == "P2"
    # sous 30 % de marge nette : toujours pas d'alerte
    assert pricegap.compute_gap([offer("a", 1, 48), offer("b", 2, 60), offer("c", 3, 78)]).priority is None


def test_old_default_gap_threshold_is_migrated(tmp_path):
    conn = db.connect(tmp_path / "b.db")
    base, _ = pricegap.add_watch(conn, "9782070360024", 40, origin="base-isbn")
    mine, _ = pricegap.add_watch(conn, "9782723428262", 40)              # choisi par Aline avec /suivre
    disc, _ = pricegap.add_watch(conn, "9782020965415", 50, origin="decouverte")
    conn.execute("DELETE FROM settings WHERE key='gap_pct_30'")
    conn.commit()
    conn = db.connect(tmp_path / "b.db")
    pct = dict(conn.execute("SELECT id, min_gap_pct FROM price_watches").fetchall())
    assert (pct[base], pct[mine], pct[disc]) == (30, 40, 50)


def test_telegram_network_cut_is_a_telegram_error():
    import pytest
    import requests
    from bookhunting.telegram import Telegram, TelegramError

    class Cut:
        def post(self, url, **kw):
            raise requests.ConnectionError("reset " + url)
    with pytest.raises(TelegramError) as e:
        Telegram("SECRET", Cut()).get_updates()
    assert "SECRET" not in str(e.value)
