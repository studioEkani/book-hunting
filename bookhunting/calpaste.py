"""Copier-coller d'une liste Chasse aux Livres → base + wishlist.

Chasse aux Livres interdit ses pages aux robots d'IA (robots.txt). Le bot ne les lit donc
pas lui-même : c'est toi qui ouvres une liste (« Perles rares », « les plus recherchés »...),
fais Ctrl+A puis Ctrl+C, et colles le texte dans le bot Telegram.

Ce qu'une liste donne vraiment (rien d'autre n'est inventé) :
- rang, titre, auteur, éditeur, année, format, nombre de pages ;
- le PRIX ÉDITEUR (prix neuf d'origine) : ce n'est PAS une valeur de marché ;
- un compteur affiché sous chaque livre, gardé comme simple indice de demande.
Pas d'ISBN ni de prix de marché : la valeur se documente ensuite (eBay, viaLibri...).
"""
from __future__ import annotations

import json
import re
import unicodedata
from pathlib import Path

from . import db

SOURCE = "Chasse aux Livres"

SCHEMA = """
CREATE TABLE IF NOT EXISTS cal_wanted (
    id INTEGER PRIMARY KEY,
    key TEXT NOT NULL UNIQUE,        -- titre + éditeur + année, pliés
    title TEXT NOT NULL,
    author TEXT,
    publisher TEXT,
    year INTEGER,
    format TEXT,
    pages INTEGER,
    publisher_price REAL,            -- prix éditeur (neuf, d'origine) : PAS une valeur de marché
    demand_count INTEGER,            -- compteur affiché par Chasse aux Livres (indice de demande)
    rank INTEGER,                    -- rang dans la liste collée
    list_name TEXT,
    category TEXT,
    query TEXT,                      -- requête courte utilisée pour la wishlist
    source TEXT NOT NULL DEFAULT 'Chasse aux Livres',
    first_seen TEXT NOT NULL,
    last_seen TEXT NOT NULL
);
"""

_INT = re.compile(r"^\d{1,3}(?:[\s  ]\d{3})*$")
_AUTHOR = re.compile(r"^(?:de |d['’])\s*(.+)$")
_PUB = re.compile(r"^(.+?)\s*\((\d{4})\)$")
_FMT = re.compile(r"^(.+?),\s*([\d\s  ]+)\s*pages?$", re.I)
_PRICE = re.compile(r"^Prix éditeur\s*:\s*([\d\s  .]+,\d{2})\s*€$", re.I)
_HEADER = re.compile(r"^(.+?)\s*:\s*les plus recherchés", re.I)
MANGA_PUB = re.compile(r"\b(kana|pika|ki-oon|kurokawa|tonkam|kazé|kaze|akata|doki-doki|ototo|soleil manga|panini manga)\b", re.I)
MANGA_WORDS = re.compile(r"\b(manga|one piece|gunnm|bleach|naruto|nana|golgo|battle royale)\b", re.I)
COMICS_PUB = re.compile(r"\b(panini|urban comics|delirium|marvel|dc comics)\b", re.I)
STOP = {"le", "la", "les", "de", "des", "du", "d", "l", "et", "un", "une", "a", "à", "au", "aux", "en",
        "autres", "histoires", "que", "qui", "the", "of", "edition", "édition", "tome", "t", "vol", "volume", "n°", "n"}


def _num(s: str) -> int:
    return int(re.sub(r"\D", "", s))


def _fold(s: str) -> str:
    s = unicodedata.normalize("NFKD", s.lower())
    return re.sub(r"[^a-z0-9]+", " ", "".join(c for c in s if not unicodedata.combining(c))).strip()


def looks_like_cal_paste(text: str) -> bool:
    return "Prix éditeur" in text and len(_anchors([l.strip() for l in text.splitlines() if l.strip()])) >= 1


def _anchors(lines: list[str]) -> list[int]:
    """Début de chaque fiche : un rang, puis le titre écrit deux fois (texte de l'image + lien)."""
    return [i for i in range(len(lines) - 2)
            if lines[i].isdigit() and lines[i + 1] == lines[i + 2] and not lines[i + 1].isdigit()]


def clean_title(title: str) -> str:
    """« Blacksad - Intégrale - Blacksad - Intégrale » -> « Blacksad - Intégrale »."""
    title = title.replace("&amp;", "&")
    parts, seen = [], set()
    for p in re.split(r"\s+-\s+", title):
        k = _fold(p)
        if k and k not in seen:
            seen.add(k)
            parts.append(p.strip())
    return " - ".join(parts)


def short_query(title: str, author: str | None = None, max_words: int = 6) -> str:
    """Requête eBay courte : mots utiles du titre, sans doublons (les numéros de tome sont gardés).
    Titre trop court (« Blue ») : on ajoute le nom de l'auteur pour éviter le bruit."""
    words, seen = [], set()
    for w in re.split(r"[\s:\-–()/]+|,(?!\d)", clean_title(title)):
        w = re.sub(r"^[ldLD]['’]", "", w.strip(".!?'’\"")).strip(",")
        k = _fold(w)
        if not k or k in STOP or k in seen:
            continue
        seen.add(k)
        words.append(w)
    if len(words) < 3 and author:
        last = re.split(r"[\s+\-]+", author.strip())[-1]
        if _fold(last) not in seen and len(last) > 1:
            words.append(last)
    return " ".join(words[:max_words])


def category_for(ref: dict, default: str) -> str:
    blob = f"{ref['title']} {ref.get('publisher') or ''}"
    if re.search(r"collector", ref["title"], re.I) and MANGA_PUB.search(ref.get("publisher") or ""):
        return "Manga"
    if MANGA_PUB.search(ref.get("publisher") or "") or MANGA_WORDS.search(ref["title"]):
        return "Manga"
    if COMICS_PUB.search(blob):
        return "Comics"
    return default


def parse_paste(text: str) -> tuple[str | None, list[dict]]:
    """Renvoie (nom de la liste, fiches). Ne garde que ce qui est écrit dans le texte collé."""
    lines = [l.strip() for l in text.replace("\r", "").splitlines() if l.strip()]
    list_name = next((m.group(1).strip() for l in lines[:40] if (m := _HEADER.match(l))), None)
    default = "BD" if list_name and re.search(r"bd|manga|comics", list_name, re.I) else "Livre"
    anchors = _anchors(lines)
    refs = []
    for n, start in enumerate(anchors):
        end = anchors[n + 1] if n + 1 < len(anchors) else len(lines)
        ref = {"rank": int(lines[start]), "title": clean_title(lines[start + 1]), "author": None,
               "publisher": None, "year": None, "format": None, "pages": None,
               "publisher_price": None, "demand_count": None}
        after_price = False
        for line in lines[start + 3:end]:
            if not after_price and ref["author"] is None and ref["publisher"] is None and (m := _AUTHOR.match(line)):
                ref["author"] = m.group(1).strip()
            elif ref["publisher"] is None and (m := _PUB.match(line)):
                ref["publisher"], ref["year"] = m.group(1).replace("&amp;", "&").strip(), int(m.group(2))
            elif ref["format"] is None and (m := _FMT.match(line)):
                ref["format"], ref["pages"] = m.group(1).strip(), _num(m.group(2))
            elif (m := _PRICE.match(line)):
                ref["publisher_price"] = float(re.sub(r"[\s  .]", "", m.group(1)).replace(",", "."))
                after_price = True
            elif after_price and ref["demand_count"] is None and _INT.match(line):
                # le rang suivant n'est pas confondu : les ancres sont déjà retirées (end)
                ref["demand_count"] = _num(line)
            else:
                break                    # fin de la fiche (pied de page, menu...)
        ref["category"] = category_for(ref, default)
        ref["query"] = short_query(ref["title"], ref["author"])
        refs.append(ref)
    return list_name, refs


def ensure_schema(conn):
    conn.executescript(SCHEMA)


def import_refs(conn, refs: list[dict], list_name: str | None, seen_at: str | None = None) -> dict:
    """Enregistre les fiches (table cal_wanted) et crée une recherche wishlist par livre."""
    from .commands import MAX_WISHLIST
    ensure_schema(conn)
    ts = seen_at or db.now()
    out = {"new": 0, "updated": 0, "wishlist_added": 0, "wishlist_full": 0, "added_titles": []}
    count = conn.execute("SELECT COUNT(*) FROM searches WHERE mode='wishlist'").fetchone()[0]
    for r in refs:
        key = _fold(f"{r['title']} {r.get('publisher') or ''} {r.get('year') or ''}")
        row = conn.execute("SELECT id FROM cal_wanted WHERE key=?", (key,)).fetchone()
        if row:
            conn.execute(
                "UPDATE cal_wanted SET last_seen=?, rank=?, demand_count=COALESCE(?, demand_count),"
                " author=COALESCE(author, ?), list_name=COALESCE(?, list_name) WHERE id=?",
                (ts, r["rank"], r.get("demand_count"), r.get("author"), list_name, row["id"]))
            out["updated"] += 1
        else:
            conn.execute(
                "INSERT INTO cal_wanted(key, title, author, publisher, year, format, pages, publisher_price,"
                " demand_count, rank, list_name, category, query, source, first_seen, last_seen)"
                " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (key, r["title"], r.get("author"), r.get("publisher"), r.get("year"), r.get("format"),
                 r.get("pages"), r.get("publisher_price"), r.get("demand_count"), r.get("rank"), list_name,
                 r.get("category"), r.get("query"), SOURCE, ts, ts))
            out["new"] += 1
        if not r.get("query"):
            continue
        if count >= MAX_WISHLIST:
            out["wishlist_full"] += 1
            continue
        # nom = titre (unique dans la base) ; requête = mots utiles, pour qu'eBay trouve des annonces
        if db.add_search(conn, f"CAL · {r['title']}"[:60], r["query"], mode="wishlist",
                         category=r.get("category") or "Livre"):
            count += 1
            out["wishlist_added"] += 1
            out["added_titles"].append(r["title"])
    conn.commit()
    return out


def handle_paste(conn, text: str) -> str:
    """Réponse Telegram à un copier-coller de liste Chasse aux Livres."""
    from .commands import MAX_WISHLIST
    from .telegram import esc
    list_name, refs = parse_paste(text)
    if not refs:
        return "Je n'ai reconnu aucun livre dans ce copier-coller."
    res = import_refs(conn, refs, list_name)
    top = sorted((r for r in refs if r.get("demand_count")), key=lambda r: -r["demand_count"])[:5]
    lines = [f"📚 <b>{len(refs)} livre(s) lus</b> depuis Chasse aux Livres"
             + (f" ({esc(list_name)})" if list_name else ""),
             f"• {res['new']} nouveau(x) dans la base, {res['updated']} déjà connu(s)",
             f"• {res['wishlist_added']} ajouté(s) à ta wishlist (surveillance eBay)"]
    if res["wishlist_full"]:
        lines.append(f"⚠️ {res['wishlist_full']} non ajouté(s) : wishlist pleine ({MAX_WISHLIST} max)")
    if top:
        lines.append("Les plus demandés (compteur Chasse aux Livres) :")
        lines += [f"  {r['demand_count']} · {esc(r['title'][:55])}" for r in top]
    lines.append("Prix affiché = prix éditeur, pas une valeur de marché : la valeur se vérifie sur eBay et viaLibri.")
    return "\n".join(lines)


# ---------- listes déjà copiées par toi, livrées avec le code ----------
SEEDS_DIR = Path(__file__).resolve().parent.parent / "config" / "seeds"


def import_seeds(conn, seeds_dir: Path = SEEDS_DIR) -> int:
    """Importe une seule fois chaque fichier config/seeds/*.json (copier-coller déjà analysé)."""
    total = 0
    for path in sorted(seeds_dir.glob("*.json")):
        flag = f"seed_done:{path.name}"
        if db.get_setting(conn, flag):
            continue
        data = json.loads(path.read_text(encoding="utf-8"))
        res = import_refs(conn, data["refs"], data.get("list_name"), seen_at=data.get("seen_at"))
        db.set_setting(conn, flag, db.now())
        total += res["new"]
    return total
