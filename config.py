"""Configurazione centrale e caricamento dei selettori per SocialFootprintCleaner."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent
DATA_DIR = PROJECT_ROOT / "data"
LOGS_DIR = DATA_DIR / "logs"
DEFAULT_PROFILE_DIR = DATA_DIR / "browser_profile"
SELECTORS_PATH = PROJECT_ROOT / "selectors.json"

CONFIRMATION_PHRASE = "ELIMINA POST"
DEFAULT_CDP_URL = "http://127.0.0.1:9222"


@dataclass(frozen=True)
class BrowserSettings:
    """Impostazioni di avvio/connessione browser.

    Nota di sicurezza: ``headless`` è volutamente fissato a ``False`` per
    garantire visibilità continua, login manuale, gestione 2FA/checkpoint e
    supervisione utente durante ogni operazione.
    """

    mode: str = "persistent"  # "persistent" oppure "cdp"
    user_data_dir: Path = DEFAULT_PROFILE_DIR
    cdp_url: str = DEFAULT_CDP_URL
    channel: str = ""  # "", "msedge", "chrome"
    headless: bool = False
    viewport_width: int = 1280
    viewport_height: int = 860
    navigation_timeout_ms: int = 30_000
    action_timeout_ms: int = 10_000
    locale: str = "it-IT"

    def __post_init__(self) -> None:
        if self.headless:
            raise ValueError(
                "La modalità headless non è consentita: l'applicazione deve "
                "sempre girare con browser visibile per sicurezza."
            )
        if self.mode not in ("persistent", "cdp"):
            raise ValueError(f"Modalità browser non valida: {self.mode!r}")


@dataclass(frozen=True)
class DelaySettings:
    """Intervalli di pausa randomizzati (in secondi) per un'automazione prudente."""

    action_min_s: float = 1.2
    action_max_s: float = 2.8
    scroll_min_s: float = 1.8
    scroll_max_s: float = 3.6
    post_delete_min_s: float = 2.5
    post_delete_max_s: float = 5.5
    poll_login_interval_s: float = 2.0


@dataclass(frozen=True)
class AppConfig:
    """Configurazione globale dell'applicazione."""

    app_name: str = "SocialFootprintCleaner"
    default_dry_run: bool = True
    default_max_items: int | None = None  # None = illimitato (fino a fine feed / range date)
    default_max_scrolls: int = 0  # 0 = nessun limite fisso di scroll
    max_stall_scrolls: int = 6
    early_stop_older_streak: int = 3
    confirmation_phrase: str = CONFIRMATION_PHRASE
    data_dir: Path = DATA_DIR
    logs_dir: Path = LOGS_DIR
    selectors_path: Path = SELECTORS_PATH
    browser: BrowserSettings = field(default_factory=BrowserSettings)
    delays: DelaySettings = field(default_factory=DelaySettings)


def ensure_runtime_dirs(config: AppConfig | None = None) -> None:
    """Crea le directory locali per profilo browser e log esportati."""
    cfg = config or AppConfig()
    cfg.data_dir.mkdir(parents=True, exist_ok=True)
    cfg.logs_dir.mkdir(parents=True, exist_ok=True)
    cfg.browser.user_data_dir.mkdir(parents=True, exist_ok=True)


def load_selectors(path: Path | None = None) -> dict[str, Any]:
    """Carica e valida il file JSON dei selettori UI.

    Args:
        path: Percorso opzionale del file JSON. Se omesso usa ``selectors.json``.

    Returns:
        Dizionario con sezioni ``urls``, ``session``, ``safety``, ``feed``,
        ``actions`` e ``classification``.

    Raises:
        FileNotFoundError: Se il file non esiste.
        ValueError: Se mancano sezioni obbligatorie o il JSON non è valido.
    """
    target = path or SELECTORS_PATH
    if not target.exists():
        raise FileNotFoundError(f"File selettori non trovato: {target}")

    try:
        data = json.loads(target.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ValueError(f"JSON selettori non valido ({target}): {exc}") from exc

    required_sections = ("urls", "session", "safety", "feed", "actions", "classification")
    missing = [section for section in required_sections if section not in data]
    if missing:
        raise ValueError(
            f"Sezioni mancanti in {target.name}: {', '.join(missing)}"
        )

    return data
