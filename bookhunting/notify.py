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
    return [
        [{"text": "🛒 Ouvrir l'annonce", "url": url}],
        [{"text": "✅ Acheté", "callback_data": f"bought:{listing_id}"},
         {"text": "🙈 Ignorer", "callback_data": f"ignore:{listing_id}"},
         {"text": "⭐ Wishlist", "callback_data": f"wish:{listing_id}"}],
        [{"text": "📊 Comparer les prix entre plateformes", "callback_data": f"cmp:{listing_id}"}],
    ]


# ---------- Carte d'alerte unique (lisible sur téléphone) ----------
HEAD = {"P1": "🔴 P1 · OPPORTUNITÉ", "P2": "🟠 P2 · À REGARDER", "P3": "🟡 P3 · PISTE"}


def _eur(v) -> str:
    return f"{v:,.2f} €".replace(",", " ").replace(".", ",") if v is not None else "?"


def card(*, priority: str, title: str, buy_total: float | None, platform: str, url: str,
         author: str | None = None, isbn: str | None = None, edition: str | None = None,
         condition: str | None = None, shipping_known: bool = True,
         ref_price: float | None = None, ref_label: str = "", margin: float | None = None,
         confidence: str = "", why: str = "", to_check: str = "", tag: str = "") -> str:
    """Une alerte = l'essentiel en 6 lignes : quoi, combien, où, vaut combien, marge, lien.

    Le lien d'achat est dans le texte ET en bouton, pour qu'on ne le rate pas."""
    gap_line = ""
    if ref_price and buy_total is not None:
        gap = ref_price - buy_total
        pct = gap / ref_price * 100 if ref_price else 0
        gap_line = f"📉 <b>{_eur(buy_total)}</b> au lieu de ~{_eur(ref_price)} (−{pct:.0f} %)"
    head = HEAD.get(priority, priority)
    if margin is not None and margin > 0:
        head += f" · marge ≈ {_eur(margin)}"
    if tag:
        head += f" · {tag}"
    who = " — ".join(x for x in [esc(author) if author else "", f"ISBN {isbn}" if isbn else ""] if x)
    lines = [f"<b>{head}</b>", "", f"📖 <b>{esc(title[:120])}</b>"]
    if who:
        lines.append(who)
    if edition or condition:
        lines.append("📚 " + " · ".join(esc(x) for x in [edition, condition] if x))
    lines.append(f"💶 Prix : <b>{_eur(buy_total)}</b>"
                 + (" port compris" if shipping_known else " + port") + f" sur {esc(platform)}")
    if gap_line:
        lines.append(gap_line)
        if ref_label:
            lines.append(f"<i>Référence : {esc(ref_label)}</i>")
    else:
        lines.append("<i>Pas encore de prix comparable : à toi de juger</i>")
    if why:
        lines.append(f"✅ {esc(why)}")
    if confidence:
        lines.append(f"🎯 Confiance : {esc(confidence)}")
    if to_check:
        lines.append(f"⚠️ À vérifier : {esc(to_check)}")
    lines += ["", f'👉 <a href="{esc(url)}"><b>OUVRIR L\'ANNONCE POUR ACHETER</b></a>']
    return "\n".join(lines)


def buy_button(url: str, platform: str) -> list[dict]:
    return [{"text": f"🛒 Acheter sur {platform}"[:60], "url": url}]
