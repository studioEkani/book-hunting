"""Point d'entrée : python -m bookhunting.main [--test-telegram] [--dry-run]

Pipeline d'une exécution :
commandes Telegram -> recherches actives -> collecte eBay -> normalisation
-> dédoublonnage (SQLite) -> scoring -> alertes -> journal de l'exécution.
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import sys

from . import calpaste, db, fast, intel, isbnbase, pricegap
from .commands import discover_chat_id, handle_updates
from .config import Settings, load_yaml_searches, retired_searches
from .notify import alert_buttons, format_alert
from .scoring import assess
from .sources.ebay import EbayClient, EbayError
from .telegram import Telegram, TelegramError

log = logging.getLogger("bookhunting")
MAX_ALERTS_PER_RUN = 25          # garde-fou anti-spam
FIRST_RUN_MAX_ALERTS = 5         # au tout premier passage, seulement le meilleur


def actions_url() -> str:
    repo = os.getenv("GITHUB_REPOSITORY")
    return f"https://github.com/{repo}/actions/workflows/bot.yml" if repo else ""


def test_telegram(settings: Settings) -> int:
    tg = Telegram(settings.telegram_token)
    me = tg.get_me()
    log.info("Bot connecté : @%s (%s)", me.get("username"), me.get("first_name"))
    conn = db.connect(settings.db_path)
    chat_id = settings.telegram_chat_id or discover_chat_id(tg, conn)
    if not chat_id:
        log.error("Aucun chat trouvé : envoie /start à @%s puis relance.", me.get("username"))
        return 2
    from datetime import datetime, timezone
    stamp = datetime.now(timezone.utc).strftime("%H:%M:%S UTC")
    msg = tg.send_text(chat_id, f"✅ <b>BOOK HUNTING</b> est connecté à ton bot ({stamp}). Tape /aide pour voir les commandes.")
    chat = msg.get("chat", {})
    log.info("Message de test accepté par Telegram : message_id=%s · chat type=%s · nom=%s %s · @%s · id se termine par …%s",
             msg.get("message_id"), chat.get("type"), chat.get("first_name") or chat.get("title") or "",
             chat.get("last_name") or "", chat.get("username") or "-", str(chat.get("id"))[-3:])
    return 0


def run_intel(settings: Settings) -> int:
    """Passage « intelligence » : base de connaissances + nouveaux stocks vendeurs + écarts."""
    conn = db.connect(settings.db_path)
    run_id = db.start_run(conn)
    tg, chat_id = None, None
    if settings.telegram_token and not settings.dry_run:
        tg = Telegram(settings.telegram_token)
        chat_id = settings.telegram_chat_id or db.get_setting(conn, "telegram_chat_id")
    errors = []
    try:
        ebay = EbayClient(settings.ebay_client_id, settings.ebay_client_secret)
    except EbayError as exc:
        ebay = None
        errors.append(f"eBay indisponible pour les comparaisons : {exc}")
    stats = intel.run(conn, tg, chat_id, time_budget=settings.intel_time_budget, ebay=ebay)
    log.info("Intelligence : %s", {k: v for k, v in stats.items() if k != "errors"})
    errors += list(stats["errors"])
    # Moteur A : les références sont comparées sur eBay par ISBN (si les clés eBay marchent)
    gstats = pricegap.run(conn, ebay, tg, chat_id, force=settings.force_gaps,
                          gbooks_key=settings.google_books_key)
    errors.extend(gstats.pop("errors"))
    log.info("Écarts de prix : %s", gstats)
    status = "ok" if not errors else "partial"
    db.finish_run(conn, run_id, status, errors=errors, searches_run=0,
                  items_seen=stats["offers_seen"], new_listings=stats["refs_new"],
                  alerts_sent=stats["alerts"] + gstats["gap_alerts"])
    for e in errors:
        log.warning("Erreur : %s", e)
    return 0


def run_fast(settings: Settings) -> int:
    """Passage rapide (quelques secondes) : Momox + boîte d'alertes e-mail, puis Telegram."""
    conn = db.connect(settings.db_path)
    tg, chat_id = None, None
    if settings.telegram_token and not settings.dry_run:
        tg = Telegram(settings.telegram_token)
        chat_id = settings.telegram_chat_id or db.get_setting(conn, "telegram_chat_id")
        if chat_id:
            try:                         # tes commandes Telegram sont traitées à chaque passage (5 min)
                handle_updates(tg, conn, chat_id, actions_url())
            except TelegramError as exc:
                log.warning("Commandes Telegram : %s", exc)
    try:
        ebay = EbayClient(settings.ebay_client_id, settings.ebay_client_secret)
    except EbayError:
        ebay = None
    stats = fast.run(conn, tg, chat_id, ebay=ebay, dry_run=settings.dry_run)
    log.info("Sources rapides : %s", stats)
    return 0


HUNT_EVERY_MIN = 235             # chasse eBay par mots-clés : toutes les 4 h (175 appels, rarement alertable :
                                 # sans ISBN, pas de valeur documentée). Le quota va aux ISBN de ta base.
ROTATION_MIN_QUOTA = 400         # sous ce nombre d'appels eBay restants, on garde le quota pour la chasse
INTEL_EVERY_MIN = 115            # base de connaissances + stocks vendeurs : ~toutes les 2 h


def _minutes_since(conn, key) -> float:
    from datetime import datetime, timezone
    last = db.get_setting(conn, key)
    if not last:
        return 1e9
    then = datetime.strptime(last, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - then).total_seconds() / 60


def run_rotation(settings: Settings) -> int:
    """À chaque passage : les ISBN de ta base les moins récemment contrôlés (≈ 1 500 par jour)."""
    from .sweep import ebay_remaining
    conn = db.connect(settings.db_path)
    chat_id = settings.telegram_chat_id or db.get_setting(conn, "telegram_chat_id")
    tg = Telegram(settings.telegram_token) if settings.telegram_token and not settings.dry_run else None
    try:
        ebay = EbayClient(settings.ebay_client_id, settings.ebay_client_secret)
    except EbayError:
        return 0
    left = ebay_remaining(ebay)
    if left is not None and left < ROTATION_MIN_QUOTA:
        log.info("Quota eBay bas (%s appels restants) : contrôle des ISBN reporté", left)
        return 0
    gstats = pricegap.run(conn, ebay, tg, chat_id if tg else None, gbooks_key=settings.google_books_key)
    log.info("ISBN contrôlés : %s · quota eBay restant avant : %s", gstats, left)
    return 0


def run_auto(settings: Settings) -> int:
    """Un seul workflow toutes les 5 min (une seule écriture de la base à la fois) :
    les sources rapides à chaque passage, les passages longs quand leur heure est venue."""
    conn = db.connect(settings.db_path)
    try:                                 # listes Chasse aux Livres copiées par toi, livrées avec le code
        added = calpaste.import_seeds(conn)
        if added:
            log.info("Chasse aux Livres (copier-coller) : %d référence(s) importée(s)", added)
    except Exception:  # noqa: BLE001
        log.exception("Import des listes Chasse aux Livres en erreur")
    try:                                 # base ISBN d'Aline (config/isbn_base.csv), une fois par version
        res = isbnbase.import_base(conn)
        if res["refs_new"] or res["refs_updated"]:
            log.info("Base ISBN : %s", res)
    except Exception:  # noqa: BLE001
        log.exception("Import de la base ISBN en erreur")
    steps = []
    if _minutes_since(conn, "last_hunt") >= HUNT_EVERY_MIN:
        db.set_setting(conn, "last_hunt", db.now())
        steps.append(("Chasse eBay (horaire) + sources rapides", run))   # run inclut les sources rapides
    else:
        steps.append(("Sources rapides", run_fast))
        steps.append(("Contrôle des ISBN de ta base (eBay, par lots)", run_rotation))
    if _minutes_since(conn, "last_intel") >= INTEL_EVERY_MIN:
        db.set_setting(conn, "last_intel", db.now())
        steps.append(("Intelligence (toutes les 2 h)", run_intel))
    for name, step in steps:
        log.info("== %s ==", name)
        try:
            step(settings)
        except Exception:  # noqa: BLE001 - une étape en panne n'empêche pas les suivantes
            log.exception("Étape « %s » en erreur", name)
    return 0


def run(settings: Settings) -> int:
    conn = db.connect(settings.db_path)
    run_id = db.start_run(conn)
    stats = {"searches_run": 0, "items_seen": 0, "new_listings": 0, "alerts_sent": 0}
    errors: list[str] = []

    data, specs = load_yaml_searches(settings.searches_path)
    db.sync_yaml_searches(conn, specs)
    gone = db.retire_searches(conn, retired_searches(data))
    if gone:
        log.info("%d recherche(s) retirée(s) (liste « retired » du YAML)", gone)

    tg, chat_id = None, None
    if settings.telegram_token and not settings.dry_run:
        tg = Telegram(settings.telegram_token)
        try:
            chat_id = settings.telegram_chat_id or discover_chat_id(tg, conn)
            if chat_id:
                n = handle_updates(tg, conn, chat_id, actions_url())
                log.info("%d commande(s) Telegram traitée(s)", n)
        except TelegramError as exc:
            errors.append(f"Telegram : {exc}")
        if not chat_id and not settings.dry_run:
            # Sans destinataire, on ne chasse pas : sinon les annonces seraient
            # enregistrées comme « déjà vues » sans que tu aies reçu d'alerte.
            msg = "Chat Telegram inconnu : envoie /start au bot. Chasse reportée."
            db.finish_run(conn, run_id, "error", errors=errors + [msg], **stats)
            log.error(msg)
            return 0

    first_run = db.get_setting(conn, "initialized") is None
    ebay = EbayClient(settings.ebay_client_id, settings.ebay_client_secret)
    to_alert = []
    skipped = 0
    for s in db.active_searches(conn):
        search = dict(s)
        if not db.search_due(s):          # fréquence propre (photobooks 1 fois/jour, etc.)
            skipped += 1
            continue
        db.mark_search_run(conn, search["id"])
        # Premier passage d'une recherche : ses résultats existants servent de « base ».
        # On ne signale que les P1 (3 max) pour éviter une avalanche d'alertes.
        baseline_key = f"baselined:{search['id']}"
        baseline = first_run or db.get_setting(conn, baseline_key) is None
        baseline_count = 0
        for mkt in json.loads(search["marketplaces"]):
            try:
                items = ebay.search(search["query"], mkt, search["ebay_category_ids"], search["max_price"])
            except EbayError as exc:
                if str(exc) not in errors:
                    errors.append(str(exc))
                    log.error("%s", exc)
                continue
            stats["searches_run"] += 1
            db.set_setting(conn, baseline_key, "1")
            for item in items:
                if not item["external_id"]:
                    continue
                stats["items_seen"] += 1
                item["category"] = search["category"]
                item["search_name"] = search["name"]
                lid, state, old_price = db.upsert_listing(conn, item)
                if state == "new":
                    stats["new_listings"] += 1
                a = assess(item, search)
                if state in ("new", "price_drop") and a.priority:
                    db.set_listing_score(conn, lid, a.priority, a.score, a.reasons)
                listing = db.get_listing(conn, lid)
                if listing["status"] in ("ignored", "bought"):
                    continue
                if state == "new" and baseline:
                    if a.priority == "P1" and baseline_count < 3:
                        baseline_count += 1
                        to_alert.append((a.score, lid, item, search, a, "new", None))
                elif state == "new" and a.priority in ("P1", "P2"):
                    to_alert.append((a.score, lid, item, search, a, "new", None))
                elif (state == "price_drop" and a.priority in ("P1", "P2")
                      and db.already_alerted(conn, lid, "new")):
                    to_alert.append((a.score, lid, item, search, a, "price_drop", old_price))
    log.info("eBay : %d appel(s) API · %d recherche(s) pas encore dues", ebay.calls, skipped)

    # Dédoublonnage inter-recherches : une annonce trouvée par 2 recherches = 1 alerte
    seen_ids, queue = set(), []
    for entry in sorted(to_alert, key=lambda e: -e[0]):
        if entry[1] not in seen_ids:
            seen_ids.add(entry[1])
            queue.append(entry)
    limit = FIRST_RUN_MAX_ALERTS if first_run else MAX_ALERTS_PER_RUN
    if len(queue) > limit:
        log.info("%d alertes candidates, envoi limité aux %d meilleures", len(queue), limit)
        queue = queue[:limit]

    # Règle d'Aline : pas d'alerte sans valeur documentée ni marge. Une annonce repérée par
    # mots-clés part donc d'abord en comparaison de prix (pricegap) ; l'alerte ne sera envoyée
    # que si un vrai écart est mesuré, avec la valeur et la marge.
    for score, lid, item, search, a, kind, old_price in queue:
        if settings.dry_run:
            print("-" * 60 + "\n" + f"#{lid} à comparer : " + item["title"])
            continue
        try:
            pricegap.add_watch(conn, item["title"], origin="chasse-mots-cles", listing_id=lid,
                               label=item["title"][:120])
            stats["to_compare"] = stats.get("to_compare", 0) + 1
        except Exception as exc:  # noqa: BLE001
            errors.append(f"Comparaison #{lid} : {exc}")

    # ---- Écarts de prix entre plateformes ----
    # Les annonces P1/P2 qui citent un ISBN sont comparées automatiquement.
    for score, lid, item, search, a, kind, old_price in queue:
        isbn = pricegap.find_isbn(item.get("title", ""))
        if isbn and a.priority in ("P1", "P2"):
            pricegap.add_watch(conn, isbn, origin="auto", listing_id=lid, label=item["title"][:120])
    try:
        gstats = pricegap.run(conn, ebay, tg, chat_id, force=settings.force_gaps,
                              gbooks_key=settings.google_books_key)
        errors.extend(gstats.pop("errors"))
        stats["alerts_sent"] += gstats["gap_alerts"]
        log.info("Écarts de prix : %s", gstats)
    except Exception as exc:  # le comparateur ne doit jamais casser la chasse
        log.exception("Comparateur d'écarts")
        errors.append(f"Comparateur d'écarts : {exc}")

    # ---- Sources rapides : Momox (API eBay) + alertes e-mail Leboncoin / Chasse aux Livres ----
    try:
        fstats = fast.run(conn, tg, chat_id, ebay=ebay, dry_run=settings.dry_run)
        errors.extend(fstats["errors"])
        stats["alerts_sent"] += fstats["alerts"]
    except Exception as exc:  # noqa: BLE001
        log.exception("Sources rapides")
        errors.append(f"Sources rapides : {exc}")

    db.set_setting(conn, "initialized", "1")
    status = "ok" if not errors else ("partial" if stats["searches_run"] else "error")
    db.finish_run(conn, run_id, status, errors=errors, **stats)
    log.info("Exécution %s : %s", status, stats)
    for e in errors:
        log.warning("Erreur : %s", e)
    # Toujours 0 : une source bloquée ne doit pas faire « échouer » le workflow
    # (sinon GitHub t'envoie un e-mail). Les erreurs sont dans la table runs et via /statut.
    return 0


def main(argv=None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    p = argparse.ArgumentParser(description="BOOK HUNTING")
    p.add_argument("--test-telegram", action="store_true", help="Vérifie le bot et envoie un message de test")
    p.add_argument("--dry-run", action="store_true", help="N'envoie rien sur Telegram, affiche les alertes")
    p.add_argument("--ecarts", action="store_true", help="Recontrôle tout de suite tous les écarts de prix")
    p.add_argument("--intel", action="store_true",
                   help="Base de connaissances + nouveaux stocks vendeurs + écarts (sans la chasse eBay)")
    p.add_argument("--auto", action="store_true",
                   help="Passage planifié toutes les 5 min : sources rapides à chaque fois, chasse eBay "
                        "toutes les heures, intelligence toutes les 2 h")
    p.add_argument("--rapide", action="store_true",
                   help="Seulement les sources rapides : Momox + alertes e-mail (Leboncoin, Chasse aux Livres)")
    args = p.parse_args(argv)
    settings = Settings.from_env()
    if args.dry_run:
        settings.dry_run = True
    if args.auto:
        return run_auto(settings)
    if args.rapide:
        return run_fast(settings)
    if args.ecarts:
        settings.force_gaps = True
    try:
        if args.test_telegram:
            return test_telegram(settings)
        if args.intel:
            return run_intel(settings)
        return run(settings)
    except Exception as exc:  # noqa: BLE001 - on journalise tout, sans faire échouer le workflow
        log.exception("Erreur inattendue : %s", exc)
        return 0


if __name__ == "__main__":
    sys.exit(main())
