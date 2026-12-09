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
    edition = [r.split(" (")[0] for r in a.reasons if r.startswith(EDITION_HINTS)]
    platform = PLATFORM.get(listing["source"], listing["source"])
    if listing.get("marketplace"):
        platform += f" {listing['marketplace'].replace('EBAY_', '')}"
    tag = "baisse de prix" if kind == "price_drop" else ""
    if listing.get("buying_option") == "AUCTION":
        tag = (tag + " · enchère").strip(" ·")
    why = [r.split(" (")[0] for r in a.reasons if not r.startswith(("Coût total", "Plafonné", "Correspond"))]
    if any(r.startswith("Correspond") for r in a.reasons):
        why.insert(0, "dans ta wishlist")
    return card(priority=a.priority, title=listing["title"], buy_total=a.total_cost, platform=platform,
                url=listing["url"], edition=" · ".join(edition) or None, condition=listing.get("condition"),
                shipping_known=listing.get("shipping") is not None,
                ref_price=old_price if kind == "price_drop" else None,
                ref_label="son propre prix précédent" if kind == "price_drop" else "",
                why=", ".join(why), confidence="faible : mots-clés du titre seulement, valeur non mesurée",
                to_check=", ".join(c.split(" (")[0] for c in a.to_check[:2]), tag=tag)


def alert_buttons(listing_id: int, url: str):
    return [buy_button(url)]


# ---------- Carte d'alerte unique (lisible sur téléphone) ----------
HEAD = {"P1": "🔴 P1 · OPPORTUNITÉ", "P2": "🟠 P2 · À REGARDER", "P3": "🟡 P3 · PISTE"}


def _eur(v) -> str:
    return f"{v:,.2f} €".replace(",", " ").replace(".", ",") if v is not None else "?"


def card(*, priority: str, title: str, buy_total: float | None, platform: str, url: str,
         author: str | None = None, isbn: str | None = None, edition: str | None = None,
         condition: str | None = None, shipping_known: bool = True,
         ref_price: float | None = None, ref_label: str = "", margin: float | None = None,
         confidence: str = "", why: str = "", to_check: str = "", tag: str = "",
         margin_pct: float | None = None) -> str:
    """Carte minimale, lisible d'un coup d'œil : marge, livre, prix vs valeur, 1 point à vérifier, 🛒."""
    dot = {"P1": "🔴", "P2": "🟠", "P3": "🟡"}.get(priority, "⚪")
    pct = f" (+{margin_pct:.0f} %)" if margin_pct else ""
    head = f"{dot} <b>Marge ≈ {_eur0(margin)}{pct}</b>" if margin and margin > 0 else f"{dot} <b>À regarder</b>"
    if tag:
        head += f" · {esc(tag)}"
    lines = [head, f"<b>{esc(title[:90])}</b>" + (f" — {esc(author)}" if author else "")]
    price = f"{_eur0(buy_total)} sur {esc(platform)}"
    if ref_price:
        src = f" ({esc(ref_label)})" if ref_label else ""
        lines.append(f"{price} · vaut ~{_eur0(ref_price)}{src}")
    else:
        lines.append(price)
    first_check = (to_check or "").split(",")[0].strip()
    if first_check:
        lines.append(f"⚠️ {esc(first_check)}")
    lines.append(f'🛒 <a href="{esc(url)}"><b>Acheter</b></a>')
    return "\n".join(lines)


def _eur0(v) -> str:
    if v is None:
        return "?"
    return f"{v:.0f} €" if abs(v - round(v)) < 0.005 or v >= 100 else f"{v:.2f} €".replace(".", ",")


def buy_button(url: str, platform: str = "") -> list[dict]:
    return [{"text": "🛒 Acheter", "url": url}]
