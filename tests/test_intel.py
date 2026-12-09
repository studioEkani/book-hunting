import json
from pathlib import Path

from bookhunting import db, intel, pricegap
from bookhunting.polite import SourceBlocked
from bookhunting.sources import chasseauxlivres as cal
from bookhunting.sources import shops

FIX = Path(__file__).parent / "fixtures"


def read(name):
    return (FIX / name).read_text(encoding="utf-8")


def test_parse_cal_list_real_page():
    refs = cal.parse_list(read("cal_list_mangas.html"), "/epuises-les-plus-recherches/bd-mangas-comics/mangas")
    assert len(refs) == 3
    r = refs[1]
    assert r["isbn"] == "9782505011002" and r["title"] == "Kamui Den - Tome 2"
    assert r["author"] == "Sanpei SHIRATO" and r["publisher"] == "KANA" and r["year"] == 2011
    assert r["rank"] == 2 and r["category"] == "Manga" and r["format"].startswith("Broché")


def test_parse_cal_book_real_page():
    d = cal.parse_book(read("cal_book.html"))
    assert d["isbn"] == "9782953050141" and d["author"] == "Florent GORGES"
    assert d["publisher"] == "Pix'n Love" and d["publisher_price"] == 19.0
    assert any("bnf.fr" in u for u in d["authority_links"])


def test_parse_shop_pages():
    a = shops.parse_product_jsonld(read("ammareal_product.html"), "ammareal")
    assert a["isbn"] == "9783203505961" and a["price"] == 14.63 and a["available"]
    s = shops.parse_product_jsonld(read("bouquinerie_product.html"), "bouquinerie-du-sart")
    assert s["isbn"] == "9799758212087" and s["price"] == 2.0 and s["condition"] == "Occasion"
    b = shops.parse_bourse_products(json.loads(read("bourse_products.json")))
    assert [o["price"] for o in b] == [6.27, 5.07]               # variantes épuisées à 99 € ignorées
    assert b[0]["isbn"] == "9782070648887"


def test_sitemaps():
    xml = ("<url><loc>https://www.bouquineriedusart.com/le-droit-au-pardon,ean-9782709667814.html</loc></url>"
           "<url><loc>https://www.ammareal.fr/livre/2124904-die-unternehmungen-des-herrn-hans</loc></url>")
    assert shops.parse_sart_sitemap(xml) == {
        "9782709667814": "https://www.bouquineriedusart.com/le-droit-au-pardon,ean-9782709667814.html"}
    assert shops.parse_ammareal_sitemap(xml)[0][:2] == (2124904, "die-unternehmungen-des-herrn-hans")


class FakeResp:
    def __init__(self, text):
        self.text = text

    def json(self):
        return json.loads(self.text)


class FakeClient:
    """Simule le client poli : URL -> contenu ; 'BLOCK' simule un captcha."""
    def __init__(self, pages):
        self.pages = pages
        self.requests = 0

    def time_left(self):
        return 999

    def get(self, url):
        self.requests += 1
        for key, val in self.pages.items():
            if key in url:
                if val == "BLOCK":
                    raise SourceBlocked("captcha")
                return FakeResp(val)
        return FakeResp('{"products": []}' if "products.json" in url else "<html></html>")


def kb_with_kamui(conn):
    refs = cal.parse_list(read("cal_list_mangas.html"), "/epuises-les-plus-recherches/bd-mangas-comics/mangas")
    for r in refs:
        intel.upsert_ref(conn, r, "recherche")


def test_knowledge_base_and_watches():
    conn = db.connect(":memory:")
    client = FakeClient({"/epuises-les-plus-recherches/bd-mangas-comics/mangas": read("cal_list_mangas.html"),
                         "/prix/": read("cal_book.html")})
    stats = {"refs_seen": 0, "refs_new": 0, "errors": []}
    intel.LISTS_PER_RUN, old = len(cal.RARE_LISTS) + len(cal.DEAL_LISTS), intel.LISTS_PER_RUN
    try:
        intel.refresh_knowledge_base(conn, client, stats)
    finally:
        intel.LISTS_PER_RUN = old
    assert stats["refs_new"] == 3
    assert conn.execute("SELECT COUNT(*) FROM price_watches WHERE origin='chasse-aux-livres'").fetchone()[0] == 3
    row = intel.source_get(conn, "chasse-aux-livres")
    assert row["status"] == "ok" and row["refs_total"] == 3


def test_captcha_stops_source_for_24h():
    conn = db.connect(":memory:")
    stats = {"refs_seen": 0, "refs_new": 0, "errors": []}
    intel.refresh_knowledge_base(conn, FakeClient({"chasse-aux-livres": "BLOCK"}), stats)
    assert intel.source_get(conn, "chasse-aux-livres")["status"] == "bloque"
    assert not intel.source_available(conn, "chasse-aux-livres")
    assert stats["errors"]


def test_bourse_new_stock_matches_reference_and_alerts(capsys):
    conn = db.connect(":memory:")
    kb_with_kamui(conn)
    payload = {"products": [{"id": 7, "title": "Kamui Den 2", "handle": "9782505011002", "vendor": "Shirato",
                             "published_at": "2026-12-08T10:00:00+01:00",
                             "variants": [{"title": "Bon", "sku": "AV-9782505011002", "price": "7.50",
                                           "available": True}], "images": []}]}
    client = FakeClient({"products.json?limit=250&page=1": json.dumps(payload)})
    stats = {"offers_seen": 0, "ref_hits": 0, "alerts": 0, "errors": []}
    found = []
    intel.scan_bourse(conn, client, stats, found)
    assert stats["ref_hits"] == 1 and len(found) == 1 and found[0]["priority"] == "P3"
    intel.send_alerts(conn, found, None, None, stats)
    out = capsys.readouterr().out
    assert out == ""            # titre recherché mais aucune valeur documentée : pas d'alerte
    # 2e passage : même offre, pas de nouvelle alerte
    found2 = []
    intel.scan_bourse(conn, FakeClient({"products.json?limit=250&page=1": json.dumps(payload)}), stats, found2)
    intel.send_alerts(conn, found2, None, None, stats)
    assert stats["alerts"] == 0


def test_measured_gap_gives_p1():
    conn = db.connect(":memory:")
    kb_with_kamui(conn)
    wid, _ = pricegap.add_watch(conn, "9782505011002")
    pricegap.save_offers(conn, wid, [
        {"source": "ebay:EBAY_FR", "offer_id": i, "total_eur": p, "kind": "affiche", "title": "Kamui"}
        for i, p in ((1, 95), (2, 120), (3, 160))])
    o = {"source": "ammareal", "offer_id": "9782505011002", "isbn": "9782505011002", "title": "Kamui Den",
         "url": "https://www.ammareal.fr/livre/1-kamui-den", "price": 9.0, "available": True}
    a = intel.evaluate(conn, o, intel.ref_for(conn, "9782505011002"))
    assert a["kind"] == "ecart" and a["priority"] == "P1"
    text = intel.format_alert(a)
    assert "vaut ~120 €" in text and "Marge ≈ 93 €" in text and "Acheter" in text


def test_ammareal_slug_matching():
    conn = db.connect(":memory:")
    kb_with_kamui(conn)
    page = read("ammareal_product.html").replace("9783203505961", "9782505011002").replace("14.63", "6.0")
    xml_index = "<loc>https://www.ammareal.fr/sitemaps/3-sitemap-catalog-p70.xml</loc>"
    xml = ("<url><loc>https://www.ammareal.fr/livre/500-kamui-den-tome-2</loc></url>"
           "<url><loc>https://www.ammareal.fr/livre/501-un-livre-banal</loc></url>")
    client = FakeClient({"0-sitemap-index.xml": xml_index, "catalog-p70.xml": xml, "/livre/500-": page})
    stats = {"offers_seen": 0, "ref_hits": 0, "alerts": 0, "errors": []}
    found = []
    intel.scan_ammareal(conn, client, stats, found)
    assert stats["ref_hits"] == 1 and found and found[0]["offer"]["price"] == 6.0
    assert intel.cursor(conn, "ammareal") == 501


def test_login_wall_is_treated_as_blocked():
    conn = db.connect(":memory:")
    stats = {"refs_seen": 0, "refs_new": 0, "errors": []}
    login = "<html><head><title>Connexion - Chasse aux livres</title></head><body></body></html>"
    intel.refresh_knowledge_base(conn, FakeClient({"chasse-aux-livres": login}), stats)
    row = intel.source_get(conn, "chasse-aux-livres")
    assert row["status"] == "bloque" and "connect" in row["last_error"]


class FakeEbay:
    def __init__(self, items):
        self.items = items
        self.calls = 0

    def search(self, query, mkt, **kw):
        self.calls += 1
        return self.items.get(kw.get("gtin"), [])


def ebay_item(i, price):
    return {"external_id": f"v1|{i}", "title": "Le livre", "price": price, "shipping": 0.0, "currency": "EUR",
            "url": f"https://ebay/{i}", "condition": "Occasion", "buying_option": "FIXED_PRICE"}


def test_discovery_by_ebay_gap(capsys):
    conn = db.connect(":memory:")
    db.set_setting(conn, "fx_rates", '{"date": "%s", "rates": {"EUR": 1.0}}' % db.now()[:10])
    cheap = {"source": "bourse-aux-livres", "offer_id": "GD-9782070648887", "isbn": "9782070648887",
             "title": "Le concours de brochettes", "author": "Bisinski", "url": "https://labourseauxlivres.fr/x",
             "price": 6.27, "year": 2012, "tags": ["CAT_1_Enfants"], "available": True}
    banal = {**cheap, "offer_id": "AV-9780553409734", "isbn": "9780553409734", "title": "A Crack in Forever"}
    ebay = FakeEbay({"9782070648887": [ebay_item(1, 60), ebay_item(2, 75), ebay_item(3, 90)],
                     "9780553409734": [ebay_item(4, 5), ebay_item(5, 6)]})
    stats, found = {"errors": []}, []
    intel.discover_with_ebay(conn, ebay, [cheap, banal], stats, found)
    assert stats["ebay_checked"] == 2 and len(found) == 1
    a = found[0]
    assert a["priority"] == "P1" and a["gap"].reference == 75
    assert intel.ref_for(conn, "9782070648887")["signal"] == "ecart_ebay"     # la base s'enrichit
    text = intel.format_alert(a)
    assert "Marge ≈ 57,48 €" in text
    # le livre banal n'est plus recontrôlé, et rien n'est recherché deux fois
    assert conn.execute("SELECT active FROM price_watches WHERE key='isbn:9780553409734'").fetchone()[0] == 0
    intel.discover_with_ebay(conn, ebay, [cheap, banal], stats, [])
    assert ebay.calls == 2


def test_alerts_kept_when_chat_unknown():
    conn = db.connect(":memory:")
    a = {"kind": "decouverte", "priority": "P1", "offer": {"source": "ammareal", "offer_id": "1", "price": 5.0,
                                                           "url": "https://x", "title": "T"}, "ref": None}
    stats = {"errors": [], "alerts": 0}
    intel.send_alerts(conn, [a], object(), None, stats)
    assert stats["alerts"] == 0 and not conn.execute("SELECT 1 FROM intel_alerts").fetchone()


from bookhunting.sources import vialibri


def test_vialibri_parsing_and_filter():
    b = vialibri.parse_book(read("vialibri_book.html"))
    assert b["year"] == 1944 and b["price"] == 4000.0 and b["site"] == "eBay (FR)" and b["country"] == "BE"
    assert vialibri.interesting("https://www.vialibri.net/years/books/1/1944-tintin-le-crabe-aux-pinces-dor")
    assert not vialibri.interesting("https://www.vialibri.net/years/books/2/1976-frank-herbert-children-of-dune")
    assert not vialibri.interesting("https://www.vialibri.net/years/books/3/1975-dargaud-les-aventures-dasterix-lot-6")


def add_market(conn, title, author, year, price):
    conn.execute("INSERT INTO market_refs(source, url, title, author, year, price, currency, price_eur, site,"
                 " country, keywords, seen_at) VALUES('vialibri', ?, ?, ?, ?, ?, 'EUR', ?, 'AbeBooks', 'FR', ?, ?)",
                 (f"https://www.vialibri.net/years/books/{abs(hash(title))}/x", title, author, year, price, price,
                  " ".join(sorted(intel.keywords(title) | intel.keywords(author))), db.now()))


def test_market_match_and_alert(capsys):
    conn = db.connect(":memory:")
    add_market(conn, "Tintin le crabe aux pinces d'or de Hergé A22 De 1944 Dos Rouge", None, 1944, 4000)
    add_market(conn, "Les chants de Maldoror, édition originale, envoi signé", "Lautréamont", 1938, 350)
    idx = intel.MarketIndex(conn)
    assert idx.match("Le crabe aux pinces d'or", "Hergé", 1944)["year"] == 1944
    assert idx.match("Le crabe aux pinces d'or", "Hergé", 1985) is None        # autre édition
    assert idx.match("Les chants de Maldoror", "Isidore Ducasse") is None          # auteur différent
    assert idx.match("Le crabe", None) is None                                    # trop court
    o = {"source": "bourse-aux-livres", "offer_id": "GD-1", "isbn": None, "title": "Les chants de Maldoror",
         "author": "Lautréamont", "url": "https://labourseauxlivres.fr/products/1", "price": 6.0}
    a = intel.market_alert(o, idx.match(o["title"], o["author"]))
    assert a and a["priority"] == "P3"
    text = intel.format_alert(a)
    assert "vaut ~350 €" in text and "même édition ?" in text
    assert intel.market_alert({**o, "price": 150.0}, idx.match(o["title"], o["author"])) is None  # écart trop faible
    assert "Marge ≈ 292 €" in text


def test_budget_and_net_margin_rules():
    off = lambda i, t: {"source": f"s{i}", "offer_id": i, "total_eur": t, "kind": "affiche"}
    # livre à 30 € qui en vaut 150 : marge nette 97.50 € -> P1
    g = pricegap.compute_gap([off(1, 30), off(2, 140), off(3, 150), off(4, 160)])
    assert g.net_margin == 97.5 and g.priority == "P1"
    # marge 28 € sur 10 € d'achat = +282 % -> alerte (règle des 30 %)
    g = pricegap.compute_gap([off(1, 10), off(2, 40), off(3, 45), off(4, 50)])
    assert g.priority is not None
    # plancher 10 € : 5 € d'achat pour ~12 € de valeur -> 5,20 € de marge -> pas d'alerte
    g = pricegap.compute_gap([off(1, 5), off(2, 11), off(3, 12), off(4, 13)])
    assert g.priority is None
    # marge < 30 % : 60 € d'achat pour 90 € -> 16,50 € = 27 % -> pas d'alerte
    assert not pricegap.margin_ok(90, 60) and pricegap.margin_ok(100, 60)
    # au-dessus de 200 € d'achat -> jamais d'alerte, même avec une grosse marge
    g = pricegap.compute_gap([off(1, 250), off(2, 900), off(3, 1000), off(4, 1100)])
    assert g.priority is None and "budget" in " ".join(g.reasons)
