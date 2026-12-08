"""Mise en forme des alertes Telegram."""
from __future__ import annotations

from datetime import datetime, timezone

from .scoring import Assessment
from .telegram import esc

PRIO_ICON = {"P1": "🔴 P1 · opportunité forte", "P2": "🟠 P2 · achat intéressant",
             "P3": "🟡 P3 · à surveiller", "P4": "⚪ P4 · infos insuffisantes"}
PLATFORM = {"ebay": "eBay"}
EDITION_HINTS = ("Tirage de tête", "Édition originale", "Premier tirage", "Numéroté", "Signé", "Collector", "Série complète")


def _money(v, cur):
    if v is None:
        return "?"
    sym = {"EUR": "€", "GBP": "£", "USD": "$"}.get(cur or "", cur or "")
    return f"{v:.2f} {sym}".strip()


def format_alert(listing: dict, search: dict, a: Assessment, kind: str = "new", old_price=None) -> str:
    cur = listing.get("currency")
    edition = [r.split(" (")[0] for r in a.reasons if r.startswith(EDITION_HINTS)]
    platform = PLATFORM.get(listing["source"], listing["source"])
    if listing.get("marketplace"):
        platform += f" ({listing['marketplace'].replace('EBAY_', '')})"
    head = PRIO_ICON.get(a.priority, a.priority or "")
    if kind == "price_drop":
        head = f"📉 Baisse de prix · {head}"
    lines = [
        f"<b>{head}</b>",
        f"<b>{esc(listing['title'])}</b>",
        "Auteur : à confirmer (extrait du titre de l'annonce)",
        f"Catégorie : {esc(search.get('category', 'Livre'))}",
        f"Édition présumée : {esc(', '.join(edition)) if edition else 'non identifiée'}",
        f"État : {esc(listing.get('condition') or 'non précisé')}",
        f"Prix affiché : {_money(listing.get('price'), cur)}"
        + (f" (avant : {_money(old_price, cur)})" if kind == "price_drop" and old_price else "")
        + (" · enchère" if listing.get("buying_option") == "AUCTION" else ""),
        f"Port : {_money(listing.get('shipping'), cur) if listing.get('shipping') is not None else 'non communiqué'}",
        f"<b>Coût total estimé : {_money(a.total_cost, cur)}</b>",
        f"Valeur marchande : {esc(a.market_value)}",
        f"Marge : {esc(a.margin)}",
        f"Plateforme : {esc(platform)} · recherche « {esc(search.get('name'))} »",
        f"Détecté : {datetime.now(timezone.utc).strftime('%d/%m/%Y %H:%M')} UTC",
        "",
        "<b>Pourquoi :</b> " + esc(" · ".join(a.reasons) or "—"),
        "<b>À vérifier :</b> " + esc(" · ".join(a.to_check[:4])),
    ]
    return "\n".join(lines)


def alert_buttons(listing_id: int, url: str):
    return [
        [{"text": "🔗 Ouvrir l'annonce", "url": url}],
        [{"text": "✅ Acheté", "callback_data": f"bought:{listing_id}"},
         {"text": "🙈 Ignorer", "callback_data": f"ignore:{listing_id}"},
         {"text": "⭐ Wishlist", "callback_data": f"wish:{listing_id}"}],
        [{"text": "📊 Comparer les prix entre plateformes", "callback_data": f"cmp:{listing_id}"}],
    ]
