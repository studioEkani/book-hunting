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
    ebay_category_ids: str = "267"     # 267 = Livres, BD, revues
    active: bool = True


def load_yaml_searches(path: Path) -> tuple[dict, list[SearchSpec]]:
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    defaults = data.get("defaults", {})
    specs = []
    for raw in data.get("searches", []):
        merged = {**defaults, **raw}
        specs.append(SearchSpec(
            name=merged["name"],
            query=merged["query"],
            mode=merged.get("mode", "opportunity"),
            category=merged.get("category", "Livre"),
            max_price=merged.get("max_price"),
            marketplaces=list(merged.get("marketplaces", ["EBAY_FR"])),
            ebay_category_ids=str(merged.get("ebay_category_ids", "267")),
            active=merged.get("active", True),
        ))
    return data, specs
