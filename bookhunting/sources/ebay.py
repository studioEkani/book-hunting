"""Source eBay via l'API officielle Browse (pas de scraping).

1. OAuth « client credentials » : on échange App ID + Cert ID contre un jeton
   d'accès valable ~2 h (aucune connexion utilisateur nécessaire).
2. GET /buy/browse/v1/item_summary/search : recherche d'annonces, triées par
   nouveauté, filtrées par catégorie et prix.
Doc : https://developer.ebay.com/api-docs/buy/browse/resources/item_summary/methods/search
"""
from __future__ import annotations

import base64
import time

import requests

TOKEN_URL = "https://api.ebay.com/identity/v1/oauth2/token"
SEARCH_URL = "https://api.ebay.com/buy/browse/v1/item_summary/search"
SCOPE = "https://api.ebay.com/oauth/api_scope"

CURRENCY = {"EBAY_FR": "EUR", "EBAY_DE": "EUR", "EBAY_IT": "EUR", "EBAY_ES": "EUR",
            "EBAY_BE": "EUR", "EBAY_GB": "GBP", "EBAY_US": "USD"}


class EbayError(RuntimeError):
    pass


class EbayClient:
    def __init__(self, client_id: str, client_secret: str, session: requests.Session | None = None):
        if not client_id or not client_secret:
            raise EbayError("EBAY_CLIENT_ID / EBAY_CLIENT_SECRET manquants")
        self.client_id = client_id
        self.client_secret = client_secret
        self.http = session or requests.Session()
        self._token = None
        self._token_exp = 0.0
        self.calls = 0
        self._auth_error: str | None = None

    def token(self) -> str:
        if self._token and time.time() < self._token_exp - 60:
            return self._token
        if self._auth_error:          # inutile de réessayer 10 fois avec de mauvaises clés
            raise EbayError(self._auth_error)
        basic = base64.b64encode(f"{self.client_id}:{self.client_secret}".encode()).decode()
        r = self.http.post(TOKEN_URL, timeout=30,
                           headers={"Authorization": f"Basic {basic}",
                                    "Content-Type": "application/x-www-form-urlencoded"},
                           data={"grant_type": "client_credentials", "scope": SCOPE})
        if r.status_code != 200:
            self._auth_error = (f"OAuth eBay refusé ({r.status_code}) : {r.text[:200]} · vérifie les secrets "
                                "EBAY_CLIENT_ID (App ID) et EBAY_CLIENT_SECRET (Cert ID) du keyset Production")
            raise EbayError(self._auth_error)
        body = r.json()
        self._token = body["access_token"]
        self._token_exp = time.time() + int(body.get("expires_in", 7200))
        return self._token

    def search(self, query: str | None, marketplace: str = "EBAY_FR", category_ids: str = "267",
               max_price: float | None = None, limit: int = 50, gtin: str | None = None,
               deliver_to: str | None = None, sort: str | None = "newlyListed",
               sellers: list[str] | None = None, offset: int = 0) -> list[dict]:
        """gtin : recherche par ISBN (EAN-13). deliver_to : « FR » = seulement les annonces
        livrables en France, avec les frais de port calculés pour la France."""
        params = {"limit": str(limit)}
        if offset:
            params["offset"] = str(offset)
        if query:
            params["q"] = query
        if gtin:
            params["gtin"] = gtin
        if sort:
            params["sort"] = sort
        if category_ids:
            params["category_ids"] = category_ids
        filters = []
        if max_price:
            filters.append(f"price:[..{max_price}]")
            filters.append(f"priceCurrency:{CURRENCY.get(marketplace, 'EUR')}")
        if deliver_to:
            filters.append(f"deliveryCountry:{deliver_to}")
        if sellers:
            filters.append("sellers:{" + "|".join(sellers) + "}")
        if filters:
            params["filter"] = ",".join(filters)
        headers = {"Authorization": f"Bearer {self.token()}",
                   "X-EBAY-C-MARKETPLACE-ID": marketplace,
                   "Accept-Language": "fr-FR"}
        if deliver_to:
            headers["X-EBAY-C-ENDUSERCTX"] = f"contextualLocation=country%3D{deliver_to}"
        for attempt in range(3):
            r = self.http.get(SEARCH_URL, params=params, headers=headers, timeout=30)
            self.calls += 1
            if r.status_code == 429 or r.status_code >= 500:
                time.sleep(2 * (attempt + 1))
                continue
            break
        if r.status_code != 200:
            raise EbayError(f"Recherche eBay « {query or gtin} » ({marketplace}) : {r.status_code} {r.text[:300]}")
        return [normalize(it, marketplace) for it in r.json().get("itemSummaries", [])]


def _money(obj) -> float | None:
    try:
        return round(float(obj["value"]), 2)
    except (TypeError, KeyError, ValueError):
        return None


def normalize(it: dict, marketplace: str) -> dict:
    """Transforme le JSON eBay en annonce au format commun BOOK HUNTING."""
    buying = it.get("buyingOptions") or []
    price = _money(it.get("price"))
    currency = (it.get("price") or {}).get("currency")
    if price is None and it.get("currentBidPrice"):
        price = _money(it["currentBidPrice"])
        currency = it["currentBidPrice"].get("currency")
    shipping = None
    for opt in it.get("shippingOptions") or []:
        cost = _money(opt.get("shippingCost"))
        if cost is not None:
            shipping = cost if shipping is None else min(shipping, cost)
    loc = it.get("itemLocation") or {}
    return {
        "source": "ebay",
        "external_id": it.get("itemId") or it.get("legacyItemId"),
        "title": it.get("title", "").strip(),
        "url": it.get("itemWebUrl") or it.get("itemAffiliateWebUrl") or "",
        "image_url": (it.get("image") or {}).get("imageUrl"),
        "price": price,
        "shipping": shipping,
        "currency": currency,
        "condition": it.get("condition"),
        "seller": (it.get("seller") or {}).get("username"),
        "buying_option": "AUCTION" if "AUCTION" in buying else ("FIXED_PRICE" if buying else None),
        "location": ", ".join(x for x in [loc.get("city"), loc.get("country")] if x) or None,
        "listed_at": it.get("itemCreationDate"),
        "marketplace": marketplace,
        "raw": {k: it.get(k) for k in ("itemId", "categories", "itemEndDate", "seller")},
    }
