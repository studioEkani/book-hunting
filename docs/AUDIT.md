# BOOK HUNTING · Audit réel des sources (8 décembre 2026, 20 h 15)

**Ce qui a été réellement testé aujourd'hui :** une requête sur la page d'accueil et une sur le robots.txt de chaque site, envoyées depuis GitHub Actions (l'environnement où tourne le bot). Rien de plus.
**Aucun collecteur n'est opérationnel à ce jour.** Toutes les sources ont donc 0 référence et 0 offre récupérées.

| Plateforme | Méthode envisagée | Méthode implémentée | Dernier test réel (8/12) | Réf. | Offres | Statut | Blocage | Alternative | Coût |
|---|---|---|---|---|---|---|---|---|---|
| **eBay** | API officielle Browse | ✅ Code écrit et testé (unitaire) | OAuth refusé (401 invalid_client) | 0 | 0 | 🔴 Bloqué | Keyset Production pas encore actif ou clé erronée | Activer le keyset (Account Deletion opt-out) | 0 € |
| **Chasse aux Livres** | Base de connaissances (épuisés, collection, bonnes affaires) | ❌ Rien | Accueil 200, pas d'anti-bot. robots.txt autorise les pages catégories, interdit `/search` | 0 | 0 | 🟡 À construire | Listes peut-être rendues en JavaScript. CGU sur la réutilisation non lues | HTTP sur les pages catégories autorisées, sinon navigateur (Playwright) ou demande de partenariat | 0 € |
| **viaLibri** | Recherche multi-sites + alertes Libribot | ❌ Rien | 200, données structurées (JSON-LD), `/searches` autorisé | 0 | 0 | 🟡 À construire | — | Alertes e-mail Libribot ou recherche HTTP modérée | 0 € |
| **AbeBooks** | Alertes « Want list » + pages de recherche | ❌ Rien | 200, JSON-LD. `/servlet/SearchResults` **interdit** par robots.txt | 0 | 0 | 🟡 À construire | Recherche classique interdite aux robots | Alertes e-mail Want list → hub e-mail | 0 € |
| **Ammareal** | Nouveautés, sitemap | ❌ Rien | 200, JSON-LD, 1 sitemap, `/recherche` et `/livres/` autorisés | 0 | 0 | 🟢 Bon candidat | — | Sitemap + fiches produit (données structurées) | 0 € |
| **Recyclivre** | Fiches produit | ❌ Rien | **403 anti-bot** sur l'accueil et le robots.txt | 0 | 0 | 🔴 Bloqué | Protection anti-bot (on ne la contourne pas) | Alertes ou newsletter, demande de flux | 0 € |
| **Momox Shop** | Fiches produit | ❌ Rien | **403 anti-bot** sur l'accueil (robots.txt lisible) | 0 | 0 | 🔴 Bloqué | Protection anti-bot | Alertes e-mail / liste de souhaits Momox | 0 € |
| **Bouquinerie du Sart** | Catalogue, nouveautés | ❌ Rien | 200, JSON-LD, 1 sitemap, robots.txt OK | 0 | 0 | 🟢 Bon candidat | — | Sitemap + fiches produit | 0 € |
| La Bourse aux Livres | Catalogue | ❌ Rien | 200, JSON-LD, sitemap | 0 | 0 | 🟢 Bon candidat | — | Sitemap | 0 € |
| Lireka | Catalogue neuf (derniers exemplaires) | ❌ Rien | 200, JSON-LD, 2 sitemaps | 0 | 0 | 🟢 Bon candidat | — | Sitemap | 0 € |
| Galaxidion | Catalogue occasion | ❌ Rien | 200, JSON-LD, sitemap | 0 | 0 | 🟢 Bon candidat | — | Sitemap | 0 € |
| Impact Livres | Catalogue | ❌ Rien | 200, JSON-LD, pas de sitemap | 0 | 0 | 🟡 À étudier | Pas de sitemap | Pages catégories | 0 € |
| Livre Rare Book | Catalogue libraires anciens | ❌ Rien | 200. Recherche `/search/current.seam` **interdite** par robots.txt | 0 | 0 | 🟡 À étudier | Recherche interdite aux robots | changedetection sur des pages autorisées, alertes du site | 0 € |
| Boîte à Livres | Catalogue | ❌ Rien | **403 anti-bot** | 0 | 0 | 🔴 Bloqué | Anti-bot | Alertes / contact | 0 € |
| Librairies indépendantes | Disponibilité en librairie | ❌ Rien | 200, pas de robots.txt (404) | 0 | 0 | 🟡 À étudier | Faible intérêt pour la rareté | — | 0 € |
| Rakuten | Recherche | ❌ Rien | 200 mais page quasi vide (7 Ko, rendue en JS) | 0 | 0 | 🟡 À étudier | Contenu en JavaScript | Alertes du site, API partenaires | 0 € |
| Book Village | App mobile | ❌ Rien | Site vitrine 200 | 0 | 0 | ⚪ Manuel | Pas d'API publique | Saisie manuelle via le bot | 0 € |
| Vinted | Alertes natives | ❌ Rien | 200 (mais CGU art. 6 : scraping interdit) | 0 | 0 | ⚪ Alertes seulement | CGU | Alertes sur ton téléphone + commande bot | 0 € |
| Leboncoin | Alertes e-mail | ❌ Rien | **403 anti-bot** (DataDome) | 0 | 0 | ⚪ Alertes seulement | Anti-bot + jurisprudence | Alertes e-mail → hub e-mail | 0 € |
| Amazon (vendeur AMMVCJUGPY3N7) | Suivi du vendeur | ❌ Rien | Page de captcha (3,8 Ko) | 0 | 0 | 🔴 Bloqué | Anti-bot. Keepa payant (~49 €/mois) | Hors budget 0 € pour l'instant | — |
| Stock Hunter | Étude | ❌ Rien | Google Site 200, « en développement » | 0 | 0 | ⚪ Non exploitable | Pas d'API ni de flux | — | 0 € |

**Ce qui fonctionne réellement :** le bot Telegram @bookhunter_alert_bot (token valide, testé), le pipeline commun (normalisation → SQLite → dédoublonnage → scoring → alerte, 15 tests unitaires OK), la planification GitHub Actions et la sauvegarde de la base sur la branche `data`.
**Ce qui ne fonctionne pas encore :** l'envoi d'un message (le bot ne connaît pas encore ton chat), eBay (clé refusée), et toutes les autres sources (aucun collecteur écrit).

Le script d'audit est rejouable : *Actions → Audit des sources → Run workflow*.
