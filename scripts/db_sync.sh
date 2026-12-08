#!/usr/bin/env bash
# Base SQLite rangée sur la branche « data », CHIFFRÉE (AES-256, clé = secret DB_KEY,
# ou à défaut le token Telegram) : le dépôt est public, la base ne doit pas être lisible.
#   scripts/db_sync.sh restore   -> data/bookhunting.db (et data/ok si la base est utilisable)
#   scripts/db_sync.sh save      -> pousse la base chiffrée sur « data » (rien si restore a échoué)
set -uo pipefail
mode="$1"
mkdir -p data
if [ -z "${DB_KEY:-}" ]; then echo "::warning::Pas de clé de chiffrement (DB_KEY / TELEGRAM_BOT_TOKEN)"; exit 0; fi
enc() { openssl enc -aes-256-cbc -pbkdf2 -iter 200000 -salt -pass env:DB_KEY "$@"; }

if [ "$mode" = restore ]; then
  if ! git fetch -q --depth 1 origin data 2>/dev/null; then
    echo "Première exécution : nouvelle base"; touch data/ok; exit 0
  fi
  if git cat-file -e origin/data:bookhunting.db.enc 2>/dev/null; then
    git show origin/data:bookhunting.db.enc > data/db.enc
    if enc -d -in data/db.enc -out data/bookhunting.db 2>/dev/null; then
      echo "Base déchiffrée"; touch data/ok
    else
      # Mauvaise clé : surtout ne pas repartir d'une base vide (elle écraserait la vraie).
      rm -f data/bookhunting.db; echo "::warning::Base illisible (clé changée ?) : passage annulé, rien n'est écrasé"
    fi
  elif git cat-file -e origin/data:bookhunting.db 2>/dev/null; then
    git show origin/data:bookhunting.db > data/bookhunting.db && echo "Ancienne base en clair restaurée" && touch data/ok
  fi
  exit 0
fi

if [ "$mode" = save ]; then
  [ -f data/ok ] && [ -f data/bookhunting.db ] || { echo "Rien à sauvegarder"; exit 0; }
  tmp=$(mktemp -d)
  enc -in data/bookhunting.db -out "$tmp/bookhunting.db.enc" || exit 0
  cp "$tmp/bookhunting.db.enc" data/backup.db.enc
  cd "$tmp"
  git init -q -b data
  git config user.name "bookhunting-bot"
  git config user.email "bookhunting-bot@users.noreply.github.com"
  git add bookhunting.db.enc && git commit -qm "Base chiffrée au $(date -u +%FT%TZ)"
  git push -qf "https://x-access-token:${GH_TOKEN}@github.com/${GITHUB_REPOSITORY}.git" data
  echo "Base chiffrée sauvegardée"
fi
