"""Chasse aux Livres : source de la BASE DE CONNAISSANCES (pas des prix).

Ce qu'on lit (pages autorisées par robots.txt, testé le 8/12/2026) :
- les listes « Perles rares » (livres épuisés les plus recherchés), par catégorie :
  titre, auteur, éditeur, année, format, ISBN, rang de demande ;
- la fiche /prix/<isbn> pour les nouvelles références : données JSON-LD (auteur,
  éditeur, date, ISBN-13, liens BnF/IdRef) et prix éditeur.

Ce qu'on NE lit PAS : le tableau des offres marchandes. Il est chargé par /rest/,
chemin interdit aux robots par robots.txt et protégé par jeton. Le site affiche aussi
un captcha en cas de requêtes rapprochées : si ça arrive, on s'arrête (SourceBlocked).
"""
from __future__ import annotations

import html as htmllib
import json
import re

BASE = "https://www.chasse-aux-livres.fr"

# Listes réellement existantes (relevées sur le site le 8/12/2026).
# Chaque liste publique montre les 10 premiers (les « Voir plus » exigent un compte).
RARE_LISTS = {
    "/epuises-les-plus-recherches": "Perles rares · tous livres",
    "/epuises-les-plus-recherches/livres-anciens": "Perles rares · livres anciens",
    "/epuises-les-plus-recherches/bd-mangas-comics": "Perles rares · BD, mangas, comics",
    "/epuises-les-plus-recherches/bd-mangas-comics/bd": "Perles rares · BD",
    "/epuises-les-plus-recherches/bd-mangas-comics/mangas": "Perles rares · mangas",
    "/epuises-les-plus-recherches/bd-mangas-comics/comics": "Perles rares · comics",
    "/epuises-les-plus-recherches/art-beaux-livres": "Perles rares · art et beaux livres",
    "/epuises-les-plus-recherches/litterature-fiction": "Perles rares · littérature",
    "/epuises-les-plus-recherches/litterature-fiction/pleiade": "Perles rares · Pléiade",
    "/epuises-les-plus-recherches/litterature-fiction/poches-litterature-francaise": "Perles rares · poches littérature",
    "/epuises-les-plus-recherches/litterature-fiction/policiers": "Perles rares · policiers",
    "/epuises-les-plus-recherches/litterature-fiction/science-fiction-fantasy": "Perles rares · SF et fantasy",
    "/epuises-les-plus-recherches/sciences-humaines-spiritualite": "Perles rares · sciences humaines",
    "/epuises-les-plus-recherches/sciences-humaines-spiritualite/esoterisme": "Perles rares · ésotérisme",
    "/epuises-les-plus-recherches/histoire-actualite-politique": "Perles rares · histoire",
    "/epuises-les-plus-recherches/jeunesse": "Perles rares · jeunesse",
    "/epuises-les-plus-recherches/cuisine-vins": "Perles rares · cuisine et vins",
    "/epuises-les-plus-recherches/nature-environnement": "Perles rares · nature",
    "/epuises-les-plus-recherches/sciences-appliquees": "Perles rares · sciences appliquées",
    "/epuises-les-plus-recherches/sante-bien-etre": "Perles rares · santé",
    "/epuises-les-plus-recherches/sport-loisirs": "Perles rares · sport et loisirs",
    "/epuises-les-plus-recherches/tourisme": "Perles rares · tourisme",
    "/epuises-les-plus-recherches/economie-entreprise": "Perles rares · économie",
    "/epuises-les-plus-recherches/informatique-internet": "Perles rares · informatique",
    "/epuises-les-plus-recherches/dictionnaires-references": "Perles rares · dictionnaires",
    "/epuises-les-plus-recherches/droit": "Perles rares · droit",
    "/epuises-les-plus-recherches/langues": "Perles rares · langues",
    "/epuises-les-plus-recherches/livres-en-langue-etrangere": "Perles rares · langues étrangères",
    "/epuises-les-plus-recherches/revues-journaux": "Perles rares · revues",
    "/epuises-les-plus-recherches/partitions-musicales": "Perles rares · partitions",
}
# Bonnes affaires : références moins chères que d'habitude (signal plus faible que « recherché »).
DEAL_LISTS = {
    "/bonnes-affaires/bd-mangas-comics/bd": "Bonnes affaires · BD",
    "/bonnes-affaires/bd-mangas-comics/mangas": "Bonnes affaires · mangas",
    "/bonnes-affaires/bd-mangas-comics/comics": "Bonnes affaires · comics",
    "/bonnes-affaires/art-beaux-livres": "Bonnes affaires · art et beaux livres",
    "/bonnes-affaires/litterature-fiction": "Bonnes affaires · littérature",
}

CATEGORY_HINTS = (("mangas", "Manga"), ("comics", "Comics"), ("/bd", "BD"), ("bd-mangas", "BD"))

_CARD = re.compile(r'<li class="lg-card">(.*?)</li>', re.S)
_TAG = re.compile(r"<[^>]+>")


def _text(fragment: str) -> str:
    return re.sub(r"\s+", " ", htmllib.unescape(_TAG.sub(" ", fragment))).strip()


def category_for(list_path: str) -> str:
    for hint, cat in CATEGORY_HINTS:
        if hint in list_path:
            return cat
    return "Livre"


def parse_list(page: str, list_path: str) -> list[dict]:
    """Extrait les références d'une liste : rang, titre, auteur, éditeur, année, format, ISBN."""
    refs = []
    for card in _CARD.findall(page):
        link = re.search(r'href="(/prix/(\d{9}[\dX])/[^"]*?(97[89]\d{10})?)"', card)
        if not link:
            continue
        rank = re.search(r'class="lg-rank">(\d+)<', card)
        title = re.search(r'class="lg-ti"[^>]*>(.*?)</a>', card, re.S)
        author = re.search(r'class="lg-au">(.*?)</span>', card, re.S)
        eds = re.findall(r'class="lg-ed">(.*?)</span>\s*(?=<span|$)', card, re.S) or \
            re.findall(r'class="lg-ed">(.*?)</span>', card, re.S)
        publisher, year, fmt = None, None, None
        if eds:
            first = _text(eds[0])
            m = re.match(r"(.*?)\s*\((\d{4})\)\s*$", first)
            publisher, year = (m.group(1), int(m.group(2))) if m else (first or None, None)
            if len(eds) > 1:
                fmt = _text(eds[1])
        auth = _text(author.group(1)) if author else None
        if auth:
            auth = re.sub(r"^(de|d')\s*", "", auth).strip() or None
        from ..pricegap import normalize_isbn
        isbn = normalize_isbn(link.group(3) or link.group(2))
        if not isbn:
            continue
        refs.append({
            "isbn": isbn, "title": _text(title.group(1)) if title else None, "author": auth,
            "publisher": publisher, "year": year, "format": fmt,
            "rank": int(rank.group(1)) if rank else None,
            "cal_url": BASE + link.group(1), "list_path": list_path,
            "category": category_for(list_path),
        })
    return refs


def parse_book(page: str) -> dict:
    """Fiche /prix/ : JSON-LD Book + prix éditeur. Ne renvoie que ce qui est écrit sur la page."""
    out: dict = {}
    for raw in re.findall(r'<script type="application/ld\+json">(.*?)</script>', page, re.S):
        try:
            data = json.loads(raw)
        except ValueError:
            continue
        types = data.get("@type")
        types = types if isinstance(types, list) else [types]
        if "Book" not in types:
            continue
        author = data.get("author") or {}
        if isinstance(author, list):
            author = author[0] if author else {}
        out.update({
            "title": data.get("name"),
            "isbn": data.get("isbn") or data.get("gtin13"),
            "author": author.get("name"),
            "authority_links": [u for u in author.get("sameAs", []) if "bnf.fr" in u or "idref" in u or "isni" in u],
            "publisher": (data.get("publisher") or {}).get("name"),
            "published": data.get("datePublished"),
            "format": (data.get("bookFormat") or "").rsplit("/", 1)[-1] or None,
            "pages": data.get("numberOfPages"),
            "series": next((p.get("name") for p in data.get("isPartOf", []) if isinstance(p, dict)), None),
            "image": data.get("image"),
            "category_path": data.get("category"),
        })
    m = re.search(r"Prix éditeur(?:&nbsp;|\s|:|<[^>]+>)*([\d\s.]+,\d{2})(?:&nbsp;|\s)*€", page)
    if m:
        out["publisher_price"] = float(m.group(1).replace(" ", "").replace(".", "").replace(",", "."))
    return out
