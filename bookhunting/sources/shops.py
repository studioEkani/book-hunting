"""Vendeurs généralistes lisibles légalement (testé le 8/12/2026, depuis GitHub Actions
et le navigateur) : c'est là qu'on espère trouver un livre recherché à petit prix.

| Vendeur              | Méthode                                    | ISBN exact ?              |
|----------------------|--------------------------------------------|---------------------------|
| La Bourse aux Livres | flux public Shopify /products.json (récents)| oui (handle = ISBN)       |
| Bouquinerie du Sart  | sitemap produits (URL contient l'EAN)       | oui, prix lu sur la fiche |
| Ammareal             | dernier sitemap catalogue (nouveaux id)     | oui, via la fiche (gtin13)|

Interdits ou bloqués (on ne contourne pas) : Recyclivre et Momox (anti-bot 403 depuis
GitHub Actions), recherche Ammareal / Bouquinerie (interdite par robots.txt).
Chaque fonction renvoie des offres au format commun :
{source, offer_id, isbn, title, author, url, image_url, price, shipping, currency, condition}
"""
from __future__ import annotations

import json
import re

from ..pricegap import normalize_isbn

BOURSE = "https://labourseauxlivres.fr"
SART = "https://www.bouquineriedusart.com"
AMMAREAL = "https://www.ammareal.fr"

CONDITIONS = {"NewCondition": "Neuf", "UsedCondition": "Occasion", "DamagedCondition": "Abîmé",
              "RefurbishedCondition": "Reconditionné"}


# ---------- fiche produit schema.org (Ammareal, Bouquinerie du Sart...) ----------
def parse_product_jsonld(page: str, source: str) -> dict | None:
    for raw in re.findall(r'<script[^>]*application/ld\+json[^>]*>(.*?)</script>', page, re.S):
        try:
            data = json.loads(raw)
        except ValueError:
            continue
        for node in (data.get("@graph") if isinstance(data, dict) and "@graph" in data else [data]):
            if not isinstance(node, dict) or node.get("@type") not in ("Product", "Book"):
                continue
            offer = node.get("offers") or {}
            if isinstance(offer, list):
                offer = offer[0] if offer else {}
            isbn = normalize_isbn(str(node.get("isbn") or node.get("gtin13") or ""))
            author = node.get("author")
            if isinstance(author, list):
                author = author[0] if author else None
            try:
                price = round(float(offer.get("price")), 2)
            except (TypeError, ValueError):
                price = None
            cond = str(offer.get("itemCondition", "")).rsplit("/", 1)[-1]
            return {
                "source": source, "offer_id": isbn or node.get("@id") or node.get("url"),
                "isbn": isbn, "title": node.get("name"),
                "author": author.get("name") if isinstance(author, dict) else author,
                "url": offer.get("url") or node.get("url") or node.get("@id"),
                "image_url": node.get("image") if isinstance(node.get("image"), str) else None,
                "price": price, "shipping": None, "currency": offer.get("priceCurrency", "EUR"),
                "condition": CONDITIONS.get(cond, cond or None),
                "available": "InStock" in str(offer.get("availability", "")),
                "publisher": (node.get("brand") or {}).get("name") if isinstance(node.get("brand"), dict) else None,
            }
    return None


# ---------- La Bourse aux Livres (Shopify) ----------
def parse_bourse_products(payload: dict) -> list[dict]:
    """Un produit = un ISBN ; chaque variante = un état. On garde les variantes en stock
    (les variantes épuisées affichent un prix factice de 99 €, on les ignore)."""
    offers = []
    for p in payload.get("products", []):
        isbn = normalize_isbn(p.get("handle", ""))
        tags = p.get("tags") or []
        year = next((int(t.split("_")[-1]) for t in tags
                     if t.startswith("Année de publication_") and t.split("_")[-1].isdigit()), None)
        for v in p.get("variants", []):
            if not v.get("available"):
                continue
            try:
                price = round(float(v["price"]), 2)
            except (KeyError, TypeError, ValueError):
                continue
            offers.append({
                "source": "bourse-aux-livres", "offer_id": v.get("sku") or f"{p['id']}:{v.get('title')}",
                "isbn": isbn, "title": p.get("title"), "author": p.get("vendor"),
                "url": f"{BOURSE}/products/{p.get('handle')}",
                "image_url": (p.get("images") or [{}])[0].get("src") if p.get("images") else None,
                "price": price, "shipping": None, "currency": "EUR",
                "condition": f"Occasion · {v.get('title')}", "available": True,
                "listed_at": p.get("published_at") or p.get("created_at"),
                "tags": tags, "year": year,
            })
    return offers


def fetch_bourse_recent(client, since: str | None, max_pages: int = 4) -> tuple[list[dict], str | None]:
    """Produits les plus récents jusqu'à `since` (date de publication déjà vue)."""
    offers, newest = [], since
    for page in range(1, max_pages + 1):
        r = client.get(f"{BOURSE}/products.json?limit=250&page={page}")
        products = r.json().get("products", [])
        if not products:
            break
        fresh = [p for p in products if not since or (p.get("published_at") or "") > since]
        offers += parse_bourse_products({"products": fresh})
        for p in products:
            if (p.get("published_at") or "") > (newest or ""):
                newest = p["published_at"]
        if len(fresh) < len(products):
            break
    return offers, newest


# ---------- Bouquinerie du Sart ----------
SART_EAN = re.compile(r"<loc>(https://www\.bouquineriedusart\.com/[^<]*?,ean-(\d{13})\.html)</loc>")


def parse_sart_sitemap(xml: str) -> dict[str, str]:
    """{isbn13: url_fiche} à partir d'un sitemap produits."""
    out = {}
    for url, ean in SART_EAN.findall(xml):
        isbn = normalize_isbn(ean)
        if isbn:
            out[isbn] = url
    return out


def fetch_sart_index(client) -> dict[str, str]:
    index = client.get(f"{SART}/sitemap.xml").text
    urls = [u for u in re.findall(r"<loc>([^<]+)</loc>", index) if "sitemap-produits" in u]
    out = {}
    for u in urls:
        out.update(parse_sart_sitemap(client.get(u).text))
    return out


# ---------- Ammareal ----------
AMMA_URL = re.compile(r"<loc>(https://www\.ammareal\.fr/livre/(\d+)-([^<]+))</loc>")


def parse_ammareal_sitemap(xml: str) -> list[tuple[int, str, str]]:
    """[(id, slug, url)] : l'id croît avec la mise en vente, le slug reprend le titre."""
    return [(int(i), slug, url) for url, i, slug in AMMA_URL.findall(xml)]


def fetch_ammareal_new(client, last_id: int | None, sitemaps_back: int = 2) -> list[tuple[int, str, str]]:
    index = client.get(f"{AMMAREAL}/sitemaps/0-sitemap-index.xml").text
    cats = sorted((int(n), u) for u, n in re.findall(r"<loc>([^<]*3-sitemap-catalog-p(\d+)\.xml)</loc>", index))
    items = []
    for _, u in cats[-sitemaps_back:]:
        items += parse_ammareal_sitemap(client.get(u).text)
    return sorted(i for i in items if last_id is None or i[0] > last_id)
