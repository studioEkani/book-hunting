from email.message import EmailMessage

from bookhunting import db, fast, intel, pricegap
from bookhunting.sources import mailalerts, momox

# E-mail d'alerte au format Leboncoin (liens passés par un traceur, prix à côté du lien)
LBC_HTML = """<html><head><style>.x{color:red}</style></head><body>
<table><tr><td><a href="https://www.leboncoin.fr/"><img src="https://img/logo.png" alt="leboncoin"></a></td></tr>
<tr><td>Nouvelles annonces pour votre recherche « céline »</td></tr>
<tr><td><a href="https://click.leboncoin.fr/track?u=https%3A%2F%2Fwww.leboncoin.fr%2Fad%2Flivres%2F2876543210%3Futm%3Dmail">
<img src="https://img.leboncoin.fr/api/v1/lbcpb1/images/aa.jpg?rule=ad-thumb"></a></td>
<td><a href="https://click.leboncoin.fr/track?u=https%3A%2F%2Fwww.leboncoin.fr%2Fad%2Flivres%2F2876543210%3Futm%3Dmail">
Voyage au bout de la nuit Céline Denoël 1932</a><br>15&nbsp;€<br>Bordeaux 33000</td></tr>
<tr><td><a href="https://www.leboncoin.fr/ad/livres/2876549999"><img src="https://img.leboncoin.fr/b.jpg"></a></td>
<td><a href="https://www.leboncoin.fr/ad/livres/2876549999">Lot de 30 livres de poche</a> 1 200 €</td></tr>
<tr><td><a href="https://www.leboncoin.fr/mes-recherches">Voir toutes les annonces</a></td></tr>
</table></body></html>"""

CAL_HTML = """<html><body><p>Bonne nouvelle ! Un livre de votre liste est disponible :</p>
<a href="https://www.chasse-aux-livres.fr/prix/2505011001/kamui-den-tome-2-sanpei-shirato?ean=9782505011002">
Kamui Den - Tome 2</a><p>à partir de 12,50 € (Rakuten) · 18,00 € (Amazon)</p>
<a href="https://www.chasse-aux-livres.fr/alertes">Gérer mes alertes</a></body></html>"""


def mail(html, sender, subject="Nouvelles annonces"):
    m = EmailMessage()
    m["From"], m["Subject"] = sender, subject
    m.set_content("version texte")
    m.add_alternative(html, subtype="html")
    return m


class FakeBox:
    def __init__(self, msgs):
        self.msgs, self.read = msgs, []

    def __enter__(self):
        return self

    def __exit__(self, *a):
        pass

    def unread(self):
        yield from enumerate(self.msgs)

    def mark_read(self, num):
        self.read.append(num)


def test_parse_leboncoin_email():
    ads = mailalerts.parse_leboncoin(LBC_HTML)
    assert [a["offer_id"] for a in ads] == ["2876543210", "2876549999"]
    a = ads[0]
    assert a["title"] == "Voyage au bout de la nuit Céline Denoël 1932" and a["price"] == 15.0
    assert a["url"] == "https://www.leboncoin.fr/ad/livres/2876543210"
    assert a["image_url"].startswith("https://img.leboncoin.fr/")
    assert ads[1]["price"] == 1200.0


def test_parse_cal_email():
    books = mailalerts.parse_chasseauxlivres(CAL_HTML)
    assert len(books) == 1
    b = books[0]
    assert b["isbn"] == "9782505011002" and b["title"] == "Kamui Den - Tome 2"
    assert b["prices"] == [12.5, 18.0] and b["price"] == 12.5


def test_classify_and_forwarded_mail():
    assert mailalerts.classify(mail(LBC_HTML, "leboncoin <noreply@leboncoin.fr>")) == "leboncoin"
    assert mailalerts.classify(mail(LBC_HTML, "Aline <moi@gmail.com>", "Fwd: alerte")) == "leboncoin"
    assert mailalerts.classify(mail(CAL_HTML, "Chasse aux Livres <alertes@chasse-aux-livres.fr>")) == \
        "chasse-aux-livres"
    assert mailalerts.classify(mail("<p>Newsletter</p>", "promo@shop.fr")) is None


def test_momox_title_split():
    assert momox.split_title("Le château de ma mère de Pagnol, Marcel") == ("Le château de ma mère", "Marcel Pagnol")
    assert momox.split_title("Akira 1") == ("Akira 1", None)
    assert momox.parse_listing_title("Dans les sables du Taklamakan de Sven Hedin | Livre | état très bon") == \
        ("Dans les sables du Taklamakan", "Sven Hedin", "état très bon")
    assert momox.parse_listing_title("Un jardin fruitier pour demain: Adapter son verger au... | Livre | état bon")[0] \
        == "Un jardin fruitier pour demain: Adapter son verger"


def market_db():
    conn = db.connect(":memory:")
    conn.execute("INSERT INTO market_refs(source, url, title, author, year, price, currency, price_eur, site,"
                 " keywords, seen_at) VALUES('vialibri','https://v/1','Voyage au bout de la nuit','Louis-Ferdinand"
                 " Céline',1932,450,'EUR',450,'Librairie X',?,?)",
                 (" ".join(sorted(intel.keywords("Voyage au bout de la nuit") | intel.keywords("Céline"))), db.now()))
    conn.commit()
    return conn


def test_leboncoin_mail_to_alert(capsys):
    conn = market_db()
    box = FakeBox([mail(LBC_HTML, "leboncoin <noreply@leboncoin.fr>")])
    stats = fast.run(conn, mailbox=box)
    out = capsys.readouterr().out
    assert stats["alerts"] == 1 and box.read == [0]
    assert "Voyage au bout de la nuit" in out and "15 € sur" in out and "vaut ~450 €" in out
    assert "Leboncoin" in out
    assert conn.execute("SELECT parsed FROM mail_samples").fetchone()[0] == 2
    # même e-mail relu : pas de deuxième alerte
    assert fast.run(conn, mailbox=FakeBox([mail(LBC_HTML, "noreply@leboncoin.fr")]))["alerts"] == 0


def test_dry_run_leaves_mail_unread():
    box = FakeBox([mail(LBC_HTML, "noreply@leboncoin.fr")])
    fast.run(market_db(), mailbox=box, dry_run=True)
    assert box.read == []


def test_cal_mail_feeds_reference_prices():
    conn = db.connect(":memory:")
    fast.run(conn, mailbox=FakeBox([mail(CAL_HTML, "alertes@chasse-aux-livres.fr")]))
    ref = intel.ref_for(conn, "9782505011002")
    assert ref["title"] == "Kamui Den - Tome 2" and ref["source_url"].startswith("https://www.chasse-aux-livres.fr")
    wid = conn.execute("SELECT id FROM price_watches WHERE key='isbn:9782505011002'").fetchone()[0]
    assert [o["total_eur"] for o in pricegap.active_offers(conn, wid)] == [12.5]


class FakeEbay:
    def __init__(self, items):
        self.items, self.calls = items, []

    def search(self, q, mkt, cat, **kw):
        self.calls.append(kw)
        return self.items if kw.get("offset", 0) == 0 else []


def test_momox_title_match_with_cal_prices(capsys):
    conn = db.connect(":memory:")
    intel.upsert_ref(conn, {"isbn": "9782505011002", "title": "Kamui Den - Tome 2", "author": "Sanpei SHIRATO"},
                     "recherche")
    pricegap.cal_price(conn, "9782505011002 80")
    pricegap.cal_price(conn, "https://www.chasse-aux-livres.fr/prix/2505011001/kamui 95")
    item = {"external_id": "v1|1", "title": "Kamui Den 2 de Shirato, Sanpei", "price": 6.9, "shipping": 0.0,
            "url": "https://www.ebay.fr/itm/1", "image_url": None, "condition": "Bon état",
            "seller": "momox", "listed_at": "2026-12-08T10:00:00.000Z"}
    ebay = FakeEbay([item])
    stats = fast.run(conn, ebay=ebay)
    out = capsys.readouterr().out
    assert ebay.calls[0]["sellers"] == momox.SELLERS
    assert stats["alerts"] == 1 and "🟠" in out and "même édition ?" in out and "6,90 €" in out
    assert "~87,50 €" in out
    # passage suivant : curseur avancé, rien de neuf
    assert fast.run(conn, ebay=FakeEbay([item]))["alerts"] == 0


def test_cal_command_format():
    conn = db.connect(":memory:")
    assert "Format" in pricegap.cal_price(conn, "pas de prix")
    assert "85.00 €" in pricegap.cal_price(conn, "9782505011002 85")


def test_auto_schedule(monkeypatch, tmp_path):
    from bookhunting import main
    from bookhunting.config import Settings
    calls = []
    monkeypatch.setattr(main, "run", lambda s: calls.append("hunt"))
    monkeypatch.setattr(main, "run_fast", lambda s: calls.append("rapide"))
    monkeypatch.setattr(main, "run_intel", lambda s: calls.append("intel"))
    st = Settings(db_path=tmp_path / "b.db")
    main.run_auto(st)
    main.run_auto(st)
    assert calls == ["hunt", "intel", "rapide"]


def test_leboncoin_forwarded_by_outlook_with_safelinks():
    """Alerte Leboncoin transférée par une règle Outlook (Hotmail -> Gmail), liens réécrits."""
    safe = LBC_HTML.replace('href="https://www.leboncoin.fr/ad/livres/2876549999"',
                            'href="https://eur01.safelinks.protection.outlook.com/?url=https%3A%2F%2Fwww.leboncoin.fr'
                            '%2Fad%2Flivres%2F2876549999&amp;data=05%7C02"')
    fwd = ("<div>De : leboncoin &lt;noreply@leboncoin.fr&gt;<br>Envoyé : lundi 8 décembre 2026<br>"
           "Objet : Nouvelles annonces</div>" + safe)
    m = mail(fwd, "Aline <azn_ladylinoux@hotmail.fr>", "TR: Nouvelles annonces pour votre recherche")
    assert mailalerts.classify(m) == "leboncoin"
    ads = mailalerts.parse_leboncoin(mailalerts.html_of(m))
    assert [a["offer_id"] for a in ads] == ["2876543210", "2876549999"]
    assert ads[1]["url"] == "https://www.leboncoin.fr/ad/livres/2876549999"
