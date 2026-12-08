"""Boîte d'alertes e-mail : Leboncoin et Chasse aux Livres, sans scraping.

Leboncoin interdit les robots, mais envoie lui-même un e-mail quand une nouvelle
annonce correspond à une recherche enregistrée. Chasse aux Livres envoie aussi des
alertes (prix, disponibilité). Ces e-mails arrivent dans une boîte Gmail dédiée,
que le bot lit en IMAP (protocole standard de lecture d'e-mails) avec un « mot de
passe d'application » Google. Le bot ne lit QUE les e-mails non lus qui viennent de
ces sites, et les marque comme lus une fois traités.

Le format exact des e-mails peut changer : le parseur cherche les liens d'annonces
et les prix en « € » autour d'eux, sans dépendre d'une mise en page précise. Les
derniers e-mails reçus sont gardés en base (table mail_samples) pour l'ajuster.
"""
from __future__ import annotations

import email
import imaplib
import re
from datetime import datetime, timedelta, timezone
from email.header import decode_header, make_header
from html import unescape
from html.parser import HTMLParser
from urllib.parse import unquote

from ..pricegap import normalize_isbn

IMAP_HOST = "imap.gmail.com"
LBC_AD = re.compile(r"leboncoin\.fr/(?:ad/[a-z_]+/|vi/|[a-z_]+/)(\d{8,12})(?:\.htm)?", re.I)
CAL_BOOK = re.compile(r"chasse-aux-livres\.fr/prix/(\d{9}[\dXx])(?:/[^\"'\s?#]*?(97[89]\d{10}))?", re.I)
PRICE = re.compile(r"(\d{1,3}(?:[   .]\d{3})*|\d+)(?:[,.](\d{1,2}))?\s?(?:€|EUR\b)")
GENERIC = re.compile(r"^(voir|consulter|afficher|découvrir|modifier|gérer|se désinscrire|désinscription|"
                     r"accéder|ouvrir|cliquez|plus d'annonces|toutes les annonces)", re.I)


def _amount(m) -> float:
    whole = re.sub(r"[ \u00a0\u202f.]", "", m.group(1))
    return float(f"{whole}.{m.group(2) or 0}")


def parse_price(text: str) -> float | None:
    m = PRICE.search(text or "")
    return _amount(m) if m else None


def parse_prices(text: str) -> list[float]:
    return [_amount(m) for m in PRICE.finditer(text or "")]


def decode_link(href: str) -> str:
    """Les e-mails passent souvent les liens par un traceur : on décode l'URL cible si elle y figure."""
    url = unescape(href or "")
    for _ in range(3):
        nxt = unquote(url)
        if nxt == url:
            break
        url = nxt
    return url


class _Stream(HTMLParser):
    """Transforme l'HTML en suite d'éléments (texte, image), chacun avec le lien qui l'entoure."""
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.items: list[tuple[str, str, str | None]] = []   # (type, valeur, href)
        self.href: list[str | None] = []
        self.skip = 0

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag in ("style", "script", "head"):
            self.skip += 1
        elif tag == "a":
            self.href.append(a.get("href"))
        elif tag == "img" and a.get("src"):
            self.items.append(("img", a["src"], self.href[-1] if self.href else None))
            if a.get("alt"):
                self.items.append(("alt", a["alt"], self.href[-1] if self.href else None))
        elif tag in ("br", "p", "div", "td", "tr", "li", "table"):
            self.items.append(("sep", "", None))

    def handle_endtag(self, tag):
        if tag in ("style", "script", "head"):
            self.skip = max(0, self.skip - 1)
        elif tag == "a" and self.href:
            self.href.pop()

    def handle_data(self, data):
        t = re.sub(r"\s+", " ", data).strip()
        if t and not self.skip:
            self.items.append(("text", t, self.href[-1] if self.href else None))


def _stream(html: str):
    p = _Stream()
    p.feed(html or "")
    return p.items


def parse_leboncoin(html: str) -> list[dict]:
    """Annonces d'un e-mail d'alerte Leboncoin : titre, prix, lien, photo."""
    items = _stream(html)
    # 1) quels liens mènent à une annonce ?
    ad_of = {}
    for _, _, href in items:
        if href and href not in ad_of:
            m = LBC_AD.search(decode_link(href))
            ad_of[href] = m.group(1) if m else None
    if not any(ad_of.values()):
        # liens traceurs non décodables : une carte d'annonce = un lien qui entoure une photo
        img_links = {h for k, _, h in items if k == "img" and h}
        ad_of = {h: f"h{abs(hash(h)) % 10**10}" if h in img_links else None for h in ad_of}
    # 2) on découpe le flux en blocs, un par annonce
    ads, cur = [], None
    for kind, val, href in items:
        ad = ad_of.get(href) if href else None
        if ad and (cur is None or cur["id"] != ad):
            same = next((x for x in ads if x["id"] == ad), None)
            cur = same or {"id": ad, "href": href, "texts": [], "img": None}
            if not same:
                ads.append(cur)
        if cur is None:
            continue
        if href and not ad and kind == "text" and GENERIC.match(val):
            continue
        if kind == "img" and not cur["img"] and ad and not re.search(r"logo|icon|pixel|spacer", val, re.I):
            cur["img"] = val
        elif kind in ("text", "alt"):
            cur["texts"].append(val)
    out = []
    for a in ads:
        texts = [t for t in a["texts"] if not GENERIC.match(t)]
        price = next((parse_price(t) for t in texts if parse_price(t) is not None), None)
        titles = [t for t in texts if parse_price(t) is None and len(t) >= 4 and re.search(r"[A-Za-zÀ-ÿ]{3}", t)]
        if price is None or not titles:
            continue
        real = LBC_AD.search(decode_link(a["href"]))
        url = f"https://www.leboncoin.fr/ad/livres/{real.group(1)}" if real else unescape(a["href"])
        out.append({"source": "leboncoin", "offer_id": a["id"], "title": titles[0][:200], "price": price,
                    "url": url, "image_url": a["img"], "details": " · ".join(titles[1:4])[:200],
                    "isbn": None, "available": True, "condition": None})
    return out


def parse_chasseauxlivres(html: str) -> list[dict]:
    """Livres cités dans une alerte Chasse aux Livres : ISBN, titre, prix le plus bas cité."""
    items = _stream(html)
    books, cur = [], None
    for kind, val, href in items:
        m = CAL_BOOK.search(decode_link(href)) if href else None
        if m:
            ean = re.search(r"97[89]\d{10}", decode_link(href))
            isbn = normalize_isbn(ean.group(0) if ean else "") or normalize_isbn(m.group(2) or m.group(1))
            if isbn and (cur is None or cur["isbn"] != isbn):
                cur = next((b for b in books if b["isbn"] == isbn), None)
                if cur is None:
                    cur = {"isbn": isbn, "url": decode_link(href).split("?")[0], "texts": []}
                    books.append(cur)
        if cur is not None and kind in ("text", "alt"):
            cur["texts"].append(val)
    out = []
    for b in books:
        prices = [p for t in b["texts"] for p in parse_prices(t) if p]
        titles = [t for t in b["texts"] if parse_price(t) is None and len(t) >= 4 and not GENERIC.match(t)]
        out.append({"source": "chasse-aux-livres", "isbn": b["isbn"], "url": b["url"],
                    "title": titles[0][:200] if titles else None, "prices": prices,
                    "price": min(prices) if prices else None})
    return out


def classify(msg) -> str | None:
    """Leboncoin, Chasse aux Livres, ou autre (ignoré). Marche aussi pour un e-mail transféré."""
    blob = (str(msg.get("From", "")) + " " + str(msg.get("Subject", ""))).lower()
    body = html_of(msg).lower()
    if "leboncoin" in blob or "leboncoin.fr" in body:
        return "leboncoin"
    if "chasse-aux-livres" in blob or "chasse aux livres" in blob or "chasse-aux-livres.fr" in body:
        return "chasse-aux-livres"
    return None


def html_of(msg) -> str:
    html, text = None, None
    for part in msg.walk() if msg.is_multipart() else [msg]:
        ctype = part.get_content_type()
        if ctype not in ("text/html", "text/plain") or part.get_filename():
            continue
        payload = part.get_payload(decode=True) or b""
        content = payload.decode(part.get_content_charset() or "utf-8", errors="replace")
        if ctype == "text/html" and html is None:
            html = content
        elif ctype == "text/plain" and text is None:
            text = content
    if html:
        return html
    # e-mail texte seul : on fabrique des liens pour réutiliser le même parseur
    return re.sub(r"(https?://\S+)", r'<a href="\1">\1</a>', text or "").replace("\n", "<br>")


def subject_of(msg) -> str:
    try:
        return str(make_header(decode_header(msg.get("Subject", ""))))
    except Exception:  # noqa: BLE001
        return str(msg.get("Subject", ""))


class Mailbox:
    """Lecture IMAP de la boîte d'alertes. Rien n'est supprimé : les e-mails traités sont marqués lus."""
    def __init__(self, address: str, app_password: str, host: str = IMAP_HOST, folder: str = "BookHunting"):
        self.address, self.password, self.host = address, app_password.replace(" ", ""), host
        self.folder = folder
        self.imap = None

    def __enter__(self):
        self.imap = imaplib.IMAP4_SSL(self.host, timeout=30)
        self.imap.login(self.address, self.password)
        # Un filtre Gmail range les alertes sous le libellé « BookHunting » sans passer par la
        # boîte de réception : le bot ne lit que ce libellé (sinon, la boîte de réception).
        status, _ = self.imap.select(f'"{self.folder}"')
        if status != "OK":
            self.imap.select("INBOX")
        return self

    def __exit__(self, *exc):
        try:
            self.imap.logout()
        except Exception:  # noqa: BLE001
            pass

    def unread(self, days: int = 4, limit: int = 60):
        since = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%d-%b-%Y")
        _, data = self.imap.search(None, "UNSEEN", "SINCE", since)
        for num in (data[0].split() if data and data[0] else [])[-limit:]:
            _, parts = self.imap.fetch(num, "(BODY.PEEK[])")      # PEEK : ne marque pas lu
            raw = next((p[1] for p in parts if isinstance(p, tuple)), None)
            if raw:
                yield num, email.message_from_bytes(raw)

    def mark_read(self, num):
        self.imap.store(num, "+FLAGS", "\\Seen")
