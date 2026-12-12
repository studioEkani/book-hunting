# BOOK HUNTING

Bot de veille qui repère des livres, mangas, BD et comics rares ou sous-évalués et t'alerte sur Telegram.
**Aucun achat automatique** : le bot te prévient, c'est toi qui décides.

## Comment ça marche (V1)

```
Recherches (YAML + Telegram) → API eBay Browse → normalisation → dédoublonnage SQLite
→ scoring P1–P4 → alerte Telegram (photo, prix, coût total, justification, lien)
```

| Brique | Rôle | Pourquoi ce choix |
|---|---|---|
| **Python** | tout le code | gratuit, lisible, la référence pour la data |
| **API eBay Browse** | source V1 | accès officiel et gratuit (5 000 appels/jour), pas de scraping |
| **SQLite** | base MASTER | un seul fichier, zéro serveur |
| **GitHub Actions** | planification | `bot.yml` toutes les 5 min, même PC éteint ; dépôt public = minutes gratuites illimitées |
| **Bot Telegram existant** | alertes + commandes | API HTTP simple, notifications push sur ton téléphone |

### Où sont les données ?
- `config/searches.yaml` : les recherches de départ (« graines »).
- La base `bookhunting.db` est sauvegardée **chiffrée** (AES-256, `bookhunting.db.enc`) sur la branche
  **`data`** après chaque passage, plus une copie de secours chiffrée quotidienne (*Actions → Artifacts*, 14 jours).
  Clé : le secret `DB_KEY` s'il existe, sinon `TELEGRAM_BOT_TOKEN`. **Si tu changes un jour le token
  Telegram, crée d'abord un secret `DB_KEY` contenant l'ANCIEN token**, sinon la base devient illisible
  (le bot s'arrête alors sans rien écraser).
- Rythme (`bot.yml`, toutes les 5 min) : Momox + alertes e-mail + commandes Telegram à chaque passage,
  chasse eBay par mots-clés toutes les 4 h, intelligence toutes les 2 h, et à chaque passage un lot d’ISBN de ta base contrôlé sur eBay FR + BE (chaque ISBN qui a des offres revu chaque jour, les autres tous les 3 jours).
- Les tables distinguent **œuvre** (`works`), **édition** (`editions`), **annonce** (`listings`)
  et **exemplaire acheté** (`acquisitions`). `price_history` sépare les prix *affichés* des prix *réalisés*.

### Les secrets
Jamais dans le code. Dans *Settings → Secrets and variables → Actions* :
`TELEGRAM_BOT_TOKEN`, `EBAY_CLIENT_ID`, `EBAY_CLIENT_SECRET`, `ALERTS_EMAIL` et
`ALERTS_EMAIL_APP_PASSWORD` (boîte Gmail des alertes, libellé `BookHunting`), et en option `TELEGRAM_CHAT_ID`
(sinon il est détecté quand tu envoies `/start` au bot).

## Chasse complète à la demande
*Actions → BOOK HUNTING · manuel → Run workflow → mode `balayage`* : toute la base ISBN, d'un coup, sur eBay
(5 pays, boutique Momox comprise), Bouquinerie du Sart, La Bourse aux Livres et Ammareal (≈ 2 h 30, le bot
continue de tourner). Alertes Telegram avec les mêmes règles, et un tableau de tous les prix relevés
(*Artifacts → balayage-rapport*).

## Scoring
Le texte de l'annonce est passé dans des **regex** qui reconnaissent les mentions bibliophiliques,
leurs abréviations et fautes courantes (EO, *edition orginale*, *dédicasse*, tirage de tête, numéroté,
1er tirage, série complète, lots à trier…). Les fac-similés, rééditions et ebooks sont pénalisés.
Wishlist = +30. Dépassement de budget = −40.

- **P1** : écart de prix vérifié par des comparables (seul niveau « opportunité forte ») · **P2** ≥ 45 ou mentions fortes sans comparables · **P3** ≥ 25 (stocké, pas d'alerte) · **P4** : infos insuffisantes. Seuls P1 et P2 déclenchent une alerte.

La **valeur marchande** reste « non documentée » tant qu'aucune vente réalisée n'est comparée : le bot n'invente aucune estimation.

## Commandes Telegram
`/aide` · `/recherches` · `/wishlist` · `/ajouter nom | requête | budget | catégorie` · `/supprimer id`
· `/budget id montant` · `/pause id` · `/reprendre id` · `/dernieres` · `/achete id [prix]` · `/ignorer id` · `/maintenant`

Le bot tourne par passages (toutes les 5 min) : le bouton **Ouvrir l'annonce** est instantané, les autres
boutons et commandes sont traités au passage suivant. Pour forcer un passage : *Actions → BOOK HUNTING · automatique → Run workflow*.

## Lancer en local (optionnel)
```powershell
python -m venv .venv
.\.venv\Scripts\pip install -r requirements.txt
copy .env.example .env   # puis remplis tes clés dans .env (jamais commité)
.\.venv\Scripts\python -m bookhunting.main --test-telegram
.\.venv\Scripts\python -m bookhunting.main --dry-run
.\.venv\Scripts\python -m pytest
```

## Feuille de route
1. ✅ Bot Telegram existant réutilisé · 2. ✅ eBay API · 3–5. ✅ filtrage, alertes, SQLite, dédoublonnage
6. 🔜 comparaison avec les ventes réalisées · enrichissement BnF / Open Library (découverte autonome de références)
7. ✅ GitHub Actions · 8. 🔜 hub d'alertes e-mail (Leboncoin, Vinted, Catawiki, AbeBooks… via leurs alertes natives)
