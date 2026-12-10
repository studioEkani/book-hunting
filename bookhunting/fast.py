"""Sources rapides : Momox (via l'API eBay) et la boîte d'alertes e-mail (Leboncoin, Chasse aux Livres).

Ces sources n'ont pas d'ISBN fiable (titre seul). Pour estimer la valeur, on rapproche
le titre de ce que la base connaît déjà :
- les références (book_refs) et leurs prix comparés (eBay par ISBN, prix Chasse aux
  Livres reçus par e-mail ou saisis avec /cal) ;
- le marché des libraires spécialisés (viaLibri, prix affichés).
Alerte seulement si l'achat est ≤ 200 € et la marge nette possible ≥ 30 €, ou si
l'annonce porte de forts signaux bibliophiliques (P2 au plus). Jamais de message de routine.
"""
from __future__ import annotations

import json
import logging
import os
import statistics

from . import db, intel, pricegap
from .scoring import assess
from .sources import mailalerts, momox

log = logging.getLogger(__name__)
SAMPLES_KEPT = 3


def ensure_schema(conn):
    conn.execute("CREATE TABLE IF NOT EXISTS mail_samples (id INTEGER PRIMARY KEY, source TEXT, subject TEXT,"
                 " html TEXT, parsed INTEGER, received_at TEXT)")
    conn.commit()


class RefTitles:
    """Rapproche un titre d'annonce des références de la base (titre + auteur)."""
    def __init__(self, conn):
        self.refs = [(intel._title_words(r["title"]), intel.keywords(r["author"] or ""), r)
                     # la base ISBN d'Aline ne se rapproche QUE par ISBN exact (jamais par titre)
                     for r in conn.execute("SELECT * FROM book_refs WHERE title IS NOT NULL"
                                           " AND signal != 'base_aline'").fetchall()]

    def match(self, title: str, author: str | None = None):
        words = set(intel._title_words(title)) | intel.keywords(author or "")
        best = None
        for tw, aw, ref in self.refs:
            if len(tw) < 2 or not tw <= words:
                continue
            if aw and author and not (aw & intel.keywords(author)):
                continue
            if best is None or len(tw) > len(best[0]):
                best = (tw, ref)
        return best[1] if best else None


def ref_value(conn, isbn: str) -> tuple[float | None, int]:
    """Médiane des prix affichés connus pour cette référence (eBay, Chasse aux Livres, saisies)."""
    row = conn.execute("SELECT id FROM price_watches WHERE key=?", (f"isbn:{isbn}",)).fetchone()
    if not row:
        return None, 0
    prices = [o["total_eur"] for o in pricegap.active_offers(conn, row["id"])
              if o.get("kind") in ("affiche", "manuel") and o.get("total_eur")]
    if len(prices) < pricegap.MIN_COMPARABLES:
        return None, len(prices)
    return round(statistics.median(prices), 2), len(prices)


def judge(conn, offer: dict, refs: RefTitles, market, signals=True) -> dict | None:
    """Décide si une annonce sans ISBN est une opportunité. Renvoie l'alerte, ou None."""
    price = offer.get("price")
    if price is None or price > pricegap.BUDGET_MAX:
        return None
    ref = refs.match(offer["title"], offer.get("author"))
    if ref:
        value, n = ref_value(conn, ref["isbn"])
        if value and pricegap.margin_ok(value, price) and price <= 0.6 * value:
            return {"kind": "titre_ref", "priority": "P2", "offer": offer, "ref": ref,
                    "value": value, "n_values": n, "new_stock": True}
    m = market.match(offer["title"], offer.get("author"), min_words=2) if market and market.refs else None
    a = m and intel.market_alert(offer, m)
    if a:
        return a
    if signals:
        s = assess({"title": f"{offer['title']} {offer.get('details') or ''}", "price": price,
                    "shipping": offer.get("shipping"), "condition": offer.get("condition")}, {"mode": "opportunity"})
        if s.priority == "P2":
            return {"kind": "decouverte", "priority": "P2", "offer": offer, "ref": None, "assessment": s,
                    "new_stock": True}
    return None


# ---------- Momox ----------
def scan_momox(conn, ebay, stats, found, refs, market):
    src = "momox"
    method = "API officielle eBay : nouveautés des vendeurs Momox (momox, medimops_shop)"
    if not ebay:
        return
    try:
        since = intel.cursor(conn, src)
        offers, newest = momox.fetch_new(ebay, since)
        matched = 0
        for o in offers:
            # Momox = 3 000 livres courants par heure : les seuls mots « coffret », « intégrale »...
            # donneraient du bruit. On n'alerte que sur une valeur connue (référence ou spécialiste).
            a = judge(conn, o, refs, market, signals=False)
            if a:
                found.append(a)
            if refs.match(o["title"], o.get("author")) or (market.refs and market.match(o["title"], o.get("author"))):
                matched += 1
        stats["momox_seen"], stats["momox_matched"] = len(offers), matched
        row = intel.source_get(conn, src)
        intel.source_update(conn, src, method, status="ok", last_run=intel._ts(), last_ok=intel._ts(),
                            last_error=None, offers_total=(row["offers_total"] if row else 0) + len(offers),
                            cursor=json.dumps(newest))
        sellers = {}
        for o in offers:
            sellers[o.get("seller")] = sellers.get(o.get("seller"), 0) + 1
        dates = sorted(o["listed_at"] for o in offers if o.get("listed_at"))
        log.info("Momox : %d nouveauté(s) lue(s) · vendeurs %s · mises en ligne du %s au %s", len(offers), sellers,
                 dates[0] if dates else "-", dates[-1] if dates else "-")
        for o in offers[:5]:
            log.info("  exemple : %s · %s · %.2f €", o["title"][:70], o.get("author") or "?", o["price"])
    except Exception as exc:  # noqa: BLE001 - une source en panne ne casse pas le passage
        intel.source_update(conn, src, method, status="erreur", last_run=intel._ts(), last_error=str(exc)[:300])
        stats["errors"].append(f"Momox : {exc}")


# ---------- boîte d'alertes ----------
def keep_sample(conn, source, subject, html, parsed):
    ensure_schema(conn)
    conn.execute("INSERT INTO mail_samples(source, subject, html, parsed, received_at) VALUES(?,?,?,?,?)",
                 (source, subject[:200], html[:300_000], parsed, db.now()))
    conn.execute("DELETE FROM mail_samples WHERE source=? AND id NOT IN (SELECT id FROM mail_samples WHERE"
                 " source=? ORDER BY id DESC LIMIT ?)", (source, source, SAMPLES_KEPT))
    conn.commit()


def handle_cal_book(conn, book, found):
    """Alerte Chasse aux Livres : le prix entre dans la base comme prix de référence,
    et le livre est signalé s'il est à petit prix par rapport aux autres offres connues."""
    intel.upsert_ref(conn, {"isbn": book["isbn"], "title": book["title"], "cal_url": book["url"]}, "alerte_cal")
    conn.execute("UPDATE book_refs SET source_url=COALESCE(source_url, ?) WHERE isbn=?", (book["url"], book["isbn"]))
    wid, _ = pricegap.add_watch(conn, book["isbn"], origin="alerte-cal", label=book["title"] or book["isbn"])
    if book["price"] is None:
        return
    offer = {"source": "chasse-aux-livres", "offer_id": f"{book['isbn']}:{book['price']}", "title": book["title"],
             "url": book["url"], "price": book["price"], "total_eur": book["price"], "kind": "affiche",
             "isbn": book["isbn"], "available": True}
    pricegap.save_offers(conn, wid, [offer], deactivate_missing=False)
    watch = conn.execute("SELECT * FROM price_watches WHERE id=?", (wid,)).fetchone()
    gap = pricegap.compute_gap(pricegap.active_offers(conn, wid), watch["min_gap_pct"], watch["min_gap_eur"])
    if gap.priority and gap.cheapest["source"] == "chasse-aux-livres":
        found.append({"kind": "ecart", "priority": gap.priority, "offer": offer,
                      "ref": intel.ref_for(conn, book["isbn"]), "gap": gap, "new_stock": True})


def scan_mailbox(conn, stats, found, refs, market, address=None, password=None, box=None, mark=True):
    src = "alertes-email"
    method = "Boîte Gmail dédiée (IMAP) : alertes Leboncoin et Chasse aux Livres"
    address = address or os.getenv("ALERTS_EMAIL", "").strip()
    password = password or os.getenv("ALERTS_EMAIL_APP_PASSWORD", "").strip()
    if not box and not (address and password):
        return                          # boîte pas encore configurée : rien à signaler
    counts = {"leboncoin": 0, "chasse-aux-livres": 0, "emails": 0}
    try:
        with (box or mailalerts.Mailbox(address, password)) as mb:
            for num, msg in mb.unread():
                kind = mailalerts.classify(msg)
                if not kind:
                    continue
                html, subject = mailalerts.html_of(msg), mailalerts.subject_of(msg)
                counts["emails"] += 1
                if kind == "leboncoin":
                    ads = mailalerts.parse_leboncoin(html)
                    for ad in ads:
                        a = judge(conn, ad, refs, market)
                        if a:
                            found.append(a)
                else:
                    ads = mailalerts.parse_chasseauxlivres(html)
                    for book in ads:
                        handle_cal_book(conn, book, found)
                counts[kind] += len(ads)
                keep_sample(conn, kind, subject, html, len(ads))
                if not ads:
                    log.warning("E-mail %s non compris (format inconnu) : « %s »", kind, subject[:80])
                if mark:                    # en test à blanc, l'e-mail reste non lu
                    mb.mark_read(num)
        log.info("Boîte d'alertes : %s", counts)
        stats["mail"] = counts
        intel.source_update(conn, src, method, status="ok", last_run=intel._ts(), last_ok=intel._ts(),
                            last_error=None)
    except Exception as exc:  # noqa: BLE001
        msg = str(exc)
        if "AUTHENTICATIONFAILED" in msg or "Invalid credentials" in msg:
            msg = ("Gmail refuse la connexion : vérifie ALERTS_EMAIL et le mot de passe d'application "
                   "ALERTS_EMAIL_APP_PASSWORD (16 lettres)")
        intel.source_update(conn, src, method, status="erreur", last_run=intel._ts(), last_error=msg[:300])
        stats["errors"].append(f"Boîte d'alertes : {msg}")


def run(conn, tg=None, chat_id=None, ebay=None, mailbox=None, dry_run=False) -> dict:
    """Passage rapide : Momox + e-mails d'alerte, puis Telegram (alertes seulement)."""
    stats = {"alerts": 0, "errors": []}
    found: list[dict] = []
    refs, market = RefTitles(conn), intel.MarketIndex(conn)
    scan_mailbox(conn, stats, found, refs, market, box=mailbox, mark=not dry_run)
    scan_momox(conn, ebay, stats, found, refs, market)
    intel.send_alerts(conn, found, tg, chat_id, stats)
    return stats
