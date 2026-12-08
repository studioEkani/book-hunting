"""Audit d'accessibilité des sources, exécuté depuis GitHub Actions (l'environnement réel du bot).

Pour chaque site : statut HTTP de l'accueil, présence d'une protection anti-bot,
robots.txt (règles pour tous les robots) et sitemaps déclarés.
Ce n'est PAS une collecte : une seule page d'accueil + robots.txt par site.
"""
import re
import sys
import urllib.robotparser

import requests

UA = "BookHuntingAudit/0.1 (+https://github.com/studioEkani/book-hunting)"
SITES = {
    "Chasse aux Livres": ("https://www.chasse-aux-livres.fr", ["/epuises-les-plus-recherches", "/bonnes-affaires", "/livres-de-collection", "/search"]),
    "viaLibri": ("https://www.vialibri.net", ["/searches", "/years/"]),
    "AbeBooks FR": ("https://www.abebooks.fr", ["/servlet/SearchResults", "/rechercher-livre/"]),
    "Ammareal": ("https://www.ammareal.fr", ["/recherche", "/livres/"]),
    "Recyclivre": ("https://www.recyclivre.com", ["/search", "/products/"]),
    "Momox Shop": ("https://www.momox-shop.fr", ["/livres/", "/search"]),
    "Bouquinerie du Sart": ("https://www.bouquineriedusart.com", ["/recherche", "/"]),
    "La Bourse aux Livres": ("https://labourseauxlivres.fr", ["/", "/recherche"]),
    "Book Village": ("https://bookvillage.app", ["/"]),
    "Lireka": ("https://www.lireka.com", ["/fr/"]),
    "Impact Livres": ("https://www.impact-livres.com", ["/"]),
    "Livre Rare Book": ("https://www.livre-rare-book.com", ["/search/current.seam", "/"]),
    "Galaxidion": ("https://www.galaxidion.com", ["/"]),
    "Boîte à Livres": ("https://www.boitealivres.com", ["/"]),
    "Librairies indépendantes": ("https://www.librairiesindependantes.com", ["/"]),
    "Rakuten": ("https://fr.shopping.rakuten.com", ["/search/"]),
    "Vinted": ("https://www.vinted.fr", ["/catalog"]),
    "Leboncoin": ("https://www.leboncoin.fr", ["/recherche"]),
    "Amazon (vendeur)": ("https://www.amazon.fr", ["/s"]),
    "Stock Hunter": ("https://sites.google.com/view/stock-hunter/accueil", []),
}
BLOCK_MARKERS = re.compile(r"cf-chl|challenge-platform|captcha|datadome|perimeterx|px-captcha|access denied|attention required", re.I)


def audit(name, base, paths):
    row = {"site": name}
    try:
        r = requests.get(base + ("/" if not base.endswith("accueil") else ""), headers={"User-Agent": UA}, timeout=20)
        row["home"] = r.status_code
        row["bytes"] = len(r.content)
        row["antibot"] = "oui" if BLOCK_MARKERS.search(r.text[:20000]) or r.status_code in (403, 429, 503) else "non"
        row["json_ld"] = "oui" if "application/ld+json" in r.text else "non"
    except requests.RequestException as e:
        row.update(home=f"err {type(e).__name__}", bytes=0, antibot="?", json_ld="?")
    if paths:
        try:
            rb = requests.get(base + "/robots.txt", headers={"User-Agent": UA}, timeout=20)
            text = rb.text if rb.status_code == 200 else ""
            rp = urllib.robotparser.RobotFileParser()
            rp.parse(text.splitlines())
            row["robots"] = rb.status_code
            row["allowed"] = ", ".join(f"{p}:{'ok' if rp.can_fetch('*', base + p) else 'NON'}" for p in paths)
            row["sitemaps"] = len(re.findall(r"(?im)^sitemap:", text))
        except requests.RequestException as e:
            row.update(robots=f"err {type(e).__name__}", allowed="?", sitemaps="?")
    return row


def main():
    rows = [audit(n, b, p) for n, (b, p) in SITES.items()]
    cols = ["site", "home", "bytes", "antibot", "json_ld", "robots", "sitemaps", "allowed"]
    out = ["| " + " | ".join(cols) + " |", "|" + "---|" * len(cols)]
    out += ["| " + " | ".join(str(r.get(c, "")) for c in cols) + " |" for r in rows]
    print("\n".join(out))
    return 0


if __name__ == "__main__":
    sys.exit(main())
