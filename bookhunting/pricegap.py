"""Écarts de prix entre plateformes : le cœur « achat-revente » de BOOK HUNTING.

Principe, pour chaque ouvrage suivi (ISBN ou requête texte) :
1. on collecte les offres en cours sur les sources lisibles légalement
   (eBay dans 7 pays via l'API officielle, prix neuf Google Books, prix que tu
   saisis à la main depuis Chasse aux Livres, Vinted, une brocante...) ;
2. on convertit tout en euros, port vers la France compris (taux BCE du jour) ;
3. on compare l'offre la moins chère à la médiane des autres offres ;
4. gros écart = alerte Telegram, enregistrée dans la base (table price_gaps).

Honnêteté des chiffres : la référence est une médiane de PRIX AFFICHÉS, pas de
ventes conclues. L'alerte le dit toujours. Aucune valeur n'est inventée : sans
au moins 3 offres comparables, pas d'écart calculé.
"""
from __future__ import annotations

import json
import logging
import re
import statistics
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from urllib.parse import quote_plus

import requests

from . import db
from .scoring import NEGATIVE, fold
from .telegram import TelegramError, esc

log = logging.getLogger(__name__)


# 2 pays par contrôle pour tenir le quota eBay (5 000 appels/jour) avec ~1 500 ISBN.
# Mesuré au balayage du 10/12/2026 : eBay FR trouve 295 ISBN de la base, BE en ajoute 35.
DEFAULT_MARKETPLACES = ["EBAY_FR", "EBAY_BE"]
MIN_OFFERS = 3                  # en dessous, pas de comparaison fiable
MIN_COMPARABLES = 2             # prix d'AUTRES exemplaires du même livre exigés avant une alerte
SOLID_COMPARABLES = 3           # en dessous, l'alerte part avec l'avertissement « seulement 2 prix comparables »
DEFAULT_GAP_PCT = 30.0          # la règle qui décide est la marge nette ≥ 30 % (margin_ok), pas un 2e seuil caché
CHECK_INTERVAL_H = 20           # un ISBN qui a des offres est recontrôlé une fois par jour
EMPTY_INTERVAL_H = 72           # sans aucune offre (3 ISBN sur 4) : tous les 3 jours, le quota va aux autres
MAX_WATCHES_PER_RUN = 11        # 11 ISBN x 2 pays = 22 appels par passage ; 144 passages/jour = toute la base
MANUAL_OFFER_DAYS = 30          # un prix saisi à la main compte pendant 30 jours
ECB_URL = "https://www.ecb.europa.eu/stats/eurofxref/eurofxref-daily.xml"
GBOOKS_URL = "https://www.googleapis.com/books/v1/volumes"


def ensure_schema(conn):
    """Les tables sont dans db.SCHEMA (base unique) ; utile pour une base ouverte autrement."""
    conn.executescript(db.SCHEMA)


# ---------- ISBN ----------
def normalize_isbn(text: str) -> str | None:
    """Renvoie l'ISBN-13 si le texte est un ISBN-10/13 valide (clé de contrôle vérifiée)."""
    s = re.sub(r"[\s-]", "", text or "").upper()
    if re.fullmatch(r"\d{13}", s) and s.startswith(("978", "979")):
        total = sum(int(c) * (1 if i % 2 == 0 else 3) for i, c in enumerate(s[:12]))
        return s if (10 - total % 10) % 10 == int(s[12]) else None
    if re.fullmatch(r"\d{9}[\dX]", s):
        total = sum((10 - i) * (10 if c == "X" else int(c)) for i, c in enumerate(s))
        if total % 11:
            return None
        core = "978" + s[:9]
        total = sum(int(c) * (1 if i % 2 == 0 else 3) for i, c in enumerate(core))
        return core + str((10 - total % 10) % 10)
    return None


def find_isbn(text: str) -> str | None:
    """Cherche un ISBN dans un titre d'annonce (« ISBN 978-2-07-036002-4 »...)."""
    for m in re.finditer(r"(?:97[89][\s-]?)?(?:\d[\s-]?){9}[\dXx]", text or ""):
        isbn = normalize_isbn(m.group(0))
        if isbn:
            return isbn
    return None


# ---------- taux de change ----------
def eur_rates(conn, http=None) -> dict[str, float]:
    """Taux de référence de la BCE (1 EUR = x devise), mis en cache une fois par jour."""
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    cached = db.get_setting(conn, "fx_rates")
    if cached:
        data = json.loads(cached)
        if data.get("date") == today:
            return data["rates"]
    try:
        r = (http or requests).get(ECB_URL, timeout=20)
        r.raise_for_status()
        rates = {"EUR": 1.0}
        for node in ET.fromstring(r.content).iter():
            if node.get("currency") and node.get("rate"):
                rates[node.get("currency")] = float(node.get("rate"))
        db.set_setting(conn, "fx_rates", json.dumps({"date": today, "rates": rates}))
        return rates
    except (requests.RequestException, ET.ParseError, ValueError) as exc:
        log.warning("Taux BCE indisponibles (%s) : on garde les derniers connus", exc)
        return json.loads(cached)["rates"] if cached else {"EUR": 1.0}


def to_eur(amount, currency, rates) -> float | None:
    if amount is None:
        return None
    rate = rates.get(currency or "EUR")
    return round(amount / rate, 2) if rate else None


# ---------- suivis ----------
def add_watch(conn, text: str, min_gap_pct: float | None = None, origin="telegram",
              listing_id=None, label=None) -> tuple[int, bool]:
    """Ajoute un ouvrage à comparer. Renvoie (id, créé ?)."""
    ensure_schema(conn)
    isbn = normalize_isbn(text)
    query = None if isbn else re.sub(r"\s+", " ", text).strip()
    key = f"isbn:{isbn}" if isbn else "q:" + fold(query)
    row = conn.execute("SELECT id FROM price_watches WHERE key=?", (key,)).fetchone()
    if row:
        conn.execute("UPDATE price_watches SET active=1 WHERE id=?", (row["id"],))
        conn.commit()
        return row["id"], False
    cur = conn.execute(
        "INSERT INTO price_watches(key, isbn, query, label, min_gap_pct, origin, listing_id, created_at)"
        " VALUES(?,?,?,?,?,?,?,?)",
        (key, isbn, query, (label or text).strip()[:120], min_gap_pct or DEFAULT_GAP_PCT, origin, listing_id, db.now()))
    conn.commit()
    return cur.lastrowid, True


def due_watches(conn, force=False, limit=MAX_WATCHES_PER_RUN):
    """Ouvrages à recontrôler, les plus anciens d'abord. Seulement ceux qui ont un ISBN : une
    recherche par titre mélange les éditions et ne peut jamais donner d'alerte (règle d'Aline),
    elle gaspillerait le quota eBay."""
    ensure_schema(conn)
    now = datetime.now(timezone.utc)
    limit_ts = (now - timedelta(hours=CHECK_INTERVAL_H)).strftime("%Y-%m-%dT%H:%M:%SZ")
    empty_ts = (now - timedelta(hours=EMPTY_INTERVAL_H)).strftime("%Y-%m-%dT%H:%M:%SZ")
    where = "active=1 AND isbn IS NOT NULL"
    if not force:
        where += (" AND (last_checked IS NULL OR last_checked < ? OR (last_checked < ? AND EXISTS("
                  "SELECT 1 FROM price_offers o WHERE o.watch_id=price_watches.id AND o.active=1)))")
    params = () if force else (empty_ts, limit_ts)
    return conn.execute(f"SELECT * FROM price_watches WHERE {where} ORDER BY last_checked IS NOT NULL,"
                        f" last_checked LIMIT ?", (*params, limit)).fetchall()


# ---------- collecte ----------
def title_matches(watch, title: str) -> bool:
    """Requête texte : tous les mots significatifs doivent être dans le titre.
    Toujours : on écarte fac-similés, ebooks, produits dérivés."""
    t = fold(title)
    if any(rx.search(t) for _, _, rx in NEGATIVE):
        return False
    if watch["isbn"]:
        return True
    words = [w for w in re.findall(r"[a-z0-9]+", fold(watch["query"])) if len(w) >= 3 or w.isdigit()]
    return all(re.search(rf"\b{re.escape(w)}\b", t) for w in words)


def ebay_offers(ebay, watch, marketplaces, rates, errors) -> list[dict]:
    offers = []
    for mkt in marketplaces:
        try:
            items = ebay.search(watch["query"], mkt, category_ids="" if watch["isbn"] else "267",
                                gtin=watch["isbn"], deliver_to="FR", sort=None, limit=50)
        except Exception as exc:  # une erreur sur un pays ne bloque pas les autres
            msg = f"Écarts eBay {mkt} : {exc}"
            if msg not in errors:
                errors.append(msg)
            continue
        for it in items:
            if not it.get("external_id") or it.get("price") is None or not title_matches(watch, it["title"]):
                continue
            if it.get("buying_option") == "AUCTION":
                continue   # une enchère en cours n'est pas un prix final
            total = to_eur((it["price"] or 0) + (it.get("shipping") or 0), it.get("currency"), rates)
            if total is None:
                continue
            offers.append({**it, "source": f"ebay:{mkt}", "offer_id": it["external_id"],
                           "total_eur": total, "kind": "affiche"})
    return offers


def googlebooks_new_price(isbn, api_key, http=None) -> dict | None:
    """Prix neuf de référence en France (si Google le connaît). Clé gratuite conseillée."""
    if not isbn:
        return None
    params = {"q": f"isbn:{isbn}", "country": "FR"}
    if api_key:
        params["key"] = api_key
    try:
        r = (http or requests).get(GBOOKS_URL, params=params, timeout=20)
        if r.status_code != 200:
            log.info("Google Books %s : %s", isbn, r.status_code)
            return None
        for item in r.json().get("items", []):
            sale = item.get("saleInfo", {})
            price = sale.get("listPrice") or sale.get("retailPrice")
            if price and price.get("currencyCode") == "EUR":
                info = item.get("volumeInfo", {})
                return {"source": "googlebooks", "offer_id": isbn, "title": info.get("title"),
                        "url": info.get("infoLink"), "price": price["amount"], "shipping": None,
                        "currency": "EUR", "total_eur": round(price["amount"], 2), "kind": "neuf",
                        "condition": "Neuf (prix éditeur)"}
    except (requests.RequestException, ValueError) as exc:
        log.info("Google Books indisponible : %s", exc)
    return None


def save_offers(conn, watch_id, offers, deactivate_missing=True, queried=("ebay:", "googlebooks")):
    """Upsert des offres vues. Si deactivate_missing : les offres des sources interrogées
    (eBay, Google Books) qui n'apparaissent plus passent inactives. Les autres (vendeurs,
    saisies manuelles) expirent au bout de 30 jours sans être revues."""
    ts = db.now()
    seen = set()
    for o in offers:
        seen.add((o["source"], str(o["offer_id"])))
        conn.execute(
            "INSERT INTO price_offers(watch_id, source, offer_id, title, url, image_url, price, shipping,"
            " currency, total_eur, condition, kind, active, first_seen, last_seen)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,1,?,?)"
            " ON CONFLICT(watch_id, source, offer_id) DO UPDATE SET price=excluded.price,"
            " shipping=excluded.shipping, total_eur=excluded.total_eur, active=1, last_seen=excluded.last_seen,"
            " image_url=COALESCE(excluded.image_url, image_url)",
            (watch_id, o["source"], str(o["offer_id"]), o.get("title"), o.get("url"), o.get("image_url"),
             o.get("price"), o.get("shipping"), o.get("currency"), o["total_eur"], o.get("condition"),
             o.get("kind", "affiche"), ts, ts))
    if deactivate_missing:
        for row in conn.execute("SELECT id, source, offer_id FROM price_offers WHERE watch_id=? AND active=1",
                                (watch_id,)).fetchall():
            if row["source"].startswith(tuple(queried)) and (row["source"], row["offer_id"]) not in seen:
                conn.execute("UPDATE price_offers SET active=0 WHERE id=?", (row["id"],))
    limit = (datetime.now(timezone.utc) - timedelta(days=MANUAL_OFFER_DAYS)).strftime("%Y-%m-%dT%H:%M:%SZ")
    conn.execute("UPDATE price_offers SET active=0 WHERE watch_id=? AND last_seen<?", (watch_id, limit))
    conn.commit()


def add_manual_offer(conn, watch_id, price, source="manuel", url=None, condition=None) -> int:
    """Un prix vu par toi (Chasse aux Livres, Vinted, salon...) entre dans la comparaison."""
    ensure_schema(conn)
    ts = db.now()
    src = f"manuel:{source}"
    offer_id = f"{ts}:{price}"
    cur = conn.execute(
        "INSERT INTO price_offers(watch_id, source, offer_id, url, price, currency, total_eur, condition,"
        " kind, first_seen, last_seen) VALUES(?,?,?,?,?,'EUR',?,?,'manuel',?,?)",
        (watch_id, src, offer_id, url, price, price, condition, ts, ts))
    conn.commit()
    return cur.lastrowid


# ---------- calcul de l'écart ----------
# Critères d'Aline (8/12/2026) : achat total jamais au-dessus de 200 €, et au moins
# 30 € de marge NETTE. Marge nette = valeur de référence - frais de revente - coût d'achat.
BUDGET_MAX = 200.0
MIN_NET_MARGIN = 10.0        # plancher en € : évite les alertes à 3 € de gain
MIN_MARGIN_PCT = 30.0        # règle d'Aline : marge nette ≥ 30 % du prix d'achat
RESALE_FEE_RATE = 0.15          # hypothèse affichée dans l'alerte : commission + frais de la plateforme de revente


def net_margin(reference: float, purchase_total: float) -> float:
    return round(reference * (1 - RESALE_FEE_RATE) - purchase_total, 2)


def margin_pct(reference: float, purchase_total: float) -> float | None:
    if not purchase_total:
        return None
    return round(100 * net_margin(reference, purchase_total) / purchase_total, 0)


def margin_ok(reference: float | None, purchase_total: float | None) -> bool:
    """Seuil d'alerte : marge nette ≥ 30 % du prix d'achat ET ≥ 10 €."""
    if not reference or not purchase_total:
        return False
    return (net_margin(reference, purchase_total) >= MIN_NET_MARGIN
            and margin_pct(reference, purchase_total) >= MIN_MARGIN_PCT)

@dataclass
class Gap:
    n_offers: int
    cheapest: dict | None = None
    reference: float | None = None
    new_price: float | None = None
    gap_eur: float | None = None
    gap_pct: float | None = None
    net_margin: float | None = None
    priority: str | None = None
    reasons: list[str] = field(default_factory=list)
    to_check: list[str] = field(default_factory=list)
    ref_sources: list[str] = field(default_factory=list)


def compute_gap(offers: list[dict], min_gap_pct=DEFAULT_GAP_PCT, min_gap_eur=10.0) -> Gap:
    """Écart = médiane des AUTRES offres - offre la moins chère (port compris, en €)."""
    market = sorted((o for o in offers if o.get("kind") in ("affiche", "manuel") and o.get("total_eur")),
                    key=lambda o: o["total_eur"])
    new = next((o["total_eur"] for o in offers if o.get("kind") == "neuf"), None)
    gap = Gap(n_offers=len(market), new_price=new)
    if len(market) < MIN_OFFERS:
        gap.reasons.append(f"Seulement {len(market)} offre(s) comparable(s) : pas de calcul fiable")
        return gap
    cheapest, others = market[0], market[1:]
    ref = round(statistics.median(o["total_eur"] for o in others), 2)
    if len(others) < MIN_COMPARABLES:
        gap.reasons.append(f"Seulement {len(others)} prix comparable(s) pour ce livre : il en faut {MIN_COMPARABLES}")
        return gap
    if min(o["total_eur"] for o in others) < ref / 3:
        # Comparables trop dispersés (ex. un poche à 3 € et une EO à 1 000 € sous le même titre) :
        # la médiane ne veut rien dire, on n'alerte pas.
        gap.reasons.append("Prix comparables trop dispersés : éditions probablement différentes")
        return gap
    few = len(others) < SOLID_COMPARABLES
    if few and cheapest["total_eur"] < ref / 10:
        # Seulement 2 prix, et 10 fois plus chers : presque sûrement une autre édition (poche à 2 € vs EO à 1 000 €).
        gap.reasons.append("Écart invraisemblable avec seulement 2 prix comparables")
        return gap
    gap.cheapest, gap.reference = cheapest, ref
    gap.ref_sources = [o["source"] for o in others]
    gap.gap_eur = round(ref - cheapest["total_eur"], 2)
    gap.gap_pct = round(100 * gap.gap_eur / ref, 1) if ref else 0.0
    sources = {o["source"].split(":")[0] if o["source"].startswith("manuel") else o["source"] for o in market}
    gap.reasons.append(f"{gap.gap_pct:.0f} % sous la médiane de {len(others)} autres offres "
                       f"({len(sources)} source(s)/pays)")
    if new:
        gap.reasons.append(f"Prix neuf éditeur : {new:.2f} €")
    gap.to_check = ["Même édition, même tirage et même état que les offres comparées ?",
                    "La médiane porte sur des prix AFFICHÉS, pas sur des ventes conclues",
                    "Commissions de revente non déduites"]
    if gap.gap_pct >= 85:
        gap.to_check.insert(0, "Écart énorme : vérifier qu'il ne s'agit pas d'un tome seul, d'un lot ou d'une autre édition")
    gap.net_margin = net_margin(ref, cheapest["total_eur"])
    if cheapest["total_eur"] > BUDGET_MAX:
        gap.reasons.append(f"Au-dessus de ton budget de {BUDGET_MAX:.0f} € : pas d'alerte")
        return gap
    if not margin_ok(ref, cheapest["total_eur"]):
        gap.reasons.append(f"Marge sous {MIN_MARGIN_PCT:.0f} % ou {MIN_NET_MARGIN:.0f} € : pas d'alerte")
        return gap
    if not few and gap.gap_pct >= 60 and gap.net_margin >= max(50.0, MIN_NET_MARGIN):   # P1 : 3 comparables ou plus
        gap.priority = "P1"
    elif gap.gap_pct >= min_gap_pct and gap.net_margin >= max(MIN_NET_MARGIN, min_gap_eur):
        gap.priority = "P2"
    return gap


def should_alert(conn, watch_id, gap: Gap) -> bool:
    """Dédoublonnage : pas de nouvelle alerte si la même offre a déjà été signalée,
    sauf si son prix a encore baissé de plus de 5 %."""
    if not gap.priority:
        return False
    prev = conn.execute(
        "SELECT g.cheapest_total, o.source, o.offer_id FROM price_gaps g JOIN price_offers o"
        " ON o.id=g.cheapest_offer_id WHERE g.watch_id=? AND g.alerted=1 ORDER BY g.id DESC LIMIT 1",
        (watch_id,)).fetchone()
    if not prev:
        return True
    same = (prev["source"], prev["offer_id"]) == (gap.cheapest["source"], str(gap.cheapest["offer_id"]))
    return not same or gap.cheapest["total_eur"] < prev["cheapest_total"] * 0.95


def record_gap(conn, watch_id, gap: Gap) -> int:
    cheapest_id = None
    if gap.cheapest:
        row = conn.execute("SELECT id FROM price_offers WHERE watch_id=? AND source=? AND offer_id=?",
                           (watch_id, gap.cheapest["source"], str(gap.cheapest["offer_id"]))).fetchone()
        cheapest_id = row["id"] if row else None
    cur = conn.execute(
        "INSERT INTO price_gaps(watch_id, computed_at, n_offers, cheapest_offer_id, cheapest_total,"
        " reference_kind, reference_value, new_price, gap_eur, gap_pct, priority)"
        " VALUES(?,?,?,?,?,?,?,?,?,?,?)",
        (watch_id, db.now(), gap.n_offers, cheapest_id, gap.cheapest["total_eur"] if gap.cheapest else None,
         "mediane_prix_affiches" if gap.reference else None, gap.reference, gap.new_price,
         gap.gap_eur, gap.gap_pct, gap.priority))
    conn.commit()
    return cur.lastrowid


def active_offers(conn, watch_id) -> list[dict]:
    """Offres actives. Un même objet eBay vu sur plusieurs pays (eBay FR, BE, DE...) n'est
    compté qu'une fois : sinon il gonflerait artificiellement le nombre de comparables."""
    out, seen = [], set()
    for r in conn.execute("SELECT * FROM price_offers WHERE watch_id=? AND active=1 ORDER BY last_seen DESC",
                          (watch_id,)).fetchall():
        key = ("ebay", r["offer_id"]) if r["source"].startswith("ebay:") else (r["source"], r["offer_id"])
        if key in seen:
            continue
        seen.add(key)
        out.append(dict(r))
    return out


# ---------- Telegram ----------
PRIO = {"P1": "🔴 P1 · écart de prix fort", "P2": "🟠 P2 · écart de prix intéressant"}


def platform_name(source: str) -> str:
    if source.startswith("ebay:"):
        return "eBay " + source.split("_", 1)[-1]
    if source.startswith("manuel:"):
        return source.split(":", 1)[1] + " (saisi par toi)"
    return {"googlebooks": "Google Books", "ammareal": "Ammareal", "bouquinerie-du-sart": "Bouquinerie du Sart",
            "bourse-aux-livres": "La Bourse aux Livres"}.get(source, source)


def compare_links(watch) -> list[dict]:
    """Liens de comparaison manuelle : tu ouvres la page toi-même, rien n'est aspiré."""
    q = watch["isbn"] or watch["query"]
    links = [{"text": "Chasse aux Livres",
              "url": f"https://www.chasse-aux-livres.fr/prix/{watch['isbn']}" if watch["isbn"]
              else f"https://www.chasse-aux-livres.fr/search?query={quote_plus(q)}"},
             {"text": "AbeBooks", "url": (f"https://www.abebooks.fr/servlet/SearchResults?isbn={watch['isbn']}"
                                          if watch["isbn"] else
                                          f"https://www.abebooks.fr/servlet/SearchResults?kn={quote_plus(q)}")},
             {"text": "Rakuten", "url": f"https://fr.shopping.rakuten.com/search/{quote_plus(q)}"}]
    return links


def ref_source(gap: Gap) -> str:
    """D'où vient la valeur : on cite Chasse aux Livres quand ses prix sont dans la référence."""
    if any("chasse-aux-livres" in s for s in gap.ref_sources):
        return "Chasse aux Livres" if len(gap.ref_sources) == 1 else f"Chasse aux Livres + {len(gap.ref_sources) - 1} offres"
    return f"médiane de {gap.n_offers - 1} offres"


def few_comparables_warning(gap: Gap) -> str:
    n = gap.n_offers - 1
    return f"valeur moins sûre : seulement {n} prix comparables" if n < SOLID_COMPARABLES else ""


def format_gap_alert(watch, gap: Gap) -> str:
    from .notify import card
    c = gap.cheapest
    return card(priority=gap.priority, title=watch["label"], isbn=watch["isbn"], condition=c.get("condition"),
                buy_total=c["total_eur"], platform=platform_name(c["source"]), url=c.get("url") or "",
                ref_price=gap.reference,
                ref_label=ref_source(gap), margin_pct=margin_pct(gap.reference, c["total_eur"]),
                margin=gap.net_margin, confidence="bonne (même ISBN)" if watch["isbn"] else "moyenne (recherche par titre)",
                why="", to_check=few_comparables_warning(gap))


def gap_buttons(watch, gap: Gap):
    from .notify import buy_button
    return [buy_button(gap.cheapest["url"])] if gap.cheapest and gap.cheapest.get("url") else []


# ---------- passage complet ----------
def run(conn, ebay, tg=None, chat_id=None, marketplaces=None, force=False, gbooks_key="",
        http=None, max_alerts=10, limit=MAX_WATCHES_PER_RUN) -> dict:
    """Contrôle les ouvrages suivis « dus », enregistre les offres et les écarts, alerte."""
    ensure_schema(conn)
    stats = {"watches_checked": 0, "offers_seen": 0, "gaps_found": 0, "gap_alerts": 0, "errors": []}
    watches = due_watches(conn, force, limit)
    if not watches:
        return stats
    rates = eur_rates(conn, http)
    marketplaces = marketplaces or DEFAULT_MARKETPLACES
    for w in watches:
        offers = ebay_offers(ebay, w, marketplaces, rates, stats["errors"]) if ebay else []
        new = googlebooks_new_price(w["isbn"], gbooks_key, http)
        if new:
            offers.append(new)
        # seules les offres des pays interrogés à ce passage peuvent être marquées « disparues »
        save_offers(conn, w["id"], offers, queried=tuple(f"ebay:{m}" for m in marketplaces) + ("googlebooks",))
        conn.execute("UPDATE price_watches SET last_checked=? WHERE id=?", (db.now(), w["id"]))
        conn.commit()
        stats["watches_checked"] += 1
        stats["offers_seen"] += len(offers)
        gap = compute_gap(active_offers(conn, w["id"]), w["min_gap_pct"], w["min_gap_eur"])
        alert = should_alert(conn, w["id"], gap)
        gid = record_gap(conn, w["id"], gap)
        log.info("Écart « %s » : %s offres, %s", w["label"], gap.n_offers,
                 f"{gap.gap_pct} % ({gap.priority})" if gap.gap_pct is not None else "non calculé")
        if gap.priority:
            stats["gaps_found"] += 1
        if not alert or stats["gap_alerts"] >= max_alerts:
            continue
        if not w["isbn"]:
            continue    # recherche par titre : éditions mélangées, pas de valeur fiable -> pas d'alerte
        text = f"📊 #E{w['id']} · " + format_gap_alert(w, gap)
        if tg and chat_id:
            try:
                msg = tg.send_alert(chat_id, text, gap.cheapest.get("image_url"), gap_buttons(w, gap))
                conn.execute("UPDATE price_gaps SET alerted=1, telegram_message_id=? WHERE id=?",
                             (msg.get("message_id"), gid))
                conn.commit()
                stats["gap_alerts"] += 1
            except TelegramError as exc:
                stats["errors"].append(f"Alerte écart #E{w['id']} : {exc}")
        else:
            print("-" * 60 + "\n" + text)
    return stats


# ---------- commandes Telegram ----------
HELP = """
<b>Écarts de prix</b>
/suivre ISBN ou titre [| écart %] : comparer cet ouvrage entre plateformes
   ex : <code>/suivre 9782723428262</code> · <code>/suivre akira glenat tome 1 | 50</code>
/suivis : ouvrages comparés · /nesuivre id
/offre id prix [source] [lien] : ajoute un prix vu ailleurs (Chasse aux Livres, Vinted...)
   ex : <code>/offre 3 45 chasse-aux-livres</code>
/cal lien-ou-ISBN prix : un prix vu sur Chasse aux Livres sert de valeur de référence
   ex : <code>/cal https://www.chasse-aux-livres.fr/prix/2070360024/... 85</code>
/ecarts : derniers écarts calculés
/ecart id : détail des offres d'un ouvrage"""


def cal_price(conn, arg: str) -> str:
    """/cal <lien Chasse aux Livres ou ISBN> <prix> : un prix vu sur Chasse aux Livres devient
    un prix de référence pour estimer la valeur de ce livre (30 jours)."""
    parts = arg.split()
    link = next((p for p in parts if "chasse-aux-livres.fr/prix/" in p), None)
    m = re.search(r"/prix/(\d{9}[\dXx])(?:/\S*?(97[89]\d{10}))?", link or "")
    isbn = normalize_isbn((m.group(2) or m.group(1)) if m else next(
        (p for p in parts if normalize_isbn(p)), ""))
    prices = [float(p.replace(",", ".").rstrip("€")) for p in parts
              if p is not link and re.fullmatch(r"\d+([.,]\d{1,2})?€?", p) and not normalize_isbn(p)]
    if not isbn or not prices:
        return ("Format : <code>/cal lien-ou-ISBN prix</code>\n"
                "Ex. : <code>/cal https://www.chasse-aux-livres.fr/prix/2070360024/... 85</code>")
    wid, _ = add_watch(conn, isbn, origin="chasse-aux-livres", label=isbn)
    for price in prices:
        add_manual_offer(conn, wid, price, "chasse-aux-livres", link)
    return (f"📚 Prix Chasse aux Livres enregistré pour l'ISBN {isbn} : "
            + ", ".join(f"{p:.2f} €" for p in prices)
            + f" (E{wid}). Il sert de référence de valeur pendant 30 jours.")


def handle_command(conn, cmd: str, arg: str) -> str | None:
    """Renvoie la réponse, ou None si la commande ne concerne pas ce module."""
    if cmd not in ("/suivre", "/suivis", "/nesuivre", "/offre", "/ecarts", "/ecart", "/cal"):
        return None
    ensure_schema(conn)
    if cmd == "/cal":
        return cal_price(conn, arg)
    if cmd == "/suivre":
        text, _, pct = arg.partition("|")
        if not text.strip():
            return "Format : <code>/suivre ISBN ou titre [| écart %]</code>"
        pct_val = float(pct.strip().rstrip("%")) if re.fullmatch(r"\s*\d+(\.\d+)?\s*%?\s*", pct or "x") else None
        wid, created = add_watch(conn, text.strip(), pct_val)
        w = conn.execute("SELECT * FROM price_watches WHERE id=?", (wid,)).fetchone()
        kind = f"ISBN {w['isbn']}" if w["isbn"] else f"requête « {esc(w['query'])} »"
        head = "📊 Ajouté" if created else "📊 Déjà suivi (réactivé)"
        return (f"{head} : #E{wid} · {kind} · alerte dès {w['min_gap_pct']:.0f} % d'écart.\n"
                "Comparaison au prochain passage.")
    if cmd == "/suivis":
        rows = conn.execute("SELECT * FROM price_watches ORDER BY active DESC, id").fetchall()
        if not rows:
            return "Aucun ouvrage comparé. Ajoute-en un avec /suivre"
        act = [r for r in rows if r["active"]]
        paused = len(rows) - len(act)
        out = [f"<b>{len(act)} livres surveillés</b>" + (f" ({paused} déjà vérifiés, sans écart)" if paused else "")]
        out += [f"E{r['id']} · {esc(r['label'][:50])}" for r in act[:15]]
        if len(act) > 15:
            out.append(f"… et {len(act) - 15} autres")
        return "\n".join(out)
    if cmd == "/ecarts":
        rows = conn.execute(
            "SELECT g.*, w.label FROM price_gaps g JOIN price_watches w ON w.id=g.watch_id"
            " WHERE g.id IN (SELECT MAX(id) FROM price_gaps GROUP BY watch_id)"
            " ORDER BY g.gap_pct IS NULL, g.gap_pct DESC LIMIT 10").fetchall()
        if not rows:
            return "Aucun écart calculé pour l'instant."
        return "\n".join(
            f"{r['priority'] or '·'} · E{r['watch_id']} · {esc(r['label'][:50])} · "
            + (f"{r['cheapest_total']:.2f} € vs {r['reference_value']:.2f} € ({r['gap_pct']:.0f} %)"
               if r["gap_pct"] is not None else f"{r['n_offers']} offre(s), pas assez pour comparer")
            for r in rows)
    ref, _, rest = arg.partition(" ")
    wid = ref.upper().lstrip("#E")
    w = conn.execute("SELECT * FROM price_watches WHERE id=?", (int(wid),)).fetchone() if wid.isdigit() else None
    if not w:
        return "Ouvrage introuvable. Tape /suivis pour voir les numéros."
    if cmd == "/nesuivre":
        conn.execute("UPDATE price_watches SET active=0 WHERE id=?", (w["id"],))
        conn.commit()
        return f"⏸ E{w['id']} « {esc(w['label'])} » n'est plus comparé"
    if cmd == "/offre":
        parts = rest.split()
        price = parts[0].replace(",", ".").replace("€", "") if parts else ""
        if not re.fullmatch(r"\d+(\.\d+)?", price):
            return "Format : <code>/offre id prix [source] [lien]</code>"
        url = next((p for p in parts[1:] if p.startswith("http")), None)
        source = next((p for p in parts[1:] if not p.startswith("http")), "manuel")
        add_manual_offer(conn, w["id"], float(price), source, url)
        return (f"✍️ Prix {float(price):.2f} € ({esc(source)}) ajouté à E{w['id']}. "
                "Il compte dans la comparaison pendant 30 jours.")
    # /ecart id : détail
    offers = sorted(active_offers(conn, w["id"]), key=lambda o: o["total_eur"] or 0)
    if not offers:
        return f"E{w['id']} : aucune offre enregistrée pour l'instant."
    lines = [f"<b>E{w['id']} · {esc(w['label'])}</b>"]
    for o in offers[:15]:
        name = esc(platform_name(o["source"]))
        label = f'<a href="{esc(o["url"])}">{name}</a>' if o.get("url") else name
        lines.append(f"{o['total_eur']:.2f} € · {label} · {esc(o.get('condition') or '')}"
                     + (" · neuf" if o["kind"] == "neuf" else ""))
    return "\n".join(lines)


def handle_callback(conn, action: str, ref: int) -> str | None:
    ensure_schema(conn)
    if action == "unwatch":
        conn.execute("UPDATE price_watches SET active=0 WHERE id=?", (ref,))
        conn.commit()
        return f"⏸ E{ref} n'est plus comparé"
    if action == "cmp":
        listing = db.get_listing(conn, ref)
        if not listing:
            return f"Annonce #{ref} introuvable"
        isbn = find_isbn(listing["title"])
        text = isbn or " ".join(re.findall(r"[\wÀ-ÿ'-]+", listing["title"])[:6])
        wid, created = add_watch(conn, text, origin="alerte", listing_id=ref, label=listing["title"][:120])
        return (f"📊 E{wid} : comparaison entre plateformes au prochain passage"
                if created else f"📊 Déjà comparé (E{wid})")
    return None
