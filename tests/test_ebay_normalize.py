from bookhunting.sources.ebay import normalize

SAMPLE = {
    "itemId": "v1|123|0", "title": "Astérix le Gaulois EO 1961",
    "price": {"value": "45.00", "currency": "EUR"},
    "image": {"imageUrl": "https://i.ebayimg.com/x.jpg"},
    "itemWebUrl": "https://www.ebay.fr/itm/123",
    "condition": "Occasion", "seller": {"username": "bouquiniste"},
    "buyingOptions": ["FIXED_PRICE", "BEST_OFFER"],
    "shippingOptions": [{"shippingCost": {"value": "6.50", "currency": "EUR"}}],
    "itemLocation": {"city": "Lyon", "country": "FR"},
}


def test_normalize():
    n = normalize(SAMPLE, "EBAY_FR")
    assert n["external_id"] == "v1|123|0"
    assert n["price"] == 45.0 and n["shipping"] == 6.5
    assert n["buying_option"] == "FIXED_PRICE"
    assert n["location"] == "Lyon, FR"


def test_auction_uses_current_bid():
    it = {**SAMPLE, "price": None, "currentBidPrice": {"value": "12.00", "currency": "EUR"}, "buyingOptions": ["AUCTION"]}
    n = normalize(it, "EBAY_FR")
    assert n["price"] == 12.0 and n["buying_option"] == "AUCTION"
