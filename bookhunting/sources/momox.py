"""Momox : son stock d'occasion, lu par l'API officielle eBay (pas par momox-shop.fr).

Momox Shop renvoie 403 aux robots (anti-bot : on ne contourne pas). Mais Momox revend
aussi son stock sur eBay sous ses comptes vendeurs officiels : « momox » (boutique
momoxfrance, expédié de France/Allemagne) et « medimops_shop ». L'API Browse d'eBay,
déjà utilisée par le bot, accepte un filtre vendeur : on lit les articles les plus
récemment mis en ligne par ces comptes, gratuitement et dans les règles.

Titres Momox sur eBay : « Le château de ma mère de Pagnol, Marcel » -> titre + auteur.
"""
from __future__ import annotations

import re

SELLERS = ["momox", "medimops_shop"]
PAGE = 200
PAGES_PER_RUN = 15              # Momox met ~600 livres en ligne par quart d'heure sur eBay.fr (mesuré le
                                # 8/12/2026) : 15 appels = 3 000 nouveautés, une heure couverte.


def parse_listing_title(raw: str) -> tuple[str, str | None, str | None]:
    """« Titre de Prénom Nom | Livre | état très bon » -> (titre, auteur, état).
    Les titres longs sont tronqués par Momox (« ... ») : on retire le mot coupé."""
    parts = [p.strip() for p in (raw or "").split(" | ")]
    cond = next((p for p in parts[1:] if p.lower().startswith("état")), None)
    title, author = split_title(parts[0])
    if re.search(r"(\.\.\.|…)$", title):
        title = re.sub(r"\s*\S*(\.\.\.|…)$", "", title)
    return title, author, cond


def split_title(raw: str) -> tuple[str, str | None]:
    """« Titre de Nom, Prénom » -> (« Titre », « Prénom Nom »). Sinon (titre, None)."""
    raw = re.sub(r"\s+", " ", raw or "").strip()
    m = re.match(r"^(.*\S)\s+(?:de|von|by|di)\s+([^,]{2,40}),\s*([^,]{1,40})$", raw)
    if m:
        return m.group(1), f"{m.group(3).strip()} {m.group(2).strip()}"
    m = re.match(r"^(.*\S)\s+(?:de|von|by|di)\s+(\S+(?: \S+)?)$", raw)
    if m and m.group(2)[0].isupper():
        return m.group(1), m.group(2)
    return raw, None


def fetch_new(ebay, since: str | None, pages: int = PAGES_PER_RUN) -> tuple[list[dict], str | None]:
    """Nouveaux articles Momox (catégorie Livres) depuis `since` (date ISO de mise en ligne).
    Renvoie (offres au format commun, date la plus récente vue)."""
    out, newest = [], since
    for page in range(pages):
        items = ebay.search(None, "EBAY_FR", "267", limit=PAGE, offset=page * PAGE,
                            sort="newlyListed", sellers=SELLERS, deliver_to="FR")
        fresh = [it for it in items if not since or (it.get("listed_at") or "") > since]
        for it in fresh:
            if it["price"] is None:
                continue
            title, author, cond = parse_listing_title(it["title"])
            out.append({"source": "momox", "offer_id": it["external_id"], "title": title, "author": author,
                        "price": round(it["price"] + (it.get("shipping") or 0), 2), "item_price": it["price"],
                        "shipping": it.get("shipping"), "condition": cond or it.get("condition"), "url": it["url"],
                        "image_url": it.get("image_url"), "seller": it.get("seller"), "isbn": None,
                        "available": True, "listed_at": it.get("listed_at")})
            if (it.get("listed_at") or "") > (newest or ""):
                newest = it["listed_at"]
        if len(fresh) < len(items) or len(items) < PAGE:
            break                       # on a rejoint les articles déjà vus
    return out, newest
