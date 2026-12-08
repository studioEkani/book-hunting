"""viaLibri : le marché des livres rares, vu par les libraires spécialisés.

viaLibri agrège plus de 230 sites de livres anciens et rares. Chaque jour, il publie
dans un sitemap AUTORISÉ (robots.txt : seul /searches/ est interdit, Crawl-delay 2 s)
les annonces qu'il a archivées : ~2 200 par jour, avec titre, auteur, année, prix et
vendeur (données schema.org). On ne lit que les fiches /years/books/..., jamais la
recherche ni les liens de redirection.

Ce que ça apporte : une base de titres RECHERCHÉS avec le prix que leur donnent les
spécialistes (prix AFFICHÉ, pas vendu). C'est la référence haute de l'écart.
"""
from __future__ import annotations

import json
import re

BASE = "https://www.vialibri.net"

# Filtre sur le slug de l'URL (titre + auteur + année) : marché francophone et
# mentions bibliophiliques. Le slug suffit pour trier avant de télécharger la fiche.
FRENCH = re.compile(
    r"(?:^|-)(?:le|la|les|des|du|aux|une|dans|pour|sur|avec|originale|envoi|dedicace|dedicacee|"
    r"numerote|numerotes|exemplaire|tirage|illustre|illustrations|oeuvres|poemes|roman|lettres)(?:-|$)|"
    r"edition-originale|pleiade|gallimard|flammarion|mercure-de-france|editions-de-minuit|grasset|herge|tintin|asterix|spirou|"
    r"franquin|moebius|bilal|tardi|druillet|glenat|casterman|dargaud|dupuis|lombard")
NOT_BOOK = re.compile(r"autograph|letter|poster|photograph|shikishi|-card|postcard|-map-|carte-postale|lettre-autographe")
SIGNAL = re.compile(r"edition-originale|first-edition|envoi|dedicace|signe|signed|tirage|numerote|limited|"
                    r"japon|velin|grand-papier|1st|eo-")
LOT = re.compile(r"\blot\b|-lot-|collection-de|ensemble-de|set-of")


def parse_sitemap(xml: str) -> list[str]:
    return re.findall(r"<loc>(https://www\.vialibri\.net/years/books/\d+/[^<]+)</loc>", xml)


def interesting(url: str) -> bool:
    slug = url.rsplit("/", 1)[-1]
    return bool(FRENCH.search(slug)) and not LOT.search(slug) and not NOT_BOOK.search(slug)


def parse_book(page: str) -> dict | None:
    for raw in re.findall(r'<script[^>]*application/ld\+json[^>]*>(.*?)</script>', page, re.S):
        try:
            data = json.loads(raw)
        except ValueError:
            continue
        nodes = data.get("@graph", [data]) if isinstance(data, dict) else []
        for node in nodes:
            if node.get("@type") != "Book":
                continue
            offers = node.get("offers") or []
            offers = offers if isinstance(offers, list) else [offers]
            offer = next((o for o in offers if o.get("price")), None)
            if not offer:
                return None
            author = node.get("author")
            if isinstance(author, list):
                author = author[0] if author else None
            seller = offer.get("seller") or {}
            try:
                year = int(str(node.get("datePublished"))[:4])
            except ValueError:
                year = None
            return {
                "url": node.get("url"), "title": node.get("name"),
                "author": author.get("name") if isinstance(author, dict) else author,
                "year": year, "price": float(offer["price"]), "currency": offer.get("priceCurrency", "EUR"),
                "site": offer.get("name"), "seller": seller.get("name"),
                "country": (seller.get("address") or {}).get("addressCountry"),
                "isbn": node.get("isbn"),
            }
    return None
