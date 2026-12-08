"""Intelligence bibliographique : base de connaissances + moteurs de chasse A et B.

Logique commerciale : les vendeurs spécialisés connaissent la valeur d'un livre rare ;
les vendeurs généralistes (Ammareal, Bouquinerie du Sart, Bourse aux Livres...) le
vendent parfois au prix d'un livre ordinaire. On détecte cet écart.

1. Base de connaissances : références épuisées et recherchées (Chasse aux Livres,
   listes « Perles rares »), identifiées par ISBN-13 = édition exacte.
2. Moteur B (découverte) : on lit les NOUVEAUX stocks des vendeurs généralistes et on
   les croise avec la base (ISBN exact). On repère aussi des annonces inconnues qui
   portent des signaux bibliophiliques (EO, envoi, tirage de tête...).
3. Moteur A (ciblé) : chaque référence est suivie dans le comparateur (pricegap.py) :
   eBay par ISBN dès que l'accès API fonctionne, + toutes les offres vendeurs vues.
4. Alerte Telegram seulement si : écart mesuré (P1/P2), ou référence recherchée en
   vente à bas prix chez un généraliste (P3, à vérifier), ou découverte forte.
"""
from __future__ import annotations

import json
import logging
import re
from datetime import datetime, timedelta, timezone

from . import db, pricegap
from .polite import OutOfTime, PoliteClient, RobotsDisallowed, SourceBlocked
from .scoring import assess, fold
from .sources import chasseauxlivres as cal
from .sources import shops
from .sources import vialibri
from .telegram import TelegramError, esc

log = logging.getLogger(__name__)

LOW_PRICE_EUR = 20.0            # « bas prix » pour une référence recherchée (seuil d'alerte P3)
LISTS_PER_RUN = 10              # listes Chasse aux Livres lues par passage (rotation)
DETAILS_PER_RUN = 6             # fiches de nouvelles références par passage
PAGES_PER_SOURCE = 12           # fiches produit vendeurs lues au maximum par passage
SART_EVERY_H = 6
MAX_ALERTS = 8
SIGNAL_SLUG = re.compile(r"edition-originale|\beo\b|envoi|dedicace|signe|numerote|tirage-de-tete|grand-papier|"
                         r"sur-japon|sur-velin|hors-commerce|exemplaire-n|first-edition|collector|coffret|integrale")
STOP = {"tome", "edition", "volume", "les", "des", "une", "aux", "pour", "dans", "avec", "sur", "par", "the", "and"}


def _ts(hours=0):
    return (datetime.now(timezone.utc) + timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%SZ")


# ---------- état des sources (sert aussi à l'audit) ----------
def source_get(conn, source):
    return conn.execute("SELECT * FROM source_state WHERE source=?", (source,)).fetchone()


def source_update(conn, source, method=None, **fields):
    conn.execute("INSERT OR IGNORE INTO source_state(source, method, status) VALUES(?,?, 'jamais')",
                 (source, method))
    if method:
        fields["method"] = method
    if fields:
        cols = ", ".join(f"{k}=?" for k in fields)
        conn.execute(f"UPDATE source_state SET {cols} WHERE source=?", (*fields.values(), source))
    conn.commit()


def source_available(conn, source) -> bool:
    row = source_get(conn, source)
    return not (row and row["blocked_until"] and row["blocked_until"] > _ts())


def cursor(conn, source, default=None):
    row = source_get(conn, source)
    return json.loads(row["cursor"]) if row and row["cursor"] else default


# ---------- base de connaissances ----------
def upsert_ref(conn, ref: dict, signal: str) -> bool:
    """Ajoute/enrichit une référence. Renvoie True si elle est nouvelle."""
    ts = db.now()
    row = conn.execute("SELECT * FROM book_refs WHERE isbn=?", (ref["isbn"],)).fetchone()
    lists = set(json.loads(row["lists"])) if row and row["lists"] else set()
    if ref.get("list_path"):
        lists.add(ref["list_path"])
        conn.execute("INSERT INTO ref_rank_history(isbn, list_path, rank, seen_at) VALUES(?,?,?,?)",
                     (ref["isbn"], ref["list_path"], ref.get("rank"), ts))
    if row is None:
        conn.execute(
            "INSERT INTO book_refs(isbn, title, author, publisher, year, format, category, signal, best_rank,"
            " lists, source_url, first_seen, last_seen) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (ref["isbn"], ref.get("title"), ref.get("author"), ref.get("publisher"), ref.get("year"),
             ref.get("format"), ref.get("category"), signal, ref.get("rank") if signal == "recherche" else None,
             json.dumps(sorted(lists)), ref.get("cal_url"), ts, ts))
        conn.commit()
        return True
    best = row["best_rank"]
    if signal == "recherche" and ref.get("rank") and (best is None or ref["rank"] < best):
        best = ref["rank"]
    # « recherche » l'emporte sur « bonne_affaire »
    new_signal = "recherche" if "recherche" in (signal, row["signal"]) else row["signal"]
    conn.execute("UPDATE book_refs SET last_seen=?, lists=?, best_rank=?, signal=? WHERE isbn=?",
                 (ts, json.dumps(sorted(lists)), best, new_signal, ref["isbn"]))
    conn.commit()
    return False


def refresh_knowledge_base(conn, client: PoliteClient, stats: dict):
    src = "chasse-aux-livres"
    method = "Pages listes « Perles rares » + fiches (HTML/JSON-LD, robots.txt respecté)"
    if not source_available(conn, src):
        return
    all_lists = [(p, "recherche") for p in cal.RARE_LISTS] + [(p, "bonne_affaire") for p in cal.DEAL_LISTS]
    pos = cursor(conn, src, 0) % len(all_lists)
    todo = (all_lists[pos:] + all_lists[:pos])[:LISTS_PER_RUN]
    done = 0
    try:
        for path, signal in todo:
            if client.time_left() < 20:
                break
            page = client.get(cal.BASE + path).text
            refs = cal.parse_list(page, path)
            log.info("Chasse aux Livres %s : %d référence(s)", path, len(refs))
            if not refs and re.search(r"<title>\s*Connexion", page):
                # Constaté le 8/12/2026 depuis GitHub Actions : les listes renvoient la page de
                # connexion aux robots. C'est une restriction d'accès : on ne la contourne pas.
                raise SourceBlocked("Chasse aux Livres réserve ses listes aux visiteurs connectés "
                                    "(page de connexion servie au robot)")
            for ref in refs:
                if upsert_ref(conn, ref, signal):
                    stats["refs_new"] += 1
                    pricegap.add_watch(conn, ref["isbn"], origin=src, label=_label(ref))
            stats["refs_seen"] += len(refs)
            done += 1
        # fiches détaillées des nouvelles références (auteur complet, BnF, prix éditeur)
        for row in conn.execute("SELECT isbn, source_url FROM book_refs WHERE details_fetched=0 AND source_url"
                                " IS NOT NULL ORDER BY best_rank IS NULL, best_rank LIMIT ?",
                                (DETAILS_PER_RUN,)).fetchall():
            if client.time_left() < 20:
                break
            d = cal.parse_book(client.get(row["source_url"]).text)
            conn.execute(
                "UPDATE book_refs SET details_fetched=1, author=COALESCE(?, author), publisher=COALESCE(?, publisher),"
                " publisher_price=?, authority_links=?, series=?, image_url=? WHERE isbn=?",
                (d.get("author"), d.get("publisher"), d.get("publisher_price"),
                 json.dumps(d.get("authority_links") or []), d.get("series"), d.get("image"), row["isbn"]))
            conn.commit()
        total = conn.execute("SELECT COUNT(*) FROM book_refs").fetchone()[0]
        source_update(conn, src, method, status="ok", last_run=_ts(), last_ok=_ts(), last_error=None,
                      refs_total=total, cursor=json.dumps(pos + done))
    except SourceBlocked as exc:
        # Captcha ou refus : on ne contourne pas, on réessaie dans 24 h.
        source_update(conn, src, method, status="bloque", last_run=_ts(), last_error=str(exc),
                      blocked_until=_ts(24 * 7 if "connect" in str(exc) else 24), cursor=json.dumps(pos + done))
        stats["errors"].append(str(exc))
    except (OutOfTime, RobotsDisallowed) as exc:
        source_update(conn, src, method, last_run=_ts(), cursor=json.dumps(pos + done))
        log.info("Chasse aux Livres : %s", exc)


def _label(ref) -> str:
    bits = [ref.get("title") or ref["isbn"]]
    if ref.get("author"):
        bits.append(ref["author"])
    if ref.get("publisher"):
        bits.append(f"{ref['publisher']}{' ' + str(ref['year']) if ref.get('year') else ''}")
    return " · ".join(bits)[:120]


# ---------- évaluation d'une offre vendeur ----------
def record_stock(conn, offer) -> bool:
    """Enregistre l'exemplaire en stock. True si c'est une nouveauté (ou un retour en stock)."""
    ts = db.now()
    row = conn.execute("SELECT id, in_stock FROM shop_stock WHERE source=? AND isbn=? AND url=?",
                       (offer["source"], offer["isbn"], offer.get("url"))).fetchone()
    if row is None:
        conn.execute("INSERT INTO shop_stock(source, isbn, url, title, price, condition, first_seen, last_seen)"
                     " VALUES(?,?,?,?,?,?,?,?)", (offer["source"], offer["isbn"], offer.get("url"),
                                                  offer.get("title"), offer.get("price"),
                                                  offer.get("condition"), ts, ts))
        conn.commit()
        return True
    conn.execute("UPDATE shop_stock SET price=?, in_stock=1, last_seen=? WHERE id=?",
                 (offer.get("price"), ts, row["id"]))
    conn.commit()
    return not row["in_stock"]


def offer_to_watch(conn, offer, ref):
    """L'offre rejoint le comparateur de la référence (moteur A)."""
    wid, _ = pricegap.add_watch(conn, offer["isbn"], origin="chasse-aux-livres", label=_label(dict(ref)))
    pricegap.save_offers(conn, wid, [{**offer, "offer_id": str(offer["offer_id"]),
                                      "total_eur": offer["price"], "kind": "affiche"}], deactivate_missing=False)
    return conn.execute("SELECT * FROM price_watches WHERE id=?", (wid,)).fetchone()


def evaluate(conn, offer: dict, ref) -> dict | None:
    """Décide s'il y a une opportunité. Renvoie l'alerte à envoyer, ou None."""
    if offer.get("price") is None or not offer.get("available", True):
        return None
    new_stock = record_stock(conn, offer)
    watch = offer_to_watch(conn, offer, ref)
    gap = pricegap.compute_gap(pricegap.active_offers(conn, watch["id"]), watch["min_gap_pct"],
                               watch["min_gap_eur"])
    cheapest_is_this = gap.cheapest and gap.cheapest["source"] == offer["source"] and \
        str(gap.cheapest["offer_id"]) == str(offer["offer_id"])
    if gap.priority and cheapest_is_this:
        return {"kind": "ecart", "priority": gap.priority, "offer": offer, "ref": ref, "gap": gap,
                "new_stock": new_stock}
    if ref["signal"] == "recherche" and offer["price"] <= LOW_PRICE_EUR and new_stock:  # ≤ 20 €, donc < budget
        return {"kind": "reference_bas_prix", "priority": "P3", "offer": offer, "ref": ref, "gap": gap,
                "new_stock": new_stock}
    return None


def ref_for(conn, isbn):
    return conn.execute("SELECT * FROM book_refs WHERE isbn=?", (isbn,)).fetchone() if isbn else None


# ---------- moteur B : nouveaux stocks ----------
def scan_bourse(conn, client, stats, found, market=None):
    src = "bourse-aux-livres"
    method = "Flux public Shopify /products.json (nouveautés)"
    if not source_available(conn, src):
        return
    try:
        since = cursor(conn, src)
        offers, newest = shops.fetch_bourse_recent(client, since)
        hits = 0
        for o in offers:
            ref = ref_for(conn, o["isbn"])
            if ref:
                hits += 1
                alert = evaluate(conn, o, ref)
                if alert:
                    found.append(alert)
            elif o.get("isbn"):
                stats.setdefault("pool", []).append(o)
                m = market and market.match(o.get("title"), o.get("author"), o.get("year"))
                a = m and market_alert(o, m)
                if a:
                    found.append(a)
        stats["offers_seen"] += len(offers)
        stats["ref_hits"] += hits
        row = source_get(conn, src)
        source_update(conn, src, method, status="ok", last_run=_ts(), last_ok=_ts(), last_error=None,
                      offers_total=(row["offers_total"] if row else 0) + len(offers), cursor=json.dumps(newest))
    except SourceBlocked as exc:
        source_update(conn, src, method, status="bloque", last_run=_ts(), last_error=str(exc), blocked_until=_ts(24))
        stats["errors"].append(str(exc))
    except (OutOfTime, RobotsDisallowed, ValueError) as exc:
        source_update(conn, src, method, last_run=_ts(), last_error=str(exc))


def scan_sart(conn, client, stats, found, market=None):
    src = "bouquinerie-du-sart"
    method = "Sitemap produits (EAN dans l'URL) + fiche JSON-LD des références trouvées"
    if not source_available(conn, src):
        return
    state = cursor(conn, src, {}) or {}
    if state.get("next") and state["next"] > _ts():
        return
    try:
        index = shops.fetch_sart_index(client)
        refs = {r["isbn"] for r in conn.execute("SELECT isbn FROM book_refs")}
        known = {r["isbn"] for r in conn.execute("SELECT isbn FROM shop_stock WHERE source=? AND in_stock=1",
                                                  (src,))}
        matches = [(isbn, url) for isbn, url in index.items() if isbn in refs]
        market_hits = []
        if market and market.refs:
            seen_market = {r["url"] for r in conn.execute("SELECT url FROM shop_stock WHERE source=?", (src,))}
            for isbn, url in index.items():
                if isbn in refs or url in seen_market:
                    continue
                slug = url.rsplit("/", 1)[-1].split(",ean-")[0]
                m = market.match(slug.replace("-", " "), min_words=3)
                if m:
                    market_hits.append((isbn, url, m))
        # références qui ont disparu du catalogue = vendues
        for isbn in known - set(index):
            conn.execute("UPDATE shop_stock SET in_stock=0 WHERE source=? AND isbn=?", (src, isbn))
            conn.execute("UPDATE price_offers SET active=0 WHERE source=? AND offer_id=?", (src, isbn))
        conn.commit()
        fetched = 0
        for isbn, url in matches:
            if isbn in known or fetched >= PAGES_PER_SOURCE or client.time_left() < 15:
                continue
            o = shops.parse_product_jsonld(client.get(url).text, src)
            fetched += 1
            if o and o.get("isbn") == isbn:
                alert = evaluate(conn, o, ref_for(conn, isbn))
                if alert:
                    found.append(alert)
        for isbn, url, m in market_hits[:PAGES_PER_SOURCE]:
            if client.time_left() < 15:
                break
            o = shops.parse_product_jsonld(client.get(url).text, src)
            if o and o.get("available"):
                record_stock(conn, o)
                m2 = market.match(o.get("title"), o.get("author"), min_words=2)
                a = m2 and market_alert(o, m2)
                if a:
                    found.append(a)
        stats["offers_seen"] += len(index)
        stats["ref_hits"] += len(matches)
        pending = any(i not in known for i, _ in matches) and fetched >= PAGES_PER_SOURCE
        source_update(conn, src, method, status="ok", last_run=_ts(), last_ok=_ts(), last_error=None,
                      offers_total=len(index),
                      cursor=json.dumps({"next": _ts(0 if pending else SART_EVERY_H), "catalogue": len(index)}))
    except SourceBlocked as exc:
        source_update(conn, src, method, status="bloque", last_run=_ts(), last_error=str(exc), blocked_until=_ts(24))
        stats["errors"].append(str(exc))
    except (OutOfTime, RobotsDisallowed) as exc:
        source_update(conn, src, method, last_run=_ts(), last_error=str(exc))


def slug_matches_ref(slug: str, ref_words: list[set[str]]) -> int | None:
    words = set(slug.split("-"))
    for i, rw in enumerate(ref_words):
        if rw and rw <= words:
            return i
    return None


def _title_words(title: str) -> set[str]:
    main = re.split(r"\s+-\s+|:", title or "")[0]
    return {w for w in re.findall(r"[a-z0-9]+", fold(main)) if (len(w) >= 3 or w.isdigit()) and w not in STOP}


def scan_ammareal(conn, client, stats, found, market=None):
    src = "ammareal"
    method = "Dernier sitemap catalogue (nouveaux articles) + fiche JSON-LD (gtin13)"
    if not source_available(conn, src):
        return
    try:
        last_id = cursor(conn, src)
        items = shops.fetch_ammareal_new(client, last_id)
        if last_id is None and items:
            items = items[-400:]            # premier passage : on part des 400 derniers articles
        refs = conn.execute("SELECT * FROM book_refs").fetchall()
        ref_words = [_title_words(r["title"]) for r in refs]
        candidates = []
        for item_id, slug, url in items:
            i = slug_matches_ref(slug, [w if len(w) >= 2 else set() for w in ref_words])
            m = market.match(slug.replace("-", " "), min_words=3) if market else None
            if i is not None:
                candidates.append((0, url, refs[i]))
            elif m:
                candidates.append((1, url, m))
            elif SIGNAL_SLUG.search(slug):
                candidates.append((2, url, None))
        fetched = 0
        for _, url, ref in sorted(candidates, key=lambda c: c[0]):
            if fetched >= PAGES_PER_SOURCE or client.time_left() < 15:
                break
            o = shops.parse_product_jsonld(client.get(url).text, src)
            fetched += 1
            if not o or not o.get("available"):
                continue
            exact = ref_for(conn, o.get("isbn"))
            if isinstance(ref, dict):           # correspondance avec une annonce de spécialiste
                m = market.match(o.get("title"), None, year_of(o.get("publisher")))
                a = m and market_alert(o, m)
                if a:
                    found.append(a)
                continue
            if exact:                       # ISBN exact = même édition que la référence
                stats["ref_hits"] += 1
                alert = evaluate(conn, o, exact)
                if alert:
                    found.append(alert)
            elif o.get("isbn"):
                stats.setdefault("pool", []).append(o)
            if not exact and ref is None:   # découverte : signaux bibliophiliques
                a = assess({"title": o["title"], "price": o["price"], "shipping": None,
                            "condition": o.get("condition")}, {"mode": "opportunity"})
                if a.priority in ("P1", "P2"):
                    found.append({"kind": "decouverte", "priority": a.priority, "offer": o, "ref": None,
                                  "assessment": a, "new_stock": True})
        stats["offers_seen"] += len(items)
        new_last = max([i[0] for i in items], default=last_id)
        row = source_get(conn, src)
        source_update(conn, src, method, status="ok", last_run=_ts(), last_ok=_ts(), last_error=None,
                      offers_total=(row["offers_total"] if row else 0) + len(items), cursor=json.dumps(new_last))
    except SourceBlocked as exc:
        source_update(conn, src, method, status="bloque", last_run=_ts(), last_error=str(exc), blocked_until=_ts(24))
        stats["errors"].append(str(exc))
    except (OutOfTime, RobotsDisallowed) as exc:
        source_update(conn, src, method, last_run=_ts(), last_error=str(exc))


# ---------- marché des spécialistes (viaLibri) ----------
VIALIBRI_PER_RUN = 50           # fiches viaLibri lues par passage (Crawl-delay 2 s respecté)
MARKET_MIN_EUR = 40.0           # en dessous, ce n'est pas un livre « recherché » pour nous
MARKET_RATIO = 3.0              # le spécialiste doit afficher au moins 3 fois le prix du généraliste
NOISE = STOP | {"edition", "originale", "first", "signed", "signe", "signee", "dedicace", "envoi", "auteur", "eo",
                "tirage", "numerote", "limited", "rare", "book", "livre", "vintage", "dos", "rouge", "bleu",
                "couverture", "rigide", "souple", "francais", "french", "tbe", "bon", "etat", "tres", "near", "fine",
                "hardcover", "paperback", "broche", "relie", "copy", "exemplaire", "printing", "print", "vol",
                "par", "from", "with", "illustre", "illustrations", "complete", "set", "lot", "ancien", "old"}


def keywords(text: str) -> set[str]:
    return {w for w in re.findall(r"[a-z]+", fold(text or "")) if len(w) >= 3 and w not in NOISE}


def collect_vialibri(conn, client, stats):
    """Lit le sitemap d'archive de la veille et quelques fiches par passage."""
    src = "vialibri"
    method = "Sitemap d'archive quotidien + fiches /years/books (JSON-LD), Crawl-delay 2 s"
    if not source_available(conn, src):
        return
    state = cursor(conn, src, {}) or {}
    yesterday = (datetime.now(timezone.utc) - timedelta(days=1)).strftime("%Y-%m-%d")
    # Jour à lire : la veille en priorité ; une fois traitée, on remonte l'archive jour par jour
    # (jusqu'à un an) pour constituer la base sans attendre.
    if state.get("newest") != yesterday:
        day, state = yesterday, {"newest": yesterday}
    elif state.get("pos", 0) >= len(state.get("todo", [])):
        prev = datetime.strptime(state["day"], "%Y-%m-%d") - timedelta(days=1)
        oldest = datetime.now() - timedelta(days=365)
        day = prev.strftime("%Y-%m-%d") if prev > oldest else None
    else:
        day = state["day"]
    rates = pricegap.eur_rates(conn)
    if day is None:
        return
    try:
        if state.get("day") != day:
            urls = vialibri.parse_sitemap(client.get(f"{vialibri.BASE}/sitemap-archive-{day}.xml").text)
            todo = [u for u in urls if vialibri.interesting(u)]
            # les mentions bibliophiliques d'abord
            todo.sort(key=lambda u: not vialibri.SIGNAL.search(u.rsplit("/", 1)[-1]))
            state = {"newest": state.get("newest", yesterday), "day": day, "todo": todo, "pos": 0,
                     "listed": len(urls)}
        added = 0
        while state["pos"] < len(state["todo"]) and added < VIALIBRI_PER_RUN and client.time_left() > 25:
            url = state["todo"][state["pos"]]
            state["pos"] += 1
            if conn.execute("SELECT 1 FROM market_refs WHERE url=?", (url,)).fetchone():
                continue
            b = vialibri.parse_book(client.get(url).text)
            added += 1
            if not b:
                continue
            price_eur = pricegap.to_eur(b["price"], b["currency"], rates)
            if price_eur is None or price_eur < MARKET_MIN_EUR:
                continue
            conn.execute(
                "INSERT OR IGNORE INTO market_refs(source, url, title, author, year, price, currency, price_eur,"
                " site, seller, country, isbn, keywords, seen_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (src, url, b["title"], b["author"], b["year"], b["price"], b["currency"], price_eur, b["site"],
                 b["seller"], b["country"], pricegap.normalize_isbn(b.get("isbn") or ""),
                 " ".join(sorted(keywords(b["title"]) | keywords(b["author"]))), db.now()))
            conn.commit()
            stats["market_new"] = stats.get("market_new", 0) + 1
        total = conn.execute("SELECT COUNT(*) FROM market_refs").fetchone()[0]
        source_update(conn, src, method, status="ok", last_run=_ts(), last_ok=_ts(), last_error=None,
                      refs_total=total, cursor=json.dumps(state))
    except SourceBlocked as exc:
        source_update(conn, src, method, status="bloque", last_run=_ts(), last_error=str(exc), blocked_until=_ts(24))
        stats["errors"].append(str(exc))
    except (OutOfTime, RobotsDisallowed) as exc:
        source_update(conn, src, method, last_run=_ts(), last_error=str(exc), cursor=json.dumps(state))


class MarketIndex:
    """Index inversé mot -> annonces de spécialistes, pour rapprocher des titres."""
    def __init__(self, conn):
        self.refs = [dict(r) for r in conn.execute("SELECT * FROM market_refs").fetchall()]
        self.by_word: dict[str, list[int]] = {}
        for i, r in enumerate(self.refs):
            r["kw"] = set((r["keywords"] or "").split())
            for w in r["kw"]:
                self.by_word.setdefault(w, []).append(i)

    def match(self, title: str, author: str | None = None, year: int | None = None, min_words=2):
        """Renvoie l'annonce spécialiste qui correspond au titre du généraliste, ou None.
        Règle : presque tous les mots du titre court se retrouvent dans le titre du spécialiste,
        l'auteur aussi s'il est connu, et l'année ne contredit pas (édition différente)."""
        words = keywords(title)
        if len(words) < min_words or not self.refs:
            return None
        cands = {i for w in words for i in self.by_word.get(w, [])}
        best = None
        for i in cands:
            r = self.refs[i]
            common = words & r["kw"]
            if len(common) < max(min_words, round(0.8 * len(words))):
                continue
            if author:
                surname = [w for w in keywords(author) if len(w) >= 4]
                if surname and not (set(surname) & r["kw"]):
                    continue
            if year and r["year"] and abs(year - r["year"]) > 2:
                continue
            if best is None or len(common) > len(best[1]):
                best = (r, common)
        return best[0] if best else None


def market_alert(offer, market) -> dict | None:
    price = offer.get("price")
    if price is None or price > pricegap.BUDGET_MAX:
        return None
    if market["price_eur"] < max(MARKET_MIN_EUR, MARKET_RATIO * price):
        return None
    if pricegap.net_margin(market["price_eur"], price) < pricegap.MIN_NET_MARGIN:
        return None
    return {"kind": "marche_specialiste", "priority": "P3", "offer": offer, "ref": None, "market": market,
            "new_stock": True}


def year_of(text) -> int | None:
    m = re.search(r"\b(1[5-9]\d\d|20[0-2]\d)\b", str(text or ""))
    return int(m.group(1)) if m else None


# ---------- découverte par écart eBay ----------
DISCOVERY_MIN_PCT, DISCOVERY_MIN_EUR = 50.0, pricegap.MIN_NET_MARGIN
EBAY_DISCOVERY_PER_RUN = 25     # 25 recherches eBay FR par passage, 12 passages/jour = 300 appels/jour
INTEREST_TAGS = re.compile(r"bd|bande|manga|comics|art|photo|beaux livres|collection|ancien|esot", re.I)


def discovery_priority(o) -> int:
    """Plus le score est haut, plus l'article mérite une recherche eBay (quota limité)."""
    score = 0
    if o.get("year") and o["year"] < 2005:
        score += 2
    if any(INTEREST_TAGS.search(t) for t in o.get("tags") or []):
        score += 2
    if SIGNAL_SLUG.search(fold(o.get("title") or "").replace(" ", "-")):
        score += 3
    if (o.get("price") or 0) >= 3:
        score += 1
    return score


def discover_with_ebay(conn, ebay, pool, stats, found, rates=None):
    """Moteur B sans base préalable : l'article d'un généraliste est comparé aux offres
    eBay du MÊME ISBN. Gros écart = alerte, et la référence entre dans la base."""
    if not ebay or not pool:
        return
    rates = rates or pricegap.eur_rates(conn)
    seen, checked = set(), 0
    for o in sorted(pool, key=discovery_priority, reverse=True):
        if checked >= EBAY_DISCOVERY_PER_RUN or o["isbn"] in seen:
            continue
        seen.add(o["isbn"])
        if conn.execute("SELECT 1 FROM price_watches WHERE key=?", (f"isbn:{o['isbn']}",)).fetchone():
            continue                    # déjà comparé lors d'un passage précédent
        label = " · ".join(x for x in (o.get("title"), o.get("author")) if x)[:120]
        wid, _ = pricegap.add_watch(conn, o["isbn"], origin="decouverte", label=label)
        # découverte sans base : on exige un écart plus net (pas de livres ordinaires)
        conn.execute("UPDATE price_watches SET min_gap_pct=?, min_gap_eur=? WHERE id=?",
                     (DISCOVERY_MIN_PCT, DISCOVERY_MIN_EUR, wid))
        watch = conn.execute("SELECT * FROM price_watches WHERE id=?", (wid,)).fetchone()
        errors: list[str] = []
        ebay_found = pricegap.ebay_offers(ebay, watch, ["EBAY_FR"], rates, errors)
        checked += 1
        if errors:
            stats["errors"].extend(e for e in errors if e not in stats["errors"])
            if any("OAuth" in e or "401" in e for e in errors):
                return                  # clés eBay refusées : inutile de continuer
        shop = {**o, "offer_id": str(o["offer_id"]), "total_eur": o["price"], "kind": "affiche"}
        pricegap.save_offers(conn, wid, ebay_found + [shop])
        conn.execute("UPDATE price_watches SET last_checked=? WHERE id=?", (db.now(), wid))
        conn.commit()
        gap = pricegap.compute_gap(pricegap.active_offers(conn, wid), watch["min_gap_pct"], watch["min_gap_eur"])
        pricegap.record_gap(conn, wid, gap)
        if not gap.priority:
            # rien d'intéressant : on garde la trace (pas de 2e recherche) sans re-contrôle eBay
            conn.execute("UPDATE price_watches SET active=0 WHERE id=?", (wid,))
            conn.commit()
        if gap.priority and gap.cheapest["source"] == o["source"]:
            upsert_ref(conn, {"isbn": o["isbn"], "title": o.get("title"), "author": o.get("author"),
                              "year": o.get("year"), "category": "Livre"}, "ecart_ebay")
            found.append({"kind": "ecart", "priority": gap.priority, "offer": o,
                          "ref": ref_for(conn, o["isbn"]), "gap": gap, "new_stock": True})
    stats["ebay_checked"] = stats.get("ebay_checked", 0) + checked


# ---------- Telegram ----------
PRIO = {"P1": "🔴 P1 · opportunité forte", "P2": "🟠 P2 · opportunité intéressante",
        "P3": "🟡 P3 · titre recherché à petit prix, à vérifier"}
SOURCE_NAME = {"ammareal": "Ammareal", "bouquinerie-du-sart": "Bouquinerie du Sart",
               "bourse-aux-livres": "La Bourse aux Livres", "momox": "Momox (sa boutique eBay)",
               "leboncoin": "Leboncoin (ton alerte e-mail)", "chasse-aux-livres": "Chasse aux Livres (ton alerte)"}


def format_alert(a: dict) -> str:
    o, ref, gap = a["offer"], a.get("ref"), a.get("gap")
    title = (ref["title"] if ref else None) or o.get("title")
    author = (ref["author"] if ref else None) or o.get("author") or "non précisé"
    lines = [f"<b>{PRIO.get(a['priority'], a['priority'])}</b>"
             + (" · 🆕 nouveau en stock" if a.get("new_stock") else ""),
             f"<b>{esc(title)}</b>", f"Auteur : {esc(author)}"]
    if ref and a["kind"] == "titre_ref":
        ed = " · ".join(str(x) for x in (ref["publisher"], ref["year"], ref["format"]) if x)
        lines += [f"Annonce : « {esc(o.get('title') or '')} »",
                  f"Référence rapprochée : ISBN {ref['isbn']} · {esc(ed or 'édition non précisée')} "
                  "(rapprochement par le titre : édition à confirmer)"]
    elif ref:
        ed = " · ".join(str(x) for x in (ref["publisher"], ref["year"], ref["format"]) if x)
        lines += [f"ISBN : {ref['isbn']} (édition exacte : ISBN identique)", f"Édition : {esc(ed or 'non précisée')}"]
    elif o.get("isbn"):
        lines.append(f"ISBN : {o['isbn']}")
    lines += [f"Prix d'achat : <b>{o['price']:.2f} €</b> · {esc(o.get('condition') or 'état non précisé')}",
              f"Frais : port inclus ({o['shipping']:.2f} € vers la France)" if o.get("shipping") is not None
              else "Frais : port non inclus (à vérifier sur le site)"]
    mk = a.get("market")
    if a.get("value"):
        lines += [f"Valeur de référence : médiane {a['value']:.2f} € sur {a['n_values']} prix affichés connus "
                  "pour cette référence (eBay, Chasse aux Livres, tes saisies), pas des ventes conclues",
                  f"<b>Marge nette possible : {pricegap.net_margin(a['value'], o['price']):.2f} €</b> SI c'est la "
                  f"même édition (hypothèse {pricegap.RESALE_FEE_RATE:.0%} de frais de revente)"]
    elif mk:
        lines += [f"Prix chez un spécialiste : {mk['price_eur']:.2f} € ({esc(mk['site'] or 'viaLibri')}"
                  f"{', ' + mk['country'] if mk['country'] else ''}) pour « {esc((mk['title'] or '')[:90])} »"
                  + (f", édition {mk['year']}" if mk["year"] else ""),
                  "Ce prix est affiché, pas vendu ; l'édition et l'état peuvent différer",
                  f"Marge nette possible : {pricegap.net_margin(mk['price_eur'], o['price']):.2f} € "
                  f"SI c'est la même édition (hypothèse {pricegap.RESALE_FEE_RATE:.0%} de frais de revente)"]
    elif gap and gap.reference:
        lines += [f"Prix comparables : médiane {gap.reference:.2f} € sur {gap.n_offers - 1} offres affichées "
                  "(pas des ventes conclues)",
                  f"<b>Marge nette estimée : {gap.net_margin:.2f} €</b> (écart {gap.gap_pct:.0f} %, "
                  f"hypothèse {pricegap.RESALE_FEE_RATE:.0%} de frais de revente, port d'achat à vérifier)"]
    else:
        lines += ["Prix comparables : pas encore assez d'offres mesurées",
                  "Marge : non calculable (aucune estimation inventée)"]
    if a["kind"] == "titre_ref":
        conf = "moyenne : titre et auteur identiques à une référence de la base, édition à confirmer"
    elif a["kind"] == "marche_specialiste":
        conf = "faible à moyenne : rapprochement par titre et auteur, édition à confirmer"
    elif a["kind"] == "ecart":
        conf = "bonne : ISBN identique, écart mesuré"
    elif a["kind"] == "reference_bas_prix":
        conf = "moyenne : édition exacte, mais valeur de marché non mesurée"
    else:
        conf = "faible : référence inconnue, signaux dans le titre seulement"
    lines.append(f"Confiance : {conf}")
    if ref:
        why = []
        if ref["signal"] == "recherche":
            why.append("épuisé et parmi les plus recherchés sur Chasse aux Livres"
                       + (f" (rang {ref['best_rank']} de sa liste)" if ref["best_rank"] else ""))
        elif ref["signal"] == "ecart_ebay":
            why.append("non documentée : repérée par l'écart avec les offres eBay du même ISBN")
        if ref["publisher_price"]:
            why.append(f"prix éditeur d'origine {ref['publisher_price']:.2f} €")
        lines.append("Rareté : " + esc(" · ".join(why) or "référence de la base"))
    elif mk:
        lines.append("Rareté : titre proposé par les libraires spécialisés (archive viaLibri)")
    elif a.get("assessment"):
        lines.append("Signaux : " + esc(" · ".join(a["assessment"].reasons)))
    lines += [f"Source : {esc(SOURCE_NAME.get(o['source'], o['source']))}",
              f"Détecté : {datetime.now(timezone.utc).strftime('%d/%m/%Y %H:%M')} UTC",
              "<b>À vérifier :</b> état réel, complétude, frais de port"
              + (" · comparer les prix sur la fiche Chasse aux Livres" if ref and ref["source_url"] else "")]
    return "\n".join(lines)


def alert_buttons(a: dict):
    rows = [[{"text": "🔗 Ouvrir l'annonce", "url": a["offer"]["url"]}]]
    if a.get("ref") and a["ref"]["source_url"]:
        rows.append([{"text": "📊 Comparer sur Chasse aux Livres", "url": a["ref"]["source_url"]}])
    if a.get("market"):
        rows.append([{"text": "📚 Voir l'annonce du spécialiste", "url": a["market"]["url"]}])
    return rows


def send_alerts(conn, found, tg, chat_id, stats):
    if tg and not chat_id:
        # Chat Telegram inconnu : on n'enregistre rien, l'alerte repartira au passage suivant.
        stats["errors"].append("Chat Telegram inconnu : envoie /start au bot (alertes gardées en attente)")
        return
    order = {"P1": 0, "P2": 1, "P3": 2}
    for a in sorted(found, key=lambda a: order.get(a["priority"], 9))[:MAX_ALERTS]:
        o = a["offer"]
        key = f"{o['source']}:{o['offer_id']}:{a['kind']}"
        if conn.execute("SELECT 1 FROM intel_alerts WHERE key=?", (key,)).fetchone():
            continue
        text = format_alert(a)
        msg_id = None
        if tg and chat_id:
            try:
                msg_id = tg.send_alert(chat_id, text, o.get("image_url"), alert_buttons(a)).get("message_id")
            except TelegramError as exc:
                stats["errors"].append(f"Alerte {key} : {exc}")
                continue
        else:
            print("-" * 60 + "\n" + text)
        conn.execute("INSERT INTO intel_alerts(key, kind, priority, isbn, telegram_message_id, sent_at)"
                     " VALUES(?,?,?,?,?,?)", (key, a["kind"], a["priority"], o.get("isbn"), msg_id, db.now()))
        conn.commit()
        stats["alerts"] += 1


# ---------- passage complet ----------
def run(conn, tg=None, chat_id=None, time_budget=150.0, client=None, ebay=None) -> dict:
    stats = {"refs_seen": 0, "refs_new": 0, "offers_seen": 0, "ref_hits": 0, "alerts": 0, "errors": []}
    client = client or PoliteClient(min_delay=3.0, time_budget=time_budget)
    found: list[dict] = []
    refresh_knowledge_base(conn, client, stats)
    collect_vialibri(conn, client, stats)
    market = MarketIndex(conn)
    log.info("Marché spécialistes : %d annonce(s) en base", len(market.refs))
    for r in sorted(market.refs, key=lambda r: -r["price_eur"])[:15]:
        log.info("  %8.2f € · %s · %s · %s · %s", r["price_eur"], (r["title"] or "")[:70], r["author"] or "?",
                 r["year"] or "?", r["site"] or "")
    for scan in (scan_bourse, scan_ammareal, scan_sart):
        if client.time_left() > 20:
            before = (stats["offers_seen"], stats["ref_hits"], len(found))
            scan(conn, client, stats, found, market)
            log.info("%s : %d offre(s) lue(s), %d sur une référence, %d alerte(s) candidate(s)",
                     scan.__name__.replace("scan_", ""), stats["offers_seen"] - before[0],
                     stats["ref_hits"] - before[1], len(found) - before[2])
    for row in conn.execute("SELECT source, status, last_error FROM source_state").fetchall():
        log.info("Source %s : %s %s", row["source"], row["status"], row["last_error"] or "")
    try:
        discover_with_ebay(conn, ebay, stats.pop("pool", []), stats, found)
    except Exception as exc:  # noqa: BLE001 - la découverte ne doit jamais casser le passage
        log.exception("Découverte eBay")
        stats["errors"].append(f"Découverte eBay : {exc}")
    stats.pop("pool", None)
    send_alerts(conn, found, tg, chat_id, stats)
    stats["requests"] = client.requests
    return stats


def status_report(conn) -> str:
    """Commande /sources : état réel de chaque source (rien d'inventé)."""
    rows = conn.execute("SELECT * FROM source_state ORDER BY source").fetchall()
    refs = conn.execute("SELECT COUNT(*) FROM book_refs").fetchone()[0]
    lines = [f"<b>Base de connaissances :</b> {refs} références"]
    icon = {"ok": "🟢", "bloque": "🔴", "erreur": "🟠", "jamais": "⚪"}
    for r in rows:
        last = (r["last_ok"] or "jamais")[:16].replace("T", " ")
        lines.append(f"{icon.get(r['status'], '⚪')} <b>{esc(r['source'])}</b> · dernier succès {last}"
                     + (f" · {r['refs_total']} réf." if r["refs_total"] else "")
                     + (f" · {r['offers_total']} offres lues" if r["offers_total"] else "")
                     + (f"\n   ⚠️ {esc(r['last_error'][:150])}" if r["last_error"] else ""))
    return "\n".join(lines)
