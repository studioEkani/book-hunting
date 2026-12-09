from bookhunting.scoring import assess, fold

OPP = {"name": "test", "mode": "opportunity", "max_price": 150}


def item(title, price=20.0, shipping=5.0, **kw):
    return {"title": title, "price": price, "shipping": shipping, "condition": "Bon état", **kw}


def test_fold_removes_accents():
    assert fold("Édition Dédicacée") == "edition dedicacee"


def test_strong_signals_capped_at_p2_without_comparables():
    a = assess(item("Céline Voyage au bout de la nuit EO 1932 envoi autographe"), OPP)
    assert a.priority == "P2"
    assert any("Signé" in r for r in a.reasons)
    assert any("Édition originale" in r for r in a.reasons)


def test_misspelling_detected():
    a = assess(item("Camus La peste edition orginale"), OPP)
    assert any("Édition originale" in r for r in a.reasons)


def test_dedicasse_typo_detected():
    a = assess(item("Album Tintin avec dédicasse Hergé"), OPP)
    assert any("Signé" in r for r in a.reasons)


def test_facsimile_penalised():
    a = assess(item("Fac-similé édition originale Le Petit Prince"), OPP)
    assert a.priority in (None, "P3", "P4")


def test_plain_listing_is_noise():
    a = assess(item("Harry Potter à l'école des sorciers poche"), OPP)
    assert a.priority is None


def test_over_budget_penalised():
    a = assess(item("Tirage de tête numéroté sur japon", price=400), OPP)
    assert any("> budget" in r for r in a.reasons)


def test_wishlist_bonus_and_total_cost():
    a = assess(item("Akira tome 1 Glénat", price=10, shipping=4.5), {"name": "Akira", "mode": "wishlist", "max_price": 80})
    assert a.total_cost == 14.5
    assert a.priority == "P3"


def test_no_invented_market_value():
    a = assess(item("EO signée"), OPP)
    assert "Non documentée" in a.market_value


def test_glenat_collection_name_is_not_first_edition():
    a = assess(item("One Piece - Édition originale - Tome 24: Croire en ses rêves | Livre | état comme neuf", price=6.2), OPP)
    assert a.priority is None
