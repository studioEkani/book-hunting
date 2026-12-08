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
PAGES_PER_RUN = 3               # 3 appels API par passage : 600 nouveautés au plus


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
            title, author = split_title(it["title"])
            out.append({"source": "momox", "offer_id": it["external_id"], "title": title, "author": author,
                        "price": round(it["price"] + (it.get("shipping") or 0), 2), "item_price": it["price"],
                        "shipping": it.get("shipping"), "condition": it.get("condition"), "url": it["url"],
                        "image_url": it.get("image_url"), "seller": it.get("seller"), "isbn": None,
                        "available": True, "listed_at": it.get("listed_at")})
            if (it.get("listed_at") or "") > (newest or ""):
                newest = it["listed_at"]
        if len(fresh) < len(items) or len(items) < PAGE:
            break                       # on a rejoint les articles déjà vus
    return out, newest
