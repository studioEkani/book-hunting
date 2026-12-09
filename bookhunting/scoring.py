"""Scoring des annonces : P1 à P4, avec justification.

On ne s'appuie pas seulement sur les mots « rare » ou « collector » : les
expressions régulières (regex) couvrent les abréviations (EO, 1er tirage), les
fautes fréquentes (dédicasse, orginale) et les mentions bibliophiliques
(tirage de tête, grand papier, envoi autographe).

Règle d'or : aucune valeur marchande inventée. Tant qu'aucune vente réalisée
n'est documentée, la valeur et la marge restent « non documentées ».
"""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field


def fold(text: str) -> str:
    """Minuscules + suppression des accents : « Édition » -> « edition »."""
    text = unicodedata.normalize("NFKD", text or "")
    return "".join(c for c in text if not unicodedata.combining(c)).lower()


# (nom du signal, poids, regex appliquée au texte « plié », point à vérifier)
SIGNALS: list[tuple[str, int, re.Pattern, str]] = [
    ("Tirage de tête / grand papier", 40,
     re.compile(r"tirage de tete|grand papier|\bsur (japon|velin|hollande|chine|arches)\b|\bpur fil\b|papier verge"),
     "Justificatif de tirage (papier, numéro)"),
    ("Signé / dédicacé", 35,
     re.compile(r"\bdedica(ce|cee|ces|cees|sse)\b|envoi (autographe|de l'auteur|signe)|"
                r"\bautographe\b|\bsigne(e|s)? par\b|\bsigned\b|\bsignee?\b|\bhand ?signed\b|\bdessin original\b"),
     "Authenticité de la signature ou de la dédicace (photo nette)"),
    ("Édition originale", 30,
     re.compile(r"edition ori?gi?n+ale|edition origin+al|\bed\.? orig(\.|inale)?|\be\.?\s?o\.?\b|\beo\b|edition origin?al|first edition|\b1st ed(ition)?\b|"
                r"erstausgabe|prima edizione|edicion original"),
     "Mention d'édition, achevé d'imprimer et dépôt légal"),
    ("Premier tirage / 1re édition", 25,
     re.compile(r"\b(1er|premier|1st|first) (tirage|printing|print)\b|\b(1ere|1re|premiere) edition\b|\btirage original\b"),
     "Numéro de tirage / impression sur la page de copyright"),
    ("Numéroté / tirage limité", 25,
     re.compile(r"\bnumerote?e?s?\b|\bn°\s?\d+\s?/\s?\d+|\b\d{1,4}\s?/\s?\d{2,4} ex|tirage limite|edition limitee|limited edition|"
                r"\bnumbered\b|\bex(\.|emplaire)? (numero|n°)"),
     "Justificatif de tirage et numéro"),
    ("Collector / coffret", 15,
     re.compile(r"\bcollector\b|\bcoffret\b|\bbox ?set\b|\bedition speciale\b|\bdeluxe\b|\bluxe\b"),
     "Complétude du coffret (goodies, jaquette, fourreau)"),
    ("Série complète / intégrale", 15,
     re.compile(r"serie complete|integrale|\bcomplete set\b|\btomes? 1 (a|à|-) ?\d+|\bt\.? ?1 (a|à|-) ?t?\.? ?\d+|\bcollection complete\b"),
     "Liste exacte des tomes et éditions de chaque tome"),
    ("Épuisé", 10,
     re.compile(r"\bepuise(e|s)?\b|out of print|\boop\b|introuvable|\bhard to find\b|\bhtf\b"),
     "Vérifier qu'aucune réédition récente n'existe"),
    ("Ancien (avant 1950)", 10,
     re.compile(r"\b1[5-8]\d\d\b|\b19[0-4]\d\b|\bxviii?e?\b|\bxixe?\b|\bxix(eme|e)? siecle\b|\bincunable\b|\bmaroquin\b|\breliure (d'epoque|signee)\b"),
     "Complétude (planches, gravures) et état de la reliure"),
    ("Annonce imprécise / lot à trier", 10,
     re.compile(r"\blot de (livres|bd|mangas?)\b|\ba trier\b|\bdebarras\b|\bvide ?grenier\b|\bsuccession\b|\bvrac\b|\bancienne? bibliotheque\b"),
     "Demander la liste et des photos des dos / pages de titre"),
]

NEGATIVE: list[tuple[str, int, re.Pattern]] = [
    ("Fac-similé / reproduction", -45, re.compile(r"fac[- ]?simile|facsimile|reproduction|\breprint\b|\bcopie\b")),
    ("Réédition / réimpression", -25, re.compile(r"\breedition\b|\breimpression\b|\bnouvelle edition\b|\breissue\b")),
    ("« Édition originale » = nom de collection manga (Glénat), pas une EO", -30,
     re.compile(r"edition originale\s*[-:|]\s*(tome|t\.?\s?\d)|\b(one piece|naruto|dragon ball|bleach|fairy tail|hunter x hunter)\b.{0,15}edition originale")),
    ("Format numérique", -60, re.compile(r"\bebook\b|\bpdf\b|\bepub\b|\bkindle\b|\bnumerique\b")),
    ("Produit dérivé, pas un livre", -30, re.compile(r"\bposter\b|\bfigurine\b|\bmug\b|\bt-?shirt\b|\bcarte postale\b|\bsticker\b")),
]


@dataclass
class Assessment:
    priority: str | None                 # P1..P4, ou None = bruit (pas d'alerte)
    score: int
    reasons: list[str] = field(default_factory=list)
    to_check: list[str] = field(default_factory=list)
    total_cost: float | None = None
    market_value: str = "Non documentée (aucune vente réalisée comparée)"
    margin: str = "Non calculable sans valeur marchande documentée"


def total_cost(price: float | None, shipping: float | None) -> float | None:
    if price is None:
        return None
    return round(price + (shipping or 0.0), 2)


def assess(listing: dict, search: dict) -> Assessment:
    text = fold(" ".join(filter(None, [listing.get("title"), listing.get("condition")])))
    score, reasons, to_check = 0, [], []

    for name, weight, rx, check in SIGNALS:
        if rx.search(text):
            score += weight
            reasons.append(f"{name} (+{weight})")
            to_check.append(check)
    strong = score
    for name, weight, rx in NEGATIVE:
        if rx.search(text):
            score += weight
            reasons.append(f"{name} ({weight})")

    cost = total_cost(listing.get("price"), listing.get("shipping"))
    max_price = search.get("max_price")
    wishlist = search.get("mode") == "wishlist"

    if wishlist:
        score += 30
        reasons.insert(0, f"Correspond à ta wishlist « {search.get('name')} » (+30)")

    if max_price and cost is not None:
        if cost <= max_price:
            reasons.append(f"Coût total {cost:.2f} ≤ budget {max_price:.0f}")
        else:
            score -= 40
            reasons.append(f"Coût total {cost:.2f} > budget {max_price:.0f} (-40)")

    if cost is not None and strong >= 30 and cost <= 15:
        score += 15
        reasons.append("Prix bas au regard des mentions de l'annonce (+15), valeur réelle à documenter")

    if listing.get("shipping") is None:
        to_check.append("Frais de port non communiqués par l'API")
    if not listing.get("condition"):
        to_check.append("État non précisé")
    if listing.get("buying_option") == "AUCTION":
        to_check.append("Enchère : le prix affiché peut encore monter")
    to_check.append("Frais éventuels de protection acheteur / douane non inclus")

    if score >= 70:
        # P1 = « opportunité forte » : réservé aux annonces dont l'écart de prix est
        # vérifié par des comparables (module écarts de prix). Ici, aucun comparable.
        prio = "P2"
        reasons.append("Plafonné à P2 : pas encore de prix comparables vérifiés")
    elif score >= 45:
        prio = "P2"
    elif score >= 25:
        prio = "P3"
    elif wishlist and score > 0:
        prio = "P4"
        reasons.append("Informations insuffisantes pour qualifier l'édition")
    else:
        prio = None

    # dédoublonne les points à vérifier en gardant l'ordre
    seen, checks = set(), []
    for c in to_check:
        if c not in seen:
            seen.add(c)
            checks.append(c)
    return Assessment(priority=prio, score=score, reasons=reasons, to_check=checks, total_cost=cost)
