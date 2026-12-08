"""Commandes Telegram et boutons.

Le bot tourne par lots (toutes les 5 min sur GitHub Actions) : à chaque
exécution, il lit les messages reçus depuis la dernière fois (getUpdates +
offset) puis répond. Les boutons « Ouvrir l'annonce » sont instantanés ;
les autres actions sont appliquées à l'exécution suivante.
"""
from __future__ import annotations

import logging
import re

from . import db, intel, pricegap
from .telegram import Telegram, TelegramError, esc

log = logging.getLogger(__name__)

HELP = """<b>BOOK HUNTING · commandes</b>
/recherches : liste de tes recherches
/wishlist : recherches wishlist uniquement
/ajouter nom | requête | budget | catégorie : ajoute une recherche wishlist
   ex : <code>/ajouter Akira Glénat EO | akira glenat 1990 | 80 | Manga</code>
/supprimer id : supprime une recherche
/budget id montant : définit le prix maximum (0 = sans limite)
/pause id · /reprendre id
/dernieres : 10 dernières opportunités
/achete id [prix] : marque une annonce comme achetée
/ignorer id : ignore une annonce
/maintenant : lancer une recherche immédiate
/statut : état des derniers passages et des sources
/sources : état réel de chaque source · /base : références rares suivies
Les boutons sous chaque alerte sont pris en compte au prochain passage du bot (5 min environ)."""

CATEGORIES = {"livre": "Livre", "manga": "Manga", "bd": "BD", "comics": "Comics"}


def _parse_price(s: str):
    s = s.strip().replace("€", "").replace(",", ".")
    return float(s) if re.fullmatch(r"\d+(\.\d+)?", s) else None


def discover_chat_id(tg: Telegram, conn) -> str | None:
    """Si TELEGRAM_CHAT_ID n'est pas défini : on prend le premier chat privé qui a écrit au bot."""
    known = db.get_setting(conn, "telegram_chat_id")
    if known:
        return known
    updates = tg.get_updates()
    log.info("Telegram : %d message(s) en attente pour le bot", len(updates))
    for upd in updates:
        msg = upd.get("message") or {}
        if msg.get("chat", {}).get("type") == "private":
            chat_id = str(msg["chat"]["id"])
            db.set_setting(conn, "telegram_chat_id", chat_id)
            log.info("Chat Telegram détecté : %s (%s)", chat_id, msg["chat"].get("first_name", ""))
            return chat_id
    return None


def handle_updates(tg: Telegram, conn, chat_id: str, actions_url: str = "") -> int:
    offset = db.get_setting(conn, "telegram_offset")
    updates = tg.get_updates(int(offset) if offset else None)
    handled = 0
    for upd in updates:
        db.set_setting(conn, "telegram_offset", upd["update_id"] + 1)
        try:
            if "callback_query" in upd:
                cq = upd["callback_query"]
                if str(cq.get("message", {}).get("chat", {}).get("id")) != str(chat_id):
                    continue  # sécurité : on n'obéit qu'à toi
                reply = handle_callback(conn, cq.get("data", ""))
                tg.answer_callback(cq["id"], reply)
                tg.send_text(chat_id, esc(reply))
                handled += 1
            elif "message" in upd:
                msg = upd["message"]
                if str(msg.get("chat", {}).get("id")) != str(chat_id):
                    continue
                text = (msg.get("text") or "").strip()
                if text.startswith("/"):
                    tg.send_text(chat_id, handle_command(conn, text, actions_url))
                    handled += 1
        except TelegramError as exc:
            log.warning("Réponse Telegram impossible : %s", exc)
    return handled


def handle_callback(conn, data: str) -> str:
    action, _, ref = data.partition(":")
    if not ref.isdigit():
        return "Action inconnue"
    lid = int(ref)
    reply = pricegap.handle_callback(conn, action, lid)
    if reply:
        return reply
    listing = db.get_listing(conn, lid)
    if not listing:
        return f"Annonce #{lid} introuvable"
    if action == "bought":
        db.record_purchase(conn, lid)
        return f"✅ #{lid} marquée comme achetée. Bonne lecture !"
    if action == "ignore":
        db.set_listing_status(conn, lid, "ignored")
        return f"🙈 #{lid} ignorée"
    if action == "wish":
        words = re.findall(r"[\wÀ-ÿ'-]+", listing["title"])[:6]
        query = " ".join(words)
        name = f"WL {query[:40]}"
        created = db.add_search(conn, name, query, mode="wishlist", category=listing["category"] or "Livre")
        db.set_listing_status(conn, lid, "wishlist")
        return (f"⭐ Recherche wishlist créée : « {query} »" if created
                else f"⭐ Déjà dans ta wishlist : « {query} »")
    return "Action inconnue"


def _search_line(s) -> str:
    budget = f"{s['max_price']:.0f} €" if s["max_price"] else "sans limite"
    state = "" if s["active"] else " ⏸"
    icon = "⭐" if s["mode"] == "wishlist" else "🔎"
    return f"{icon} <b>{s['id']}</b> · {esc(s['name'])} · <i>{esc(s['query'])}</i> · {budget}{state}"


def handle_command(conn, text: str, actions_url: str = "") -> str:
    cmd, _, arg = text.partition(" ")
    cmd = cmd.split("@")[0].lower()
    arg = arg.strip()

    if cmd in ("/start", "/aide", "/help"):
        return HELP + "\n" + pricegap.HELP

    if cmd == "/sources":
        return intel.status_report(conn)

    if cmd == "/base":
        rows = conn.execute("SELECT * FROM book_refs WHERE signal='recherche' ORDER BY best_rank IS NULL,"
                            " best_rank, last_seen DESC LIMIT 15").fetchall()
        total = conn.execute("SELECT COUNT(*) FROM book_refs").fetchone()[0]
        if not rows:
            return "Base de connaissances vide pour l'instant (remplie automatiquement au prochain passage)."
        return f"<b>{total} références</b> · les plus recherchées :\n" + "\n".join(
            f"#{r['best_rank'] or '-'} · {esc(r['title'] or r['isbn'])} · {esc(r['author'] or '')} · {r['isbn']}"
            for r in rows)

    gap_reply = pricegap.handle_command(conn, cmd, arg)
    if gap_reply is not None:
        return gap_reply

    if cmd in ("/recherches", "/wishlist"):
        where = "WHERE mode='wishlist'" if cmd == "/wishlist" else ""
        rows = conn.execute(f"SELECT * FROM searches {where} ORDER BY mode DESC, id").fetchall()
        if not rows:
            return "Aucune recherche. Ajoute-en une avec /ajouter"
        return "\n".join(_search_line(s) for s in rows)

    if cmd == "/ajouter":
        parts = [p.strip() for p in arg.split("|")]
        if len(parts) < 2 or not parts[0] or not parts[1]:
            return "Format : <code>/ajouter nom | requête | budget | catégorie</code>"
        budget = _parse_price(parts[2]) if len(parts) > 2 and parts[2] else None
        cat = CATEGORIES.get(parts[3].lower(), "Livre") if len(parts) > 3 else "Livre"
        ok = db.add_search(conn, parts[0], parts[1], mode="wishlist", category=cat, max_price=budget)
        return f"⭐ Recherche « {esc(parts[0])} » ajoutée" if ok else "Une recherche porte déjà ce nom"

    if cmd in ("/supprimer", "/pause", "/reprendre", "/budget"):
        ref, _, rest = arg.partition(" ")
        s = db.find_search(conn, ref) if ref else None
        if not s:
            return "Recherche introuvable. Tape /recherches pour voir les numéros."
        if cmd == "/supprimer":
            db.delete_search(conn, s["id"])
            return f"🗑 « {esc(s['name'])} » supprimée"
        if cmd == "/pause":
            db.update_search(conn, s["id"], active=0)
            return f"⏸ « {esc(s['name'])} » en pause"
        if cmd == "/reprendre":
            db.update_search(conn, s["id"], active=1)
            return f"▶️ « {esc(s['name'])} » relancée"
        price = _parse_price(rest)
        if price is None:
            return "Format : <code>/budget id montant</code>"
        db.update_search(conn, s["id"], max_price=price or None)
        return f"💶 Budget de « {esc(s['name'])} » : {price:.0f} €" if price else "Budget retiré"

    if cmd == "/dernieres":
        rows = db.latest_opportunities(conn, 10)
        if not rows:
            return "Aucune opportunité enregistrée pour l'instant."
        return "\n".join(
            f"{r['priority']} · #{r['id']} · <a href=\"{esc(r['url'])}\">{esc(r['title'][:70])}</a> · "
            f"{r['price'] or '?'} {r['currency'] or ''}" for r in rows)

    if cmd in ("/achete", "/ignorer"):
        ref, _, rest = arg.partition(" ")
        if not ref.lstrip("#").isdigit():
            return f"Format : <code>{cmd} id</code> (numéro # de l'annonce)"
        lid = int(ref.lstrip("#"))
        if not db.get_listing(conn, lid):
            return f"Annonce #{lid} introuvable"
        if cmd == "/achete":
            db.record_purchase(conn, lid, price=_parse_price(rest) if rest else None)
            return f"✅ #{lid} marquée comme achetée"
        db.set_listing_status(conn, lid, "ignored")
        return f"🙈 #{lid} ignorée"

    if cmd == "/maintenant":
        link = f'<a href="{esc(actions_url)}">Run workflow</a>' if actions_url else "« Run workflow » sur GitHub"
        return ("🔎 Je chasse en ce moment même : tu recevras les nouveautés dans la foulée.\n"
                f"Pour forcer un passage à tout moment : {link}.")

    if cmd == "/statut":
        runs = conn.execute("SELECT * FROM runs ORDER BY id DESC LIMIT 5").fetchall()
        if not runs:
            return "Aucun passage enregistré."
        lines = ["<b>Derniers passages (UTC)</b>"]
        for r in runs:
            lines.append(f"{r['started_at'][5:16].replace('T', ' ')} · {r['status']} · {r['items_seen']} annonces vues · "
                         f"{r['new_listings']} nouvelles · {r['alerts_sent']} alertes")
        if runs[0]["errors"]:
            import json as _json
            lines.append("<b>Erreurs du dernier passage :</b>")
            lines += [f"• {esc(e[:180])}" for e in _json.loads(runs[0]["errors"])[:5]]
        return "\n".join(lines)

    return "Commande inconnue. Tape /aide"
