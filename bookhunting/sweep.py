"""Balayage complet de la base ISBN, à la demande (« chasse immédiate »).

Le passage automatique ne contrôle qu'une petite partie de la base à chaque fois. Ici on
interroge TOUTES les références d'un coup, sur toutes les sources lisibles légalement :

| Source               | Méthode (rien n'est contourné)                                  |
|----------------------|-----------------------------------------------------------------|
| eBay (FR, BE, DE...) | API officielle Browse, recherche par ISBN (gtin), livrable en FR |
|   dont Momox         | sa boutique eBay est incluse dans la recherche par ISBN          |
| Bouquinerie du Sart  | sitemap produits (EAN dans l'URL) puis fiche JSON-LD             |
| La Bourse aux Livres | fiche Shopify publique /products/<ISBN>.json                     |
| Ammareal             | sitemaps catalogue (titre) puis fiche JSON-LD (gtin13 exact)     |

Deux temps, pour ne pas bloquer le bot pendant la collecte :
1. `collect` (long, sans écrire la base) : offres de chaque ISBN -> fichier JSON ;
2. `apply` (quelques secondes, verrou de la base) : offres enregistrées, écarts calculés,
   alertes Telegram avec les règles d'Aline (même ISBN, 3 comparables, marge ≥ 30 % et ≥ 10 €,
   achat ≤ 200 €).
"""
from __future__ import annotations

import argparse
import csv
import json
import logging
import re
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from . import db, isbnbase, pricegap
from .config import Settings
from .polite import OutOfTime, PoliteClient, RobotsDisallowed, SourceBlocked
from .scoring import fold
from .sources import shops
from .sources.ebay import EbayClient, EbayError
from .telegram import Telegram, TelegramError

log = logging.getLogger(__name__)

MARKETPLACES = ["EBAY_FR", "EBAY_BE", "EBAY_DE", "EBAY_IT", "EBAY_ES"]
EBAY_RESERVE = 600              # appels laissés au bot automatique pour le reste de la journée
RATE_URL = "https://api.ebay.com/developer/analytics/v1_beta/rate_limit/"
AMMAREAL_MAX_PAGES = 900
STOP = {"tome", "edition", "volume", "les", "des", "une", "aux", "pour", "dans", "avec", "sur", "par", "the",
        "and", "est", "qui", "que", "son", "ses", "mon", "nos", "vol"}


# ---------- références à balayer ----------
def load_refs(conn=None, csv_path: Path = isbnbase.BASE_CSV) -> dict[str, dict]:
    """{isbn: {title, author}} : base d'Aline + tous les suivis par ISBN actifs du bot."""
    refs: dict[str, dict] = {}
    if csv_path.exists():
        for r in isbnbase.read_base(csv_path):
            isbn = pricegap.normalize_isbn(r.get("ISBN") or "")
            if isbn:
                refs[isbn] = {"title": r.get("Titre") or "", "author": r.get("Auteur") or ""}
    if conn is not None:
        try:
            for w in conn.execute("SELECT isbn, label FROM price_watches WHERE isbn IS NOT NULL AND active=1"):
                refs.setdefault(w["isbn"], {"title": (w["label"] or "").split(" · ")[0], "author": ""})
        except Exception:  # noqa: BLE001 - base absente ou ancienne : la base CSV suffit
            pass
    return refs


# ---------- eBay ----------
def ebay_remaining(ebay: EbayClient) -> int | None:
    """Appels Browse restants aujourd'hui (API Analytics d'eBay), ou None si inconnu."""
    try:
        r = ebay.http.get(RATE_URL, params={"api_name": "browse", "api_context": "buy"}, timeout=30,
                          headers={"Authorization": f"Bearer {ebay.token()}"})
        if r.status_code != 200:
            log.info("Quota eBay illisible (%s)", r.status_code)
            return None
        best = None
        for lim in r.json().get("rateLimits", []):
            for res in lim.get("resources", []):
                if "search" in (res.get("name") or "") or best is None:
                    for rate in res.get("rates", []):
                        if rate.get("remaining") is not None:
                            best = rate["remaining"]
        return best
    except Exception as exc:  # noqa: BLE001
        log.info("Quota eBay illisible : %s", exc)
        return None


def collect_ebay(ebay: EbayClient, isbns: list[str], budget: int, marketplaces=MARKETPLACES,
                 deadline: float | None = None) -> tuple[dict, dict]:
    """Par vagues : tous les ISBN sur eBay FR, puis BE, DE... tant que le budget d'appels le permet.
    Renvoie ({isbn: [offres]}, {isbn: [pays interrogés]})."""
    offers: dict[str, list] = {}
    queried: dict[str, list] = {}
    seen_items: dict[str, set] = {}
    for mkt in marketplaces:
        for isbn in isbns:
            if ebay.calls >= budget or (deadline and time.monotonic() > deadline):
                return offers, queried
            try:
                items = ebay.search(None, mkt, category_ids="", gtin=isbn, deliver_to="FR", sort=None, limit=50)
            except EbayError as exc:
                log.warning("eBay %s %s : %s", mkt, isbn, str(exc)[:160])
                if "OAuth" in str(exc):
                    return offers, queried
                continue
            queried.setdefault(isbn, []).append(mkt)
            for it in items:
                iid = it.get("external_id")
                # un même objet eBay sort sur plusieurs pays : compté une seule fois
                if not iid or iid in seen_items.setdefault(isbn, set()) or it.get("price") is None:
                    continue
                if it.get("buying_option") == "AUCTION":
                    continue
                seen_items[isbn].add(iid)
                offers.setdefault(isbn, []).append({
                    "source": f"ebay:{mkt}", "offer_id": iid, "title": it["title"], "url": it["url"],
                    "image_url": it.get("image_url"), "price": it["price"], "shipping": it.get("shipping"),
                    "currency": it.get("currency"), "condition": it.get("condition"), "seller": it.get("seller")})
        log.info("eBay %s fait : %d appels, %d ISBN avec offres", mkt, ebay.calls, len(offers))
    return offers, queried


# ---------- boutiques ----------
def _shop_offer(o: dict) -> dict:
    return {"source": o["source"], "offer_id": str(o["offer_id"]), "title": o.get("title"), "url": o.get("url"),
            "image_url": o.get("image_url"), "price": o["price"], "shipping": o.get("shipping"),
            "currency": o.get("currency") or "EUR", "condition": o.get("condition")}


def collect_sart(client: PoliteClient, isbns: set[str]) -> tuple[dict, set]:
    offers: dict[str, list] = {}
    index = shops.fetch_sart_index(client)
    matches = [(i, u) for i, u in index.items() if i in isbns]
    log.info("Bouquinerie du Sart : catalogue %d livres, %d de ta base", len(index), len(matches))
    checked = set()
    for isbn, url in matches:
        o = shops.parse_product_jsonld(client.get(url).text, "bouquinerie-du-sart")
        checked.add(isbn)
        if o and o.get("isbn") == isbn and o.get("available") and o.get("price"):
            offers.setdefault(isbn, []).append(_shop_offer(o))
    return offers, set(isbns) if len(checked) == len(matches) else checked


def collect_bourse(client: PoliteClient, isbns: list[str]) -> tuple[dict, set]:
    offers: dict[str, list] = {}
    checked = set()
    for isbn in isbns:
        r = client.get(f"{shops.BOURSE}/products/{isbn}.json")
        checked.add(isbn)
        if r.status_code != 200:
            continue
        try:
            product = r.json().get("product")
        except ValueError:
            continue
        for o in shops.parse_bourse_products({"products": [product] if product else []}):
            if o.get("isbn") == isbn:
                offers.setdefault(isbn, []).append(_shop_offer(o))
    return offers, checked


def title_words(title: str) -> set[str]:
    main = re.split(r"\s+-\s+|:|\(", title or "")[0]
    return {w for w in re.findall(r"[a-z0-9]+", fold(main)) if (len(w) >= 3 or w.isdigit()) and w not in STOP}


def collect_ammareal(client: PoliteClient, refs: dict[str, dict], max_pages=AMMAREAL_MAX_PAGES) -> dict:
    """Pas de recherche par ISBN autorisée : on parcourt les sitemaps catalogue, on garde les
    fiches dont le titre contient tous les mots d'un titre de la base, puis on exige le gtin13 exact."""
    offers: dict[str, list] = {}
    index = client.get(f"{shops.AMMAREAL}/sitemaps/0-sitemap-index.xml").text
    cats = re.findall(r"<loc>([^<]*3-sitemap-catalog-p\d+\.xml)</loc>", index)
    words = {isbn: title_words(r["title"]) for isbn, r in refs.items()}
    by_word: dict[str, list] = {}
    for isbn, ws in words.items():
        if len(ws) >= 2:
            by_word.setdefault(min(ws, key=len), []).append(isbn)
    candidates = []
    for u in cats:
        for item_id, slug, url in shops.parse_ammareal_sitemap(client.get(u).text):
            sw = set(slug.split("-"))
            for w in sw & by_word.keys():
                for isbn in by_word[w]:
                    if words[isbn] <= sw:
                        candidates.append((-len(words[isbn]), url, isbn))
    log.info("Ammareal : %d sitemaps, %d fiche(s) candidate(s) par le titre", len(cats), len(candidates))
    seen = set()
    fetched = 0
    for _, url, isbn in sorted(candidates):
        if url in seen or fetched >= max_pages:
            continue
        seen.add(url)
        o = shops.parse_product_jsonld(client.get(url).text, "ammareal")
        fetched += 1
        if o and o.get("isbn") in refs and o.get("available") and o.get("price"):
            offers.setdefault(o["isbn"], []).append(_shop_offer(o))
    log.info("Ammareal : %d fiche(s) lue(s), %d ISBN exact(s) en stock", fetched, len(offers))
    return offers


def _guard(name, fn, *args):
    """Une boutique bloquée ou interdite s'arrête proprement : rien n'est contourné."""
    t0 = time.monotonic()
    try:
        res = fn(*args)
        log.info("%s terminé en %.0f min", name, (time.monotonic() - t0) / 60)
        return res, None
    except (SourceBlocked, RobotsDisallowed, OutOfTime) as exc:
        log.warning("%s arrêté : %s", name, exc)
        return None, str(exc)
    except Exception as exc:  # noqa: BLE001
        log.exception("%s en erreur", name)
        return None, f"{name} : {exc}"


def collect(settings: Settings, out: Path, minutes: float = 140, ebay_max: int | None = None) -> dict:
    conn = db.connect(settings.db_path) if settings.db_path.exists() else None
    refs = load_refs(conn)
    isbns = sorted(refs)
    log.info("Balayage de %d ISBN", len(isbns))
    budget_s = minutes * 60
    deadline = time.monotonic() + budget_s
    result = {"started": db.now(), "n_isbn": len(isbns), "offers": {}, "checked": {}, "errors": []}
    lock = threading.Lock()

    def merge(offers: dict, checked: dict):
        with lock:
            for isbn, lst in (offers or {}).items():
                result["offers"].setdefault(isbn, []).extend(lst)
            for isbn, srcs in (checked or {}).items():
                result["checked"].setdefault(isbn, []).extend(srcs)

    def run_ebay():
        try:
            ebay = EbayClient(settings.ebay_client_id, settings.ebay_client_secret)
        except EbayError as exc:
            result["errors"].append(str(exc))
            return
        remaining = ebay_remaining(ebay)
        budget = (remaining - EBAY_RESERVE) if remaining is not None else 3000
        if ebay_max:
            budget = min(budget, ebay_max)
        log.info("eBay : %s appels restants aujourd'hui, budget du balayage %d", remaining, budget)
        offers, queried = collect_ebay(ebay, isbns, max(budget, 0), deadline=deadline)
        result["ebay_calls"] = ebay.calls
        merge(offers, {i: [f"ebay:{m}" for m in ms] for i, ms in queried.items()})

    def run_shop(name, src, fn, *args):
        res, err = _guard(name, fn, *args)
        if err:
            result["errors"].append(err)
        if res is None:
            return
        if isinstance(res, tuple):
            offers, checked = res
            merge(offers, {i: [src] for i in checked})
        else:
            merge(res, {})

    client = lambda: PoliteClient(min_delay=3.0, time_budget=budget_s)  # noqa: E731
    with ThreadPoolExecutor(max_workers=4) as pool:
        futs = [pool.submit(run_ebay),
                pool.submit(run_shop, "Bouquinerie du Sart", "bouquinerie-du-sart", collect_sart, client(), set(isbns)),
                pool.submit(run_shop, "La Bourse aux Livres", "bourse-aux-livres", collect_bourse, client(), isbns),
                pool.submit(run_shop, "Ammareal", "ammareal", collect_ammareal, client(), refs)]
        for f in futs:
            f.result()
    result["finished"] = db.now()
    result["refs"] = refs
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(result, ensure_ascii=False), encoding="utf-8")
    n_off = sum(len(v) for v in result["offers"].values())
    log.info("Collecte finie : %d offres sur %d ISBN · appels eBay %s · erreurs %s",
             n_off, len(result["offers"]), result.get("ebay_calls"), result["errors"])
    return result


# ---------- application : base, écarts, alertes ----------
SHOP_NAMES = {"ammareal": "Ammareal", "bouquinerie-du-sart": "Bouquinerie du Sart",
              "bourse-aux-livres": "La Bourse aux Livres"}


def apply(conn, data: dict, tg=None, chat_id=None, max_alerts: int = 30, report: Path | None = None) -> dict:
    rates = pricegap.eur_rates(conn)
    stats = {"isbn": 0, "with_offers": 0, "computable": 0, "alerts": 0, "candidates": 0}
    rows, candidates = [], []
    refs = data.get("refs", {})
    for isbn in sorted(set(data["offers"]) | set(data["checked"])):
        stats["isbn"] += 1
        ref = refs.get(isbn, {})
        label = " · ".join(x for x in (ref.get("title"), ref.get("author")) if x)[:120] or isbn
        wid, _ = pricegap.add_watch(conn, isbn, origin="balayage", label=label)
        raw = data["offers"].get(isbn, [])
        offers = []
        for o in raw:
            total = pricegap.to_eur((o["price"] or 0) + (o.get("shipping") or 0), o.get("currency"), rates)
            if total is not None:
                offers.append({**o, "total_eur": total, "kind": "affiche"})
        checked = tuple(data["checked"].get(isbn, []))
        pricegap.save_offers(conn, wid, offers, deactivate_missing=bool(checked), queried=checked or ("ebay:",))
        conn.execute("UPDATE price_watches SET last_checked=? WHERE id=?", (db.now(), wid))
        if offers:
            stats["with_offers"] += 1
        watch = conn.execute("SELECT * FROM price_watches WHERE id=?", (wid,)).fetchone()
        gap = pricegap.compute_gap(pricegap.active_offers(conn, wid), watch["min_gap_pct"], watch["min_gap_eur"])
        if gap.reference:
            stats["computable"] += 1
        c = gap.cheapest or {}
        rows.append({"isbn": isbn, "titre": ref.get("title", ""), "auteur": ref.get("author", ""),
                     "offres": gap.n_offers, "moins_cher_eur": c.get("total_eur"),
                     "moins_cher_chez": pricegap.platform_name(c["source"]) if c else "",
                     "valeur_mediane_eur": gap.reference,
                     "marge_nette_eur": gap.net_margin,
                     "marge_pct": pricegap.margin_pct(gap.reference, c["total_eur"]) if gap.reference and c else None,
                     "priorite": gap.priority or "", "lien": c.get("url", ""),
                     "remarque": " ; ".join(gap.reasons)})
        if pricegap.should_alert(conn, wid, gap):
            candidates.append((gap.net_margin or 0, wid, watch, gap))
    conn.commit()
    stats["candidates"] = len(candidates)
    for _, wid, watch, gap in sorted(candidates, key=lambda c: -c[0])[:max_alerts]:
        gid = pricegap.record_gap(conn, wid, gap)
        text = f"📊 #E{wid} · " + pricegap.format_gap_alert(watch, gap)
        if tg and chat_id:
            try:
                msg = tg.send_alert(chat_id, text, gap.cheapest.get("image_url"), pricegap.gap_buttons(watch, gap))
                conn.execute("UPDATE price_gaps SET alerted=1, telegram_message_id=? WHERE id=?",
                             (msg.get("message_id"), gid))
                conn.commit()
                stats["alerts"] += 1
                time.sleep(1.2)
            except TelegramError as exc:
                log.warning("Alerte #E%s : %s", wid, exc)
        else:
            print("-" * 60 + "\n" + text)
    if report:
        report.parent.mkdir(parents=True, exist_ok=True)
        rows.sort(key=lambda r: (r["priorite"] == "", -(r["marge_nette_eur"] or -1e9)))
        with report.open("w", encoding="utf-8-sig", newline="") as fh:
            w = csv.DictWriter(fh, fieldnames=list(rows[0].keys()) if rows else ["isbn"], delimiter=";")
            w.writeheader()
            w.writerows(rows)
    log.info("Balayage appliqué : %s", stats)
    for r in rows[:40]:
        if r["valeur_mediane_eur"]:
            log.info("  %s · %s · %s offres · min %s € (%s) · médiane %s € · marge %s € (%s %%) %s",
                     r["isbn"], r["titre"][:50], r["offres"], r["moins_cher_eur"], r["moins_cher_chez"],
                     r["valeur_mediane_eur"], r["marge_nette_eur"], r["marge_pct"], r["priorite"])
    return stats


def main(argv=None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(threadName)s %(message)s")
    p = argparse.ArgumentParser(description="Balayage complet de la base ISBN")
    p.add_argument("step", choices=["collect", "apply"])
    p.add_argument("--file", default="data/balayage.json")
    p.add_argument("--report", default="data/balayage.csv")
    p.add_argument("--minutes", type=float, default=140)
    p.add_argument("--ebay-max", type=int, default=None)
    p.add_argument("--dry-run", action="store_true")
    args = p.parse_args(argv)
    settings = Settings.from_env()
    try:
        if args.step == "collect":
            collect(settings, Path(args.file), args.minutes, args.ebay_max)
            return 0
        data = json.loads(Path(args.file).read_text(encoding="utf-8"))
        conn = db.connect(settings.db_path)
        tg, chat_id = None, None
        if settings.telegram_token and not args.dry_run:
            tg = Telegram(settings.telegram_token)
            chat_id = settings.telegram_chat_id or db.get_setting(conn, "telegram_chat_id")
        apply(conn, data, tg, chat_id, report=Path(args.report))
    except Exception:  # noqa: BLE001 - jamais d'échec du workflow (pas d'e-mail GitHub)
        log.exception("Balayage en erreur")
    return 0


if __name__ == "__main__":
    sys.exit(main())
