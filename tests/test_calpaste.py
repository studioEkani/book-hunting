from pathlib import Path

from bookhunting import calpaste, db
from bookhunting.commands import handle_command

FIX = Path(__file__).parent / "fixtures" / "cal_paste_bd_perles.txt"


def test_parse_paste_reads_all_50_books():
    name, refs = calpaste.parse_paste(FIX.read_text(encoding="utf-8"))
    assert name == "BD, Mangas, Comics"
    assert len(refs) == 50 and [r["rank"] for r in refs] == list(range(1, 51))
    first = refs[0]
    assert first["title"] == "Battle Royale - Perfect Edition - Tome 2"
    assert (first["publisher"], first["year"], first["publisher_price"], first["demand_count"]) == ("Soleil", 2010, 25.0, 6)
    op = refs[30]
    assert op["demand_count"] == 1830 and op["author"] == "Eiichiro Oda" and op["category"] == "Manga"
    assert refs[8]["title"] == "Blacksad - Intégrale"            # titre répété dédoublonné
    assert refs[11]["pages"] == 1186
    assert refs[25]["author"] is None                            # pas d'auteur dans la fiche : rien d'inventé
    assert refs[39]["demand_count"] is None and refs[40]["title"] == "Blue"   # compteur absent sur la fiche 40
    assert refs[40]["query"] == "Blue Nananan"                   # titre trop court : nom d'auteur ajouté
    assert refs[49]["demand_count"] == 6                         # le pied de page n'est pas lu comme un livre


def test_telegram_paste_import_and_dedup():
    conn = db.connect(":memory:")
    text = FIX.read_text(encoding="utf-8")
    assert calpaste.looks_like_cal_paste(text)
    assert not calpaste.looks_like_cal_paste("Akira tome 1 80€\nTintin 12")
    reply = calpaste.handle_paste(conn, text)
    assert "50 livre(s) lus" in reply and "50 ajouté(s)" in reply and "1830" in reply
    assert conn.execute("SELECT COUNT(*) FROM searches WHERE mode='wishlist'").fetchone()[0] == 50
    again = calpaste.handle_paste(conn, text)
    assert "0 nouveau(x)" in again and "50 déjà connu(s)" in again
    assert conn.execute("SELECT COUNT(*) FROM cal_wanted").fetchone()[0] == 50
    assert "50 livres recherchés" in handle_command(conn, "/base")


def test_split_paste_still_reads_books():
    # Telegram coupe les longs messages en plusieurs morceaux
    text = FIX.read_text(encoding="utf-8")
    cut = text.index("\n26\nLa grande aventure")
    _, a = calpaste.parse_paste(text[:cut])
    _, b = calpaste.parse_paste(text[cut:])
    assert len(a) + len(b) == 50


def test_seed_imported_once():
    conn = db.connect(":memory:")
    assert calpaste.import_seeds(conn) >= 50
    assert calpaste.import_seeds(conn) == 0
    row = conn.execute("SELECT * FROM cal_wanted WHERE title LIKE 'Gaston%'").fetchone()
    assert row["source"] == "Chasse aux Livres" and row["first_seen"] == "2026-12-08T21:21:53Z"
