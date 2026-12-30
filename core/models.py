"""Modelli dati condivisi tra detector, parser, cleaner e interfaccia grafica."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from enum import Enum
from typing import Any


class SessionStatus(str, Enum):
    """Possible Facebook session states displayed in the UI."""

    LOGGED_IN = "Logged in"
    LOGGED_OUT = "Logged out / Manual login required"
    CHECKPOINT = "Checkpoint / Verification required"
    DISCONNECTED = "Browser disconnected"
    UNKNOWN = "Unknown status / Error"


class SafetyAlertType(str, Enum):
    """Tipologie di blocco/sicurezza che forzano la pausa immediata."""

    NONE = "none"
    CAPTCHA = "captcha"
    RATE_LIMIT = "rate_limit"
    SECURITY_MODAL = "security_modal"
    CHECKPOINT = "checkpoint"
    LOGGED_OUT = "logged_out"


class ItemType(str, Enum):
    """Classificazione dell'elemento trovato nel profilo o nel Registro attività."""

    POST = "post"
    SHARE = "condivisione"
    GHOST = "post_fantasma"
    UNKNOWN = "sconosciuto"


class TargetSource(str, Enum):
    """Origine di scansione/pulizia."""

    PROFILE = "profilo"
    ACTIVITY_LOG = "registro_attivita"


class RunMode(str, Enum):
    """Modalità operativa del motore."""

    DRY_RUN = "dry_run"
    DELETE = "delete"


@dataclass
class SessionCheckResult:
    """Risultato strutturato di una verifica di sessione."""

    status: SessionStatus
    url: str = ""
    details: str = ""
    safety_alert: SafetyAlertType = SafetyAlertType.NONE
    matched_indicator: str = ""
    checked_at: str = field(default_factory=lambda: datetime.now().isoformat(timespec="seconds"))


@dataclass
class PostItem:
    """Rappresentazione normalizzata di un post o condivisione rilevata."""

    item_id: str
    item_type: ItemType
    date_raw: str = ""
    parsed_date: date | None = None
    text_preview: str = ""
    url_or_dom_id: str = ""
    source: TargetSource = TargetSource.PROFILE
    action_taken: str = "scansionato"
    reason: str = ""
    share_reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        """Serializza l'elemento in un dizionario pronto per JSON/CSV."""
        return {
            "item_id": self.item_id,
            "date": self.parsed_date.isoformat() if self.parsed_date else "",
            "date_raw": self.date_raw,
            "type": self.item_type.value,
            "share_reason": self.share_reason,
            "text_preview": self.text_preview,
            "url_or_dom_id": self.url_or_dom_id,
            "source": self.source.value,
            "action_taken": self.action_taken,
            "reason": self.reason,
        }


@dataclass
class ScanFilter:
    """Filtri applicabili a scansione ed eliminazione."""

    start_date: date | None = None
    end_date: date | None = None
    item_type_filter: ItemType | None = None  # None = tutti
    keyword: str = ""
    max_items: int | None = None  # None = illimitato (si ferma solo a fine feed o fuori range)
    include_unknown_dates: bool = True
    include_ghost_posts: bool = True

    def validate(
        self,
        require_date_range: bool = False,
        require_shares_only: bool = False,
    ) -> None:
        """Valida coerenza dell'intervallo temporale e dei limiti numerici.

        Raises:
            ValueError: Se i parametri del filtro non sono validi.
        """
        if self.max_items is not None and self.max_items < 0:
            raise ValueError("Il limite massimo di elementi non può essere negativo.")
        if self.start_date and self.end_date and self.start_date > self.end_date:
            raise ValueError(
                "La data iniziale non può essere successiva alla data finale."
            )
        if require_date_range and (self.start_date is None or self.end_date is None):
            raise ValueError(
                "Per l'eliminazione è obbligatorio selezionare un intervallo "
                "temporale esplicito (data iniziale e finale)."
            )
        if require_shares_only and self.item_type_filter != ItemType.SHARE:
            raise ValueError(
                "Protezione attiva: in eliminazione sono consentite solo le condivisioni "
                "('Solo condivisioni'). I post originali non verranno toccati."
            )


@dataclass
class CleanerStats:
    """Contatori progressivi durante scansione o eliminazione."""

    scanned: int = 0
    matched: int = 0
    deleted: int = 0
    skipped: int = 0
    errors: int = 0
    scrolls: int = 0


@dataclass
class CleanerReport:
    """Report finale restituito al termine di un'esecuzione."""

    mode: RunMode
    source: TargetSource
    started_at: str
    finished_at: str
    stopped_by_user: bool
    paused_by_safety: bool
    safety_reason: str
    stats: CleanerStats
    items: list[PostItem] = field(default_factory=list)
    exported_json_path: str = ""
    exported_csv_path: str = ""

    def summary_dict(self) -> dict[str, Any]:
        """Restituisce un riepilogo compatto serializzabile."""
        return {
            "mode": self.mode.value,
            "source": self.source.value,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "stopped_by_user": self.stopped_by_user,
            "paused_by_safety": self.paused_by_safety,
            "safety_reason": self.safety_reason,
            "stats": {
                "scanned": self.stats.scanned,
                "matched": self.stats.matched,
                "deleted": self.stats.deleted,
                "skipped": self.stats.skipped,
                "errors": self.stats.errors,
                "scrolls": self.stats.scrolls,
            },
            "exported_json_path": self.exported_json_path,
            "exported_csv_path": self.exported_csv_path,
        }
