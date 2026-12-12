"""Lecture de la configuration : secrets (variables d'environnement) + recherches (YAML)."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DB = ROOT / "data" / "bookhunting.db"
DEFAULT_SEARCHES = ROOT / "config" / "searches.yaml"


def _load_dotenv(path: Path) -> None:
    """Charge un fichier .env local (tests sur PC). Sur GitHub, les secrets arrivent déjà en env."""
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip())


@dataclass
class Settings:
    telegram_token: str = ""
    telegram_chat_id: str = ""
    ebay_client_id: str = ""
    ebay_client_secret: str = ""
    google_books_key: str = ""
    db_path: Path = DEFAULT_DB
    searches_path: Path = DEFAULT_SEARCHES
    dry_run: bool = False
    force_gaps: bool = False
    intel_time_budget: float = 150.0

    @classmethod
    def from_env(cls) -> "Settings":
        _load_dotenv(ROOT / ".env")
        return cls(
            telegram_token=os.getenv("TELEGRAM_BOT_TOKEN", "").strip(),
            telegram_chat_id=os.getenv("TELEGRAM_CHAT_ID", "").strip(),
            ebay_client_id=os.getenv("EBAY_CLIENT_ID", "").strip(),
            ebay_client_secret=os.getenv("EBAY_CLIENT_SECRET", "").strip(),
            google_books_key=os.getenv("GOOGLE_BOOKS_API_KEY", "").strip(),
            intel_time_budget=float(os.getenv("INTEL_TIME_BUDGET", "150")),
            db_path=Path(os.getenv("BOOKHUNTING_DB", str(DEFAULT_DB))),
            searches_path=Path(os.getenv("BOOKHUNTING_SEARCHES", str(DEFAULT_SEARCHES))),
            dry_run=os.getenv("DRY_RUN", "").lower() in {"1", "true", "yes"},
        )


@dataclass
class SearchSpec:
    """Une recherche à exécuter (issue du YAML ou ajoutée depuis Telegram)."""
    name: str
    query: str
    mode: str = "opportunity"          # "wishlist" ou "opportunity"
    category: str = "Livre"            # Livre, Manga, BD, Comics
    max_price: float | None = None
    marketplaces: list[str] = field(default_factory=lambda: ["EBAY_FR"])
    ebay_category_ids: str = "267"     # 267 = Livres, BD, revues ; "" = toutes les catégories eBay
    active: bool = True
    every_hours: float | None = None   # fréquence propre (ex. 24 = une fois par jour) ; None = à chaque chasse


def _spec(merged: dict) -> SearchSpec:
    return SearchSpec(
        name=merged["name"],
        query=merged["query"],
        mode=merged.get("mode", "opportunity"),
        category=merged.get("category", "Livre"),
        max_price=merged.get("max_price"),
        marketplaces=list(merged.get("marketplaces", ["EBAY_FR"])),
        ebay_category_ids=str(merged.get("ebay_category_ids", "267") or ""),
        active=merged.get("active", True),
        every_hours=merged.get("every_hours"),
    )


def load_yaml_searches(path: Path) -> tuple[dict, list[SearchSpec]]:
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    defaults = data.get("defaults", {})
    specs = []
    for raw in data.get("searches") or []:
        specs.append(_spec({**defaults, **raw}))
    # Groupes : mêmes réglages (catégorie, fréquence, pays, budget) pour une liste de requêtes.
    # Une requête = une ligne ; le nom affiché est « préfixe · requête ».
    for group in data.get("search_groups") or []:
        common = {k: v for k, v in group.items() if k not in ("queries", "prefix")}
        prefix = group.get("prefix") or common.get("category", "")
        for q in group.get("queries") or []:
            entry = {"query": q} if isinstance(q, str) else dict(q)
            entry.setdefault("name", f"{prefix} · {entry.get('label') or entry['query']}"[:80])
            entry.pop("label", None)
            specs.append(_spec({**defaults, "mode": "wishlist", **common, **entry}))
    return data, specs


def retired_searches(data: dict) -> list[str]:
    """Recherches retirées (nom ou requête), supprimées de la base au prochain passage."""
    return [str(x) for x in data.get("retired") or []]
