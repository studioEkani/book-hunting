"""Complète le fichier Excel d'Aline à partir des ISBN (BnF → Google Books → Open Library).

Usage : python scripts/enrich_isbn.py imports/Book_Hunter_Livres_source.xlsx imports/
Produit dans le dossier de sortie :
- Book_Hunter_Livres_verifies.xlsx : une seule feuille, exactement Titre, Auteur, Éditeur,
  Année de parution, ISBN. Cellule orange = valeur d'origine qu'aucune source n'a confirmée ;
  cellule vide = introuvable (rien n'est inventé).
- rapport_enrichissement.md : chiffres, doublons fusionnés, valeurs corrigées, cellules vides.
- provenance.csv : pour chaque ligne et chaque colonne, la source utilisée.
Et config/isbn_base.csv, la base que le bot importe.
"""
from __future__ import annotations

import csv
import os
import sys
import unicodedata
from collections import Counter
from pathlib import Path

import openpyxl
import requests
from openpyxl.styles import Font, PatternFill

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from bookhunting import isbnbase, pricegap  # noqa: E402

COLS = isbnbase.COLUMNS
ORANGE = PatternFill("solid", fgColor="FFFCE4D6")


def fold(s) -> str:
    s = unicodedata.normalize("NFKD", str(s or "")).encode("ascii", "ignore").decode().lower()
    return " ".join("".join(c if c.isalnum() else " " for c in s).split())


def load(path: Path):
    ws = openpyxl.load_workbook(path)["Livres"]
    header = [c.value for c in ws[1]]
    rows = []
    for cells in ws.iter_rows(min_row=2):
        r = {h: c.value for h, c in zip(header, cells)}
        if not any(v not in (None, "") for v in r.values()):
            continue
        r["_yellow"] = {h for h, c in zip(header, cells) if c.fill.fill_type and c.fill.fgColor.rgb == "FFFFF2CC"}
        rows.append(r)
    return rows


def dedupe(rows):
    """Même ISBN (10 ou 13) = même édition : une seule ligne, champs vides complétés par les doublons.
    Sans ISBN : doublon seulement si titre ET auteur identiques."""
    kept, index, merged = [], {}, []
    for r in rows:
        isbn = pricegap.normalize_isbn(str(r.get("ISBN") or ""))
        r["_isbn"] = isbn
        key = f"isbn:{isbn}" if isbn else (f"t:{fold(r['Titre'])}|{fold(r.get('Auteur'))}" if r.get("Titre") else None)
        if key and key in index:
            first = kept[index[key]]
            for c in COLS:
                if first.get(c) in (None, "") and r.get(c) not in (None, ""):
                    first[c] = r[c]
            merged.append((first.get("Titre"), r.get("Titre"), isbn or "sans ISBN"))
            continue
        if key:
            index[key] = len(kept)
        kept.append(r)
    return kept, merged


def main(src: str, outdir: str) -> int:
    out = Path(outdir)
    out.mkdir(parents=True, exist_ok=True)
    rows, merged = dedupe(load(Path(src)))
    isbns = [r["_isbn"] for r in rows if r["_isbn"]]
    http = requests.Session()
    http.headers["User-Agent"] = isbnbase.UA
    errors = Counter()

    bnf: dict[str, dict] = {}
    for i in range(0, len(isbns), 10):
        batch = isbns[i:i + 10]
        try:
            bnf.update(isbnbase.bnf_lookup(http, batch))
        except Exception as exc:  # noqa: BLE001
            errors[f"BnF : {type(exc).__name__} {str(exc)[:80]}"] += 1
        if i % 200 == 0:
            print(f"BnF {i}/{len(isbns)} : {len(bnf)} notices", flush=True)

    # Google Books puis Open Library : pour les ISBN sans notice BnF, ou notice BnF incomplète
    def incomplete(i):
        n = bnf.get(i)
        return not n or not (n["title"] and n["authors"] and n["publisher"] and n["year"])

    gb: dict[str, dict] = {}
    key = os.getenv("GOOGLE_BOOKS_API_KEY", "").strip() or None
    fails = 0
    gb_todo = [i for i in isbns if incomplete(i)]
    for k, i in enumerate(gb_todo):
        if fails >= 5:              # quota épuisé : on n'insiste pas, Open Library prend le relais
            errors[f"Google Books : arrêt après 5 refus consécutifs ({len(gb_todo) - k} ISBN non interrogés)"] += 1
            break
        try:
            n = isbnbase.gbooks_lookup(http, i, key)
            fails = 0
            if n:
                gb[i] = n
        except Exception as exc:  # noqa: BLE001
            fails += 1
            errors[f"Google Books : {type(exc).__name__} {str(exc)[:80]}"] += 1
        if k % 100 == 0:
            print(f"Google Books {k}/{len(gb_todo)} : {len(gb)} notices", flush=True)
    print(f"Google Books : {len(gb)} notices", flush=True)

    ol: dict[str, dict] = {}
    todo = [i for i in isbns if incomplete(i)]
    for j in range(0, len(todo), 40):
        try:
            ol.update(isbnbase.openlib_lookup(http, todo[j:j + 40]))
        except Exception as exc:  # noqa: BLE001
            errors[f"Open Library : {type(exc).__name__} {str(exc)[:80]}"] += 1
    print(f"Open Library : {len(ol)} notices", flush=True)

    final, provs, changes = [], [], []
    for r in rows:
        i = r["_isbn"]
        notices = [n for n in (bnf.get(i), gb.get(i), ol.get(i)) if n] if i else []
        new, prov = isbnbase.merge(r, notices)
        new["ISBN"] = i or (str(r["ISBN"]) if r.get("ISBN") else None)
        for c in COLS[:4]:
            old = r.get(c)
            if old not in (None, "") and prov[c] not in ("origine", "introuvable") and fold(old) != fold(new[c]):
                changes.append((new["ISBN"] or "", c, old, new[c], prov[c], c in r["_yellow"]))
        new["_prov"], new["_yellow"] = prov, r["_yellow"]
        final.append(new)
        provs.append(prov)

    final.sort(key=lambda r: fold(r["Titre"]))
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Livres"
    ws.append(COLS)
    for c in ws[1]:
        c.font = Font(bold=True)
    for r in final:
        year = r.get("Année de parution")
        ws.append([r.get("Titre"), r.get("Auteur"), r.get("Éditeur"),
                   int(year) if str(year or "").isdigit() else (year or None), r.get("ISBN")])
        for col_idx, c in enumerate(COLS[:4], start=1):
            if r["_prov"][c] == "origine":
                ws.cell(ws.max_row, col_idx).fill = ORANGE
        ws.cell(ws.max_row, 5).number_format = "@"
    for letter, width in zip("ABCDE", (60, 30, 28, 18, 16)):
        ws.column_dimensions[letter].width = width
    ws.freeze_panes = "A2"
    wb.save(out / "Book_Hunter_Livres_verifies.xlsx")

    with (out / "provenance.csv").open("w", encoding="utf-8", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["ISBN", "Titre"] + [f"Source {c}" for c in COLS[:4]] + ["Lien notice"])
        for r in final:
            url = next((n.get("url") for n in (bnf.get(r["ISBN"]), gb.get(r["ISBN"]), ol.get(r["ISBN"])) if n), "")
            w.writerow([r["ISBN"] or "", r["Titre"]] + [r["_prov"][c] for c in COLS[:4]] + [url or ""])

    with isbnbase.BASE_CSV.open("w", encoding="utf-8", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(COLS)
        for r in final:
            w.writerow([r.get(c) if r.get(c) is not None else "" for c in COLS])

    stat = {c: Counter(p[c] for p in provs) for c in COLS[:4]}
    yellow_total = sum(len(r["_yellow"]) for r in final)
    yellow_ok = sum(1 for r in final for c in r["_yellow"] if r["_prov"][c] not in ("origine", "introuvable"))
    yellow_fixed = [ch for ch in changes if ch[5]]
    lines = ["# Rapport d'enrichissement ISBN", "",
             f"- Lignes lues : {len(final) + len(merged)} · doublons fusionnés : {len(merged)} · lignes finales : {len(final)}",
             f"- ISBN valides : {len(isbns)} · sans ISBN : {len(final) - len(isbns)}",
             f"- Notices trouvées : BnF {len(bnf)}, Google Books {len(gb)}, Open Library {len(ol)}",
             f"- Cellules jaunes vérifiées par une source : {yellow_ok}/{yellow_total}"
             f" (dont {len(yellow_fixed)} corrigées)", "", "## Provenance par colonne", "",
             "| Colonne | BnF | Google Books | Open Library | Valeur d'origine non confirmée | Vide (introuvable) |",
             "|---|---|---|---|---|---|"]
    for c in COLS[:4]:
        s = stat[c]
        lines.append(f"| {c} | {s['BnF']} | {s['Google Books']} | {s['Open Library']} | {s['origine']} | {s['introuvable']} |")
    if errors:
        lines += ["", "## Erreurs réseau", ""] + [f"- {k} × {v}" for k, v in errors.items()]
    lines += ["", "## Doublons fusionnés", ""] + ([f"- {a} ← {b} ({i})" for a, b, i in merged] or ["- aucun"])
    lines += ["", f"Autres valeurs d'origine remplacées par la notice de l'ISBN : {len(changes) - len(yellow_fixed)}"
              " (détail dans provenance.csv)"]
    lines += ["", "## Cellules jaunes corrigées", "", "| ISBN | Colonne | Avant | Après | Source |", "|---|---|---|---|---|"]
    lines += [f"| {i} | {c} | {str(a)[:60]} | {str(b)[:60]} | {s} |" for i, c, a, b, s, _ in yellow_fixed]
    lines += ["", "## Lignes sans ISBN (gardées telles quelles, non vérifiables)", ""]
    lines += [f"- {r['Titre']}" for r in final if not r["ISBN"]]
    (out / "rapport_enrichissement.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    print("\n".join(lines[:16]))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1], sys.argv[2]))
