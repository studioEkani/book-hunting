from bookhunting import db, fast, isbnbase, pricegap

# Forme d'une réponse SRU de la BnF en Dublin Core (recordSchema=dublincore)
BNF_XML = """<?xml version="1.0" encoding="UTF-8"?>
<srw:searchRetrieveResponse xmlns:srw="http://www.loc.gov/zing/srw/">
<srw:version>1.2</srw:version><srw:numberOfRecords>2</srw:numberOfRecords>
<srw:records>
<srw:record><srw:recordData>
<oai_dc:dc xmlns:oai_dc="http://www.openarchives.org/OAI/2.0/oai_dc/" xmlns:dc="http://purl.org/dc/elements/1.1/">
<dc:identifier>https://catalogue.bnf.fr/ark:/12148/cb41235167k</dc:identifier>
<dc:title>2666 / Roberto Bolaño ; traduit de l'espagnol (Chili) par Robert Amutio</dc:title>
<dc:creator>Bolaño, Roberto (1953-2003). Auteur du texte</dc:creator>
<dc:contributor>Amutio, Robert (1952-....). Traducteur</dc:contributor>
<dc:publisher>C. Bourgois (Paris)</dc:publisher>
<dc:date>2008</dc:date>
<dc:identifier>ISBN 978-2-267-01966-7</dc:identifier>
</oai_dc:dc></srw:recordData></srw:record>
<srw:record><srw:recordData>
<oai_dc:dc xmlns:oai_dc="http://www.openarchives.org/OAI/2.0/oai_dc/" xmlns:dc="http://purl.org/dc/elements/1.1/">
<dc:title>2666 [Texte imprimé] / Roberto Bolaño</dc:title>
<dc:creator>Bolaño, Roberto (1953-2003). Auteur du texte</dc:creator>
<dc:publisher>C. Bourgois (Paris)</dc:publisher>
<dc:date>DL 2011</dc:date>
<dc:identifier>ISBN 2-267-01966-3 (br.)</dc:identifier>
</oai_dc:dc></srw:recordData></srw:record>
</srw:records></srw:searchRetrieveResponse>""".encode()


class FakeResp:
    def __init__(self, content=b"", data=None, status=200):
        self.content, self._data, self.status_code = content, data, status

    def raise_for_status(self):
        pass

    def json(self):
        return self._data


class FakeHttp:
    def __init__(self, resp):
        self.resp, self.calls = resp, []

    def get(self, url, params=None, timeout=None):
        self.calls.append(params)
        return self.resp


def test_parse_bnf_dublin_core():
    recs = isbnbase.parse_bnf(BNF_XML)
    assert recs[0]["title"] == "2666" and recs[0]["authors"] == ["Roberto Bolaño"]
    assert recs[0]["publisher"] == "C. Bourgois" and recs[0]["year"] == 2008
    assert recs[0]["isbns"] == {"9782267019667"}
    assert recs[1]["title"] == "2666" and recs[1]["year"] == 2011
    assert recs[1]["isbns"] == {"9782267019667"}           # ISBN-10 ramené en ISBN-13


def test_bnf_lookup_keeps_oldest_record_and_queries_both_isbn_forms():
    http = FakeHttp(FakeResp(BNF_XML))
    found = isbnbase.bnf_lookup(http, ["9782267019667"], pause=0)
    assert found["9782267019667"]["year"] == 2008
    assert "2267019663" in http.calls[0]["query"]


def test_bnf_person():
    assert isbnbase.bnf_person("Tolkien, J. R. R. (1892-1973). Auteur du texte")[0] == "J. R. R. Tolkien"
    assert isbnbase.bnf_person("Oda, Eiichirō (1975-....). Auteur du texte")[0] == "Eiichirō Oda"


def test_gbooks_requires_same_isbn():
    data = {"items": [{"volumeInfo": {"title": "Autre livre", "industryIdentifiers": [
        {"type": "ISBN_13", "identifier": "9782070360024"}]}},
        {"volumeInfo": {"title": "Kamui Den", "subtitle": "Tome 2", "authors": ["Sanpei Shirato"],
                        "publisher": "Kana", "publishedDate": "2011-03-04",
                        "industryIdentifiers": [{"type": "ISBN_13", "identifier": "9782505011002"}]}}]}
    n = isbnbase.parse_gbooks(data, "9782505011002")
    assert n["title"] == "Kamui Den : Tome 2" and n["year"] == 2011 and n["publisher"] == "Kana"
    assert isbnbase.parse_gbooks(data, "9782253004226") is None


def test_openlib():
    data = {"ISBN:9782505011002": {"title": "Kamui den", "authors": [{"name": "Sanpei Shirato"}],
                                    "publishers": [{"name": "Kana"}], "publish_date": "2011"}}
    assert isbnbase.parse_openlib(data)["9782505011002"]["authors"] == ["Sanpei Shirato"]


def test_merge_field_by_field_never_invents():
    row = {"Titre": "2666 roman", "Auteur": "R. Bolano", "Éditeur": None, "Année de parution": None}
    bnf = {"title": "2666", "authors": ["Roberto Bolaño"], "publisher": None, "year": 2008, "source": "BnF"}
    gb = {"title": "2666", "authors": [], "publisher": "Christian Bourgois", "year": 2008, "source": "Google Books"}
    out, prov = isbnbase.merge(row, [bnf, gb])
    assert out["Auteur"] == "Roberto Bolaño" and prov["Auteur"] == "BnF"
    assert out["Éditeur"] == "Christian Bourgois" and prov["Éditeur"] == "Google Books"
    out, prov = isbnbase.merge({"Titre": "X", "Auteur": None, "Éditeur": None, "Année de parution": None}, [])
    assert prov == {"Titre": "origine", "Auteur": "introuvable", "Éditeur": "introuvable",
                    "Année de parution": "introuvable"} and out["Auteur"] is None


def test_import_base_into_bot(tmp_path):
    csv_path = tmp_path / "isbn_base.csv"
    csv_path.write_text("Titre,Auteur,Éditeur,Année de parution,ISBN\n"
                        "2666,Roberto Bolaño,C. Bourgois,2008,9782267019667\n"
                        "Sans isbn,,,,\n", encoding="utf-8")
    conn = db.connect(tmp_path / "t.db")
    pricegap.ensure_schema(conn)
    res = isbnbase.import_base(conn, csv_path)
    assert res == {"refs_new": 1, "refs_updated": 0, "watches_new": 1, "skipped": 1}
    ref = conn.execute("SELECT * FROM book_refs WHERE isbn='9782267019667'").fetchone()
    assert ref["signal"] == "base_aline" and ref["year"] == 2008
    assert conn.execute("SELECT COUNT(*) FROM price_watches WHERE key='isbn:9782267019667'").fetchone()[0] == 1
    assert isbnbase.import_base(conn, csv_path)["refs_new"] == 0      # même fichier : rien à refaire
    # jamais de rapprochement par titre pour cette base (règle « même ISBN uniquement »)
    assert fast.RefTitles(conn).match("2666 Roberto Bolaño poche", "Bolaño") is None


def test_bnf_person_without_dates():
    assert isbnbase.bnf_person("Rükl, Antonín. Fonction indéterminée") == ("Antonín Rükl", "Fonction indéterminée")
    assert isbnbase.bnf_person("Musée du Louvre. Auteur du texte")[0] == "Musée du Louvre"


def test_open_library_never_overwrites_a_different_value():
    ol = {"title": "X", "authors": ["Goodey"], "publisher": "Edisud", "year": 1999, "source": "Open Library"}
    out, prov = isbnbase.merge({"Titre": "X", "Auteur": "Diana Gibbs", "Éditeur": None,
                                "Année de parution": None}, [ol])
    assert out["Auteur"] == "Diana Gibbs" and prov["Auteur"] == "origine"
    assert out["Éditeur"] == "Edisud" and prov["Éditeur"] == "Open Library"


def test_publisher_original_kept_when_bnf_abbreviates():
    bnf = {"title": "X", "authors": [], "publisher": "A. Michel", "year": 1990, "source": "BnF"}
    out, prov = isbnbase.merge({"Titre": "X", "Auteur": None, "Éditeur": "Albin Michel",
                                "Année de parution": None}, [bnf])
    assert out["Éditeur"] == "Albin Michel" and prov["Éditeur"] == "BnF"
