"""Base ISBN d'Aline : notices exactes (BnF → Google Books → Open Library) et import dans le bot.

Deux usages :
1. scripts/enrich_isbn.py complète le fichier Excel d'Aline à partir des ISBN
   (titre, auteur, éditeur, année de l'édition précise). Rien n'est inventé : un champ
   qu'aucune source ne donne reste vide, ou garde la valeur d'origine signalée « non confirmée ».
2. import_base() charge config/isbn_base.csv dans la base du bot :
   - table book_refs (signal « base_aline ») : les boutiques (Ammareal, Bouquinerie du Sart,
     La Bourse aux Livres) sont comparées à ces ISBN, uniquement par ISBN exact ;
   - un suivi de prix par ISBN (price_watches) : le comparateur eBay relève les offres du MÊME
     ISBN, qui documentent la valeur. Alerte seulement si marge ≥ 30 % (règles existantes).
"""
from __future__ import annotations

import csv
import hashlib
import logging
import re
import time
import unicodedata
import xml.etree.ElementTree as ET
from pathlib import Path

from . import db, pricegap

log = logging.getLogger(__name__)

BNF_SRU = "https://catalogue.bnf.fr/api/SRU"
GBOOKS = "https://www.googleapis.com/books/v1/volumes"
OPENLIB = "https://openlibrary.org/api/books"
UA = "BookHuntingBot/1.0 (+https://github.com/studioEkani/book-hunting ; enrichissement ISBN, usage personnel)"
BASE_CSV = Path(__file__).resolve().parent.parent / "config" / "isbn_base.csv"
SIGNAL = "base_aline"
COLUMNS = ["Titre", "Auteur", "Éditeur", "Année de parution", "ISBN"]


def isbn10(isbn13: str) -> str | None:
    if not isbn13 or not isbn13.startswith("978"):
        return None
    core = isbn13[3:12]
    total = sum((10 - i) * int(c) for i, c in enumerate(core))
    check = (11 - total % 11) % 11
    return core + ("X" if check == 10 else str(check))


def year_in(text) -> int | None:
    m = re.search(r"\b(1[5-9]\d\d|20\d\d)\b", str(text or ""))
    return int(m.group(1)) if m else None


def _clean(s: str | None) -> str | None:
    if s is None:
        return None
    s = re.sub(r"\s*\[(?:Texte imprimé|Texte|Image fixe|Document cartographique|Musique imprimée)[^\]]*\]", "", s)
    s = re.sub(r"\s+", " ", s).strip(" ;,/:")
    return s or None


# ---------- BnF (SRU, Dublin Core) ----------
ROLE_OK = re.compile(r"auteur|scénariste|dessinateur|illustrat|photographe|coloriste|artiste|peintre|"
                     r"responsable|graveur|compilateur|directeur de publication|éditeur scientifique", re.I)


ROLE_WORD = re.compile(r"(?i)(auteur|fonction|collabor|commissaire|interview|dialogu|chant|traduc|illustr|préfac|"
                       r"postfac|photograph|dessin|scénar|color|direct|éditeur|compil|rédact|organis|adapt|"
                       r"narrat|music|compos|artiste|peintre|graveur|respons)")
NOT_AUTHOR = re.compile(r"(?i)^(traduc|préfac|postfac)")


def bnf_person(creator: str) -> tuple[str, str]:
    """« Bolaño, Roberto (1953-2003). Auteur du texte » → (« Roberto Bolaño », « Auteur du texte »)."""
    s = creator.strip()
    role = ""
    if ")" in s and "(" in s:
        role = s[s.rfind(")") + 1:].strip(" .")
        s = s[:s.rfind("(")].strip()
    elif ". " in s:
        head, tail = s.rsplit(". ", 1)
        if "," in head or ROLE_WORD.match(tail):
            s, role = head, tail.strip(" .")
    s = s.strip(" ,")
    if "," in s:
        last, first = [p.strip() for p in s.split(",", 1)]
        s = f"{first} {last}" if first else last
    return s, role


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def parse_bnf(xml_bytes: bytes) -> list[dict]:
    """Notices Dublin Core d'une réponse SRU de la BnF → [{isbns, title, authors, publisher, year, ark}]."""
    root = ET.fromstring(xml_bytes)
    out = []
    for rec in root.iter():
        if _local(rec.tag) != "dc":
            continue
        f: dict[str, list[str]] = {}
        for el in rec:
            f.setdefault(_local(el.tag), []).append((el.text or "").strip())
        isbns = set()
        for ident in f.get("identifier", []):
            if "ISBN" in ident.upper():
                n = pricegap.normalize_isbn(re.sub(r"(?i)isbn", "", ident).split("(")[0].strip())
                if n:
                    isbns.add(n)
        ark = next((i for i in f.get("identifier", []) if "ark:" in i), None)
        title_full = (f.get("title") or [""])[0]
        title = _clean(title_full.split(" / ")[0])
        authors = []
        for c in f.get("creator", []):
            name, role = bnf_person(c)
            if name and name not in authors and not NOT_AUTHOR.match(role):
                authors.append(name)
        pub = (f.get("publisher") or [None])[0]
        if pub:
            pub = _clean(re.sub(r"\s*\([^)]*\)\s*$", "", pub))
        year = next((year_in(d) for d in f.get("date", []) if year_in(d)), None)
        out.append({"isbns": isbns, "title": title, "authors": authors, "publisher": pub, "year": year,
                    "source": "BnF", "url": ark})
    return out


def bnf_lookup(http, isbns: list[str], pause=1.0) -> dict[str, dict]:
    """Interroge la BnF par lots (ISBN-13 + ISBN-10). Renvoie {isbn13: notice}."""
    terms = []
    for i in isbns:
        terms.append(i)
        if isbn10(i):
            terms.append(isbn10(i))
    query = 'bib.isbn any "' + " ".join(terms) + '"'
    found: dict[str, dict] = {}
    start = 1
    while True:
        r = http.get(BNF_SRU, params={"version": "1.2", "operation": "searchRetrieve", "query": query,
                                      "recordSchema": "dublincore", "maximumRecords": "50",
                                      "startRecord": str(start)}, timeout=60)
        r.raise_for_status()
        recs = parse_bnf(r.content)
        for rec in recs:
            for i in rec["isbns"] & set(isbns):
                prev = found.get(i)
                # même ISBN, plusieurs notices (réimpressions) : on garde la plus ancienne = l'édition
                if prev is None or (rec["year"] and (not prev["year"] or rec["year"] < prev["year"])):
                    found[i] = {**rec, "isbns": None}
        total = re.search(rb"numberOfRecords>(\d+)<", r.content)
        time.sleep(pause)
        start += 50
        if not recs or not total or start > int(total.group(1)) or start > 200:
            break
    return found


# ---------- Google Books ----------
def parse_gbooks(data: dict, isbn: str) -> dict | None:
    for item in data.get("items") or []:
        v = item.get("volumeInfo") or {}
        ids = {pricegap.normalize_isbn(x.get("identifier", "")) for x in v.get("industryIdentifiers") or []}
        if isbn not in ids:
            continue            # Google renvoie parfois un autre livre : on exige le même ISBN
        title = v.get("title")
        if title and v.get("subtitle"):
            title = f"{title} : {v['subtitle']}"
        return {"title": _clean(title), "authors": [a.strip() for a in v.get("authors") or [] if a.strip()],
                "publisher": _clean(v.get("publisher")), "year": year_in(v.get("publishedDate")),
                "source": "Google Books", "url": v.get("infoLink")}
    return None


def gbooks_lookup(http, isbn: str, key: str | None = None) -> dict | None:
    params = {"q": f"isbn:{isbn}", "maxResults": "5"}
    if key:
        params["key"] = key
    for attempt in range(2):
        r = http.get(GBOOKS, params=params, timeout=30)
        if r.status_code == 429:
            time.sleep(3)
            continue
        r.raise_for_status()
        return parse_gbooks(r.json(), isbn)
    raise RuntimeError("Google Books : quota dépassé (429)")


# ---------- Open Library ----------
def parse_openlib(data: dict) -> dict[str, dict]:
    out = {}
    for k, v in data.items():
        isbn = pricegap.normalize_isbn(k.split(":", 1)[-1])
        if not isbn:
            continue
        title = v.get("title")
        if title and v.get("subtitle"):
            title = f"{title} : {v['subtitle']}"
        out[isbn] = {"title": _clean(title), "authors": [a["name"].strip() for a in v.get("authors") or []
                                                         if a.get("name")],
                     "publisher": _clean((v.get("publishers") or [{}])[0].get("name")),
                     "year": year_in(v.get("publish_date")), "source": "Open Library", "url": v.get("url")}
    return out


def openlib_lookup(http, isbns: list[str]) -> dict[str, dict]:
    keys = ",".join(f"ISBN:{i}" for i in isbns)
    r = http.get(OPENLIB, params={"bibkeys": keys, "format": "json", "jscmd": "data"}, timeout=60)
    r.raise_for_status()
    return parse_openlib(r.json())


# ---------- fusion ----------
FIELDS = {"Titre": "title", "Auteur": "authors", "Éditeur": "publisher", "Année de parution": "year"}


FILLER = {"ed", "eds", "editions", "edition", "editeur", "editeurs", "les", "la", "le", "l", "du", "de", "des", "d",
          "et", "and", "the", "publishing", "verlag", "press"}


def tokens(s) -> set[str]:
    s = unicodedata.normalize("NFKD", str(s or "")).encode("ascii", "ignore").decode().lower()
    return {w for w in re.findall(r"[a-z0-9]+", s) if len(w) >= 2 and w not in FILLER}


def compatible(a, b) -> bool:
    """Deux valeurs désignent-elles la même chose ? (« Albin Michel » / « A. Michel »)"""
    ta, tb = tokens(a), tokens(b)
    return bool(ta and tb and (ta & tb))


def merge(row: dict, notices: list[dict]) -> tuple[dict, dict]:
    """Champ par champ, dans l'ordre BnF, Google Books, Open Library, valeur d'origine.
    - BnF et Google Books font foi. Exception : un éditeur d'origine compatible et au moins aussi
      complet (« Albin Michel » plutôt que « A. Michel ») est gardé, confirmé par la notice.
    - Open Library (données participatives) complète une cellule vide ou confirme une valeur
      compatible, mais ne remplace jamais une valeur d'origine différente.
    Renvoie (ligne, provenance par colonne)."""
    out, prov = dict(row), {}
    for col, key in FIELDS.items():
        orig = row.get(col)
        has_orig = orig not in (None, "")
        for n in notices:
            val = n.get(key)
            if key == "authors":
                val = ", ".join(val) if val else None
            if not val:
                continue
            if n["source"] == "Open Library" and has_orig:
                if compatible(orig, val) or (key == "year" and str(orig) == str(val)):
                    prov[col] = n["source"]           # confirmé, valeur d'origine gardée
                    break
                continue
            if key == "publisher" and has_orig and compatible(orig, val) and \
                    len(tokens(orig)) >= len(tokens(val)) and len(str(orig)) >= len(str(val)):
                prov[col] = n["source"]
                break
            out[col] = val
            prov[col] = n["source"]
            break
        else:
            prov[col] = "origine" if row.get(col) not in (None, "") else "introuvable"
    return out, prov


# ---------- import dans le bot ----------
def read_base(path: Path = BASE_CSV) -> list[dict]:
    with path.open(encoding="utf-8", newline="") as fh:
        return list(csv.DictReader(fh))


def import_base(conn, path: Path = BASE_CSV) -> dict:
    """Charge la base ISBN (une fois par version du fichier). Idempotent."""
    out = {"refs_new": 0, "refs_updated": 0, "watches_new": 0, "skipped": 0}
    if not path.exists():
        return out
    digest = hashlib.sha256(path.read_bytes()).hexdigest()[:16]
    if db.get_setting(conn, "isbn_base_version") == digest:
        return out
    ts = db.now()
    for r in read_base(path):
        isbn = pricegap.normalize_isbn(r.get("ISBN") or "")
        if not isbn:
            out["skipped"] += 1         # sans ISBN : pas de rapprochement fiable possible
            continue
        year = int(r["Année de parution"]) if (r.get("Année de parution") or "").isdigit() else None
        vals = (r.get("Titre") or None, r.get("Auteur") or None, r.get("Éditeur") or None, year)
        row = conn.execute("SELECT isbn FROM book_refs WHERE isbn=?", (isbn,)).fetchone()
        if row:
            conn.execute("UPDATE book_refs SET title=COALESCE(?, title), author=COALESCE(?, author),"
                         " publisher=COALESCE(?, publisher), year=COALESCE(?, year), last_seen=? WHERE isbn=?",
                         (*vals, ts, isbn))
            out["refs_updated"] += 1
        else:
            conn.execute("INSERT INTO book_refs(isbn, title, author, publisher, year, category, signal, lists,"
                         " first_seen, last_seen) VALUES(?,?,?,?,?,?,?,?,?,?)",
                         (isbn, *vals, "Livre", SIGNAL, '["base-isbn-aline"]', ts, ts))
            out["refs_new"] += 1
        label = " · ".join(x for x in (vals[0], vals[1], vals[2] and f"{vals[2]}{' ' + str(year) if year else ''}")
                           if x)[:120] or isbn
        _, created = pricegap.add_watch(conn, isbn, origin="base-isbn", label=label)
        out["watches_new"] += int(created)
    db.set_setting(conn, "isbn_base_version", digest)
    conn.commit()
    return out
