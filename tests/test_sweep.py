from bookhunting import db, pricegap, sweep


class FakeEbay:
    def __init__(self, by_mkt):
        self.by_mkt, self.calls = by_mkt, 0

    def search(self, q, mkt, **kw):
        self.calls += 1
        return self.by_mkt.get(mkt, {}).get(kw["gtin"], [])


def item(iid, price, opt="FIXED_PRICE"):
    return {"external_id": iid, "title": "t", "url": f"https://ebay/{iid}", "price": price, "shipping": 0,
            "currency": "EUR", "buying_option": opt}


ISBN = "9782070360024"


def test_collect_ebay_dedupes_across_countries_and_respects_budget():
    eb = FakeEbay({"EBAY_FR": {ISBN: [item("a", 10), item("b", 50, "AUCTION")]},
                   "EBAY_BE": {ISBN: [item("a", 10), item("c", 60)]}})
    offers, queried = sweep.collect_ebay(eb, [ISBN], budget=2, marketplaces=["EBAY_FR", "EBAY_BE", "EBAY_DE"])
    assert [o["offer_id"] for o in offers[ISBN]] == ["a", "c"]       # « a » une seule fois, enchère exclue
    assert queried[ISBN] == ["EBAY_FR", "EBAY_BE"] and eb.calls == 2  # budget atteint : pas de DE


def test_active_offers_counts_same_ebay_item_once():
    conn = db.connect(":memory:")
    wid, _ = pricegap.add_watch(conn, ISBN)
    o = {"offer_id": "v1|1|0", "total_eur": 10, "kind": "affiche", "title": "t", "url": "u"}
    pricegap.save_offers(conn, wid, [{**o, "source": "ebay:EBAY_FR"}, {**o, "source": "ebay:EBAY_DE"}])
    assert len(pricegap.active_offers(conn, wid)) == 1


def test_apply_alerts_only_real_opportunity(tmp_path):
    conn = db.connect(":memory:")
    data = {"refs": {ISBN: {"title": "L'Étranger", "author": "Camus"}, "9782070368228": {"title": "X"}},
            "checked": {ISBN: ["ebay:EBAY_FR", "ammareal"], "9782070368228": ["ebay:EBAY_FR"]},
            "offers": {ISBN: [{"source": "ammareal", "offer_id": "1", "price": 12, "currency": "EUR", "url": "https://a"},
                              {"source": "ebay:EBAY_FR", "offer_id": "2", "price": 60, "currency": "EUR", "url": "https://e2"},
                              {"source": "ebay:EBAY_FR", "offer_id": "3", "price": 70, "currency": "EUR", "url": "https://e3"},
                              {"source": "ebay:EBAY_FR", "offer_id": "4", "price": 65, "currency": "EUR", "url": "https://e4"}],
                       "9782070368228": [{"source": "ebay:EBAY_FR", "offer_id": "5", "price": 5, "currency": "EUR",
                                          "url": "https://e5"}]}}
    sent = []

    class TG:
        def send_alert(self, chat, text, img, buttons):
            sent.append(text)
            return {"message_id": 1}

    st = sweep.apply(conn, data, TG(), "42", report=tmp_path / "r.csv")
    assert st["alerts"] == 1 and "Ammareal" in sent[0]
    assert (tmp_path / "r.csv").read_text(encoding="utf-8-sig").splitlines()[1].startswith(ISBN)
    st = sweep.apply(conn, data, TG(), "42")                            # dédoublonnage
    assert st["alerts"] == 0


def test_title_words():
    assert sweep.title_words("Les Fleurs du mal : poèmes") == {"fleurs", "mal"}


def test_due_watches_skips_title_searches():
    conn = db.connect(":memory:")
    pricegap.add_watch(conn, "akira glenat tome 1")
    wid, _ = pricegap.add_watch(conn, ISBN)
    assert [w["id"] for w in pricegap.due_watches(conn)] == [wid]


def test_check_on_one_country_keeps_other_countries_offers():
    conn = db.connect(":memory:")
    wid, _ = pricegap.add_watch(conn, ISBN)
    o = {"total_eur": 10, "kind": "affiche", "title": "t", "url": "u"}
    pricegap.save_offers(conn, wid, [{**o, "source": "ebay:EBAY_IT", "offer_id": "it1"}])
    pricegap.save_offers(conn, wid, [{**o, "source": "ebay:EBAY_FR", "offer_id": "fr1"}], queried=("ebay:EBAY_FR",))
    assert {x["offer_id"] for x in pricegap.active_offers(conn, wid)} == {"it1", "fr1"}


def test_isbn_without_offers_checked_less_often():
    conn = db.connect(":memory:")
    a, _ = pricegap.add_watch(conn, ISBN)
    b, _ = pricegap.add_watch(conn, "9782070368228")
    pricegap.save_offers(conn, a, [{"source": "ebay:EBAY_FR", "offer_id": "1", "total_eur": 9, "kind": "affiche"}])
    from datetime import datetime, timedelta, timezone
    day_ago = (datetime.now(timezone.utc) - timedelta(hours=30)).strftime("%Y-%m-%dT%H:%M:%SZ")
    conn.execute("UPDATE price_watches SET last_checked=?", (day_ago,))
    assert [w["id"] for w in pricegap.due_watches(conn)] == [a]
