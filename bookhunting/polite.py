"""Client HTTP « poli » pour les sites sans API.

Règles appliquées à chaque requête, sans exception :
- robots.txt lu et respecté (une URL interdite n'est jamais demandée) ;
- délai minimum entre deux requêtes sur un même site (Crawl-delay s'il est plus long) ;
- robot identifié (User-Agent avec l'adresse du projet) ;
- si le site répond par un captcha, un 403/429 ou une page de challenge, on S'ARRÊTE
  pour ce site (exception SourceBlocked) : aucun contournement.
- budget de temps global par passage, pour ne pas épuiser les minutes GitHub Actions.
"""
from __future__ import annotations

import logging
import re
import time
import urllib.robotparser
from urllib.parse import urlparse

import requests

log = logging.getLogger(__name__)

UA = "BookHuntingBot/1.0 (+https://github.com/studioEkani/book-hunting ; veille personnelle, 1 page / 3 s)"
CHALLENGE = re.compile(r"captcha|cf-chl|challenge-platform|datadome|perimeterx|just a moment|verification robot|"
                       r"v[ée]rification robot|are you a robot", re.I)


class SourceBlocked(RuntimeError):
    """Le site refuse l'accès automatisé (captcha, 403, 429...). On n'insiste pas."""


class RobotsDisallowed(RuntimeError):
    pass


class OutOfTime(RuntimeError):
    pass


class PoliteClient:
    def __init__(self, min_delay: float = 3.0, time_budget: float = 120.0, session=None):
        self.http = session or requests.Session()
        self.http.headers.update({"User-Agent": UA, "Accept-Language": "fr-FR,fr;q=0.9"})
        self.min_delay = min_delay
        self.deadline = time.monotonic() + time_budget
        self._robots: dict[str, urllib.robotparser.RobotFileParser | None] = {}
        self._last: dict[str, float] = {}
        self.requests = 0

    def time_left(self) -> float:
        return self.deadline - time.monotonic()

    def _robot(self, host: str):
        if host not in self._robots:
            rp = urllib.robotparser.RobotFileParser()
            try:
                r = self.http.get(f"{host}/robots.txt", timeout=20)
                self.requests += 1
                self._last[host] = time.monotonic()
                if r.status_code in (401, 403, 429, 503) or CHALLENGE.search(page_title(r.text)):
                    raise SourceBlocked(f"{host} : robots.txt protégé par un anti-bot ({r.status_code})")
                rp.parse(r.text.splitlines() if r.status_code == 200 else [])
            except requests.RequestException as exc:
                raise SourceBlocked(f"{host} injoignable : {exc}") from exc
            self._robots[host] = rp
        return self._robots[host]

    def allowed(self, url: str) -> bool:
        p = urlparse(url)
        return self._robot(f"{p.scheme}://{p.netloc}").can_fetch(UA, url)

    def get(self, url: str, **kw) -> requests.Response:
        if self.time_left() <= 0:
            raise OutOfTime("budget de temps du passage épuisé")
        p = urlparse(url)
        host = f"{p.scheme}://{p.netloc}"
        rp = self._robot(host)
        if not rp.can_fetch(UA, url):
            raise RobotsDisallowed(f"robots.txt interdit {url}")
        delay = max(self.min_delay, float(rp.crawl_delay(UA) or 0))
        wait = self._last.get(host, 0) + delay - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        r = self.http.get(url, timeout=kw.pop("timeout", 30), **kw)
        self.requests += 1
        self._last[host] = time.monotonic()
        if r.status_code in (403, 429, 503) or "captcha" in r.url.lower() or CHALLENGE.search(page_title(r.text)):
            raise SourceBlocked(f"{host} : accès refusé ou captcha ({r.status_code}) sur {url[:90]}")
        return r


def page_title(html: str) -> str:
    m = re.search(r"<title[^>]*>(.*?)</title>", html[:20000], re.S | re.I)
    return m.group(1) if m else ""
