"""Commandes Telegram et boutons.

Le bot tourne par lots (toutes les 5 min sur GitHub Actions) : à chaque
exécution, il lit les messages reçus depuis la dernière fois (getUpdates +
offset) puis répond. Les boutons « Ouvrir l'annonce » sont instantanés ;
les autres actions sont appliquées à l'exécution suivante.
"""
from __future__ import annotations

import logging
import re

from . import calpaste, db, intel, pricegap
from .telegram import Telegram, TelegramError, esc

log = logging.getLogger(__name__)

HELP = """<b>BOOK HUNTING · commandes</b>
/recherches : liste de tes recherches
/wishlist [catégorie] : recherches wishlist (ex. <code>/wishlist jv</code>, photo, auto)
<b>Ajouter plein de livres d'un coup :</b> colle simplement ta liste dans le bot, un livre par ligne (prix max optionnel : « Akira tome 1 80€ »)
<b>Chasse aux Livres :</b> sur une liste (Perles rares...), fais Ctrl+A puis Ctrl+C et colle tout ici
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

CATEGORIES = {"livre": "Livre", "manga": "Manga", "bd": "BD", "comics": "Comics",
              "jv": "Guide JV", "guide": "Guide JV", "photo": "Photobook", "photobook": "Photobook",
              "auto": "Doc auto", "moto": "Doc auto", "competition": "Compétition", "compétition": "Compétition"}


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
                elif text and calpaste.looks_like_cal_paste(text):
                    # Copier-coller d'une liste Chasse aux Livres (Ctrl+A, Ctrl+C sur la page)
                    tg.send_text(chat_id, calpaste.handle_paste(conn, text))
                    handled += 1
                elif text:
                    # Texte simple collé dans le bot = livres à ajouter (un par ligne)
                    tg.send_text(chat_id, add_list(conn, text))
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


LIST_MAX_CHARS = 3800       # un message Telegram fait 4 096 caractères au plus


def _search_list(rows, arg: str, cmd: str) -> str:
    """Liste complète si elle tient dans un message, sinon résumé par catégorie
    (« /wishlist jv » affiche une catégorie)."""
    want = CATEGORIES.get(arg.strip().lower(), arg.strip()) if arg.strip() else None
    if want:
        rows = [r for r in rows if (r["category"] or "").lower() == want.lower()]
        if not rows:
            return f"Aucune recherche dans la catégorie « {esc(want)} »."
    lines = [_search_line(s) for s in rows]
    text = "\n".join(lines)
    if len(text) <= LIST_MAX_CHARS:
        return text
    if want:
        cut, size = [], 0
        for line in lines:
            if size + len(line) > LIST_MAX_CHARS - 80:
                break
            cut.append(line)
            size += len(line) + 1
        return "\n".join(cut) + f"\n… et {len(lines) - len(cut)} autres."
    counts: dict[str, list[int]] = {}
    for r in rows:
        c = counts.setdefault(r["category"] or "Livre", [0, 0])
        c[0] += 1
        c[1] += 0 if r["active"] else 1
    out = [f"<b>{len(rows)} recherches</b> :"]
    for cat, (n, paused) in sorted(counts.items(), key=lambda kv: -kv[1][0]):
        out.append(f"• {esc(cat)} : {n}" + (f" ({paused} en pause)" if paused else ""))
    out.append(f"Détail : <code>{cmd} jv</code>, <code>{cmd} photo</code>, <code>{cmd} auto</code>, "
               f"<code>{cmd} compétition</code>, <code>{cmd} livre</code>, <code>{cmd} manga</code>, <code>{cmd} bd</code>")
    return "\n".join(out)


MAX_WISHLIST = 200          # garde-fou : 1 appel eBay par recherche et par passage (quota 5 000/jour)
PRICE_AT_END = re.compile(r"(?:\|\s*|\s+(?:max\s*)?)(\d+(?:[.,]\d+)?)\s*(?:€|eur|euros?)?\s*$", re.I)
MANGA_HINT = re.compile(r"\b(manga|tome|vol\.?|volume|glenat|glénat|kana|pika|kurokawa|ki-oon|delcourt tonkam)\b", re.I)
BD_HINT = re.compile(r"\b(bd|album|dupuis|casterman|dargaud|lombard|tintin|asterix|astérix|spirou)\b", re.I)


def parse_line(line: str):
    """« Akira tome 1 80€ » -> (« Akira tome 1 », 80.0). Le prix en fin de ligne est optionnel."""
    line = line.strip().lstrip("-•*·").strip()
    price = None
    m = PRICE_AT_END.search(line)
    # un nombre seul en fin de titre (« Tintin 12 ») n'est un prix que s'il y a € ou | ou max
    if m and re.search(r"(\||€|eur|max)", line[m.start():], re.I):
        price = float(m.group(1).replace(",", "."))
        line = line[:m.start()].strip(" |-")
    return line, price


def add_list(conn, text: str) -> str:
    """Ajoute d'un coup une liste de livres / auteurs / ISBN (un par ligne) à la wishlist."""
    lines = [l for l in text.splitlines() if l.strip()]
    added, already, isbns = [], 0, 0
    # seules tes recherches ajoutées depuis Telegram comptent : celles du YAML ont leur propre fréquence
    count = conn.execute("SELECT COUNT(*) FROM searches WHERE mode='wishlist' AND origin<>'yaml'").fetchone()[0]
    for raw in lines:
        title, price = parse_line(raw)
        if len(title) < 3:
            continue
        if count >= MAX_WISHLIST:
            return (f"⚠️ Limite de {MAX_WISHLIST} livres atteinte. "
                    + (f"{len(added)} ajoutés avant la limite." if added else ""))
        cat = "Manga" if MANGA_HINT.search(title) else ("BD" if BD_HINT.search(title) else "Livre")
        if db.add_search(conn, title[:60], title, mode="wishlist", category=cat, max_price=price):
            added.append(title)
            count += 1
        else:
            already += 1
        if pricegap.normalize_isbn(title):
            pricegap.add_watch(conn, title)     # un ISBN est aussi comparé entre plateformes
            isbns += 1
    if not added and not already:
        return "Rien à ajouter. Colle tes livres, un par ligne (prix max optionnel : « Akira tome 1 80€ »)."
    out = [f"⭐ <b>{len(added)} livre(s) ajouté(s)</b> à ta wishlist"
           + (f", {already} déjà présent(s)" if already else "")
           + (f", dont {isbns} ISBN comparés entre plateformes" if isbns else "")]
    out += [f"• {esc(t[:60])}" for t in added[:10]]
    if len(added) > 10:
        out.append(f"… et {len(added) - 10} autres")
    out.append("Surveillance dès le prochain passage. /wishlist pour voir la liste.")
    return "\n".join(out)


def handle_command(conn, text: str, actions_url: str = "") -> str:
    parts = text.split(None, 1)
    cmd = parts[0].split("@")[0].lower()
    arg = parts[1].strip() if len(parts) > 1 else ""

    if cmd in ("/liste", "/ajouterliste"):
        return add_list(conn, arg) if arg else ("Colle tes livres sous /liste, un par ligne :\n"
                                                "<code>/liste\nAkira tome 1 80€\nCéline Voyage au bout de la nuit EO\n9782505011002</code>")

    if cmd in ("/start", "/aide", "/help"):
        return HELP + "\n" + pricegap.HELP

    if cmd == "/sources":
        return intel.status_report(conn)

    if cmd == "/base":
        calpaste.ensure_schema(conn)
        cal_n = conn.execute("SELECT COUNT(*) FROM cal_wanted").fetchone()[0]
        cal_top = conn.execute("SELECT title, demand_count FROM cal_wanted WHERE demand_count IS NOT NULL"
                               " ORDER BY demand_count DESC LIMIT 5").fetchall()
        cal_txt = ""
        if cal_n:
            cal_txt = (f"\n\n<b>{cal_n} livres recherchés</b> copiés depuis Chasse aux Livres · plus demandés :\n"
                       + "\n".join(f"{r['demand_count']} · {esc(r['title'][:55])}" for r in cal_top))
        rows = conn.execute("SELECT * FROM book_refs WHERE signal='recherche' ORDER BY best_rank IS NULL,"
                            " best_rank, last_seen DESC LIMIT 15").fetchall()
        total = conn.execute("SELECT COUNT(*) FROM book_refs").fetchone()[0]
        if not rows:
            return ("Base de connaissances vide pour l'instant (remplie automatiquement au prochain passage)."
                    + cal_txt)
        return f"<b>{total} références</b> · les plus recherchées :\n" + "\n".join(
            f"#{r['best_rank'] or '-'} · {esc(r['title'] or r['isbn'])} · {esc(r['author'] or '')} · {r['isbn']}"
            for r in rows) + cal_txt

    gap_reply = pricegap.handle_command(conn, cmd, arg)
    if gap_reply is not None:
        return gap_reply

    if cmd in ("/recherches", "/wishlist"):
        where = "WHERE mode='wishlist'" if cmd == "/wishlist" else ""
        rows = conn.execute(f"SELECT * FROM searches {where} ORDER BY mode DESC, id").fetchall()
        if not rows:
            return "Aucune recherche. Ajoute-en une avec /ajouter"
        return _search_list(rows, arg, cmd)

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
