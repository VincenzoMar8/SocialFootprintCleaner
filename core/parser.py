"""Parsing date/testi, classificazione, filtri ed export JSON/CSV (senza Playwright)."""

from __future__ import annotations

import calendar
import csv
import hashlib
import json
import re
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Iterable, Sequence

from core.models import CleanerReport, ItemType, PostItem, ScanFilter

_MONTH_MAP: dict[str, int] = {
    # Italiano
    "gennaio": 1, "gen": 1, "gen.": 1,
    "febbraio": 2, "feb": 2, "feb.": 2,
    "marzo": 3, "mar": 3, "mar.": 3,
    "aprile": 4, "apr": 4, "apr.": 4,
    "maggio": 5, "mag": 5, "mag.": 5,
    "giugno": 6, "giu": 6, "giu.": 6,
    "luglio": 7, "lug": 7, "lug.": 7,
    "agosto": 8, "ago": 8, "ago.": 8,
    "settembre": 9, "set": 9, "sett": 9, "set.": 9, "sett.": 9,
    "ottobre": 10, "ott": 10, "ott.": 10,
    "novembre": 11, "nov": 11, "nov.": 11,
    "dicembre": 12, "dic": 12, "dic.": 12,
    # Inglese
    "january": 1, "jan": 1, "jan.": 1,
    "february": 2,
    "march": 3,
    "april": 4,
    "may": 5,
    "june": 6, "jun": 6, "jun.": 6,
    "july": 7, "jul": 7, "jul.": 7,
    "august": 8, "aug": 8, "aug.": 8,
    "september": 9, "sep": 9, "sept": 9, "sep.": 9, "sept.": 9,
    "october": 10, "oct": 10, "oct.": 10,
    "november": 11,
    "december": 12, "dec": 12, "dec.": 12,
}

DEFAULT_SHARED_PATTERNS: tuple[str, ...] = (
    "ha condiviso un post",
    "ha condiviso un link",
    "ha condiviso un video",
    "ha condiviso una foto",
    "ha condiviso un ricordo",
    "ha condiviso un reel",
    "ha condiviso una pagina",
    "ha condiviso un evento",
    "ha condiviso il post",
    "ha condiviso la foto",
    "ha condiviso il video",
    "ha condiviso un ",
    "ha condiviso una ",
    "ha condiviso il ",
    "ha condiviso la ",
    "hai condiviso un post",
    "hai condiviso un link",
    "hai condiviso un video",
    "hai condiviso una foto",
    "hai condiviso un ricordo",
    "hai condiviso un reel",
    "hai condiviso il post",
    "hai condiviso la foto",
    "hai condiviso il video",
    "hai condiviso un ",
    "hai condiviso una ",
    "hai condiviso il ",
    "hai condiviso la ",
    "shared a post",
    "shared a link",
    "shared a video",
    "shared a photo",
    "shared a memory",
    "shared a reel",
    "shared a page",
    "shared an event",
    "shared an album",
    "you shared a ",
    "you shared an ",
    "you shared ",
)

DEFAULT_OWN_POST_PATTERNS: tuple[str, ...] = (
    "ha aggiornato la sua immagine del profilo",
    "ha aggiornato la sua foto di copertina",
    "hai aggiornato la tua immagine del profilo",
    "hai aggiornato la tua foto di copertina",
    "updated their profile picture",
    "updated their cover photo",
    "updated your profile picture",
    "updated your cover photo",
    "ha pubblicato una foto",
    "ha pubblicato un video",
    "ha pubblicato un post",
    "hai pubblicato",
    "si sente",
    "is feeling",
)

DEFAULT_HEADER_SHARE_REGEXES: tuple[str, ...] = (
    r"\bha condiviso\b",
    r"\bhai condiviso\b",
    r"\bshared (?:a|an|the|this|someone's)\b",
    r"\byou shared\b",
    r"\bpost condiviso\b",
    r"\bshared post\b",
)

DEFAULT_GHOST_STATUS_PATTERNS: tuple[str, ...] = (
    "ha aggiornato il suo stato",
    "hai aggiornato il tuo stato",
    "updated their status",
    "updated his status",
    "updated her status",
    "updated your status",
)

_WHITESPACE_RE = re.compile(r"\s+")
_ISO_DATE_RE = re.compile(r"\b(\d{4})-(\d{1,2})-(\d{1,2})\b")
_NUMERIC_DATE_RE = re.compile(r"\b(\d{1,2})[/-](\d{1,2})[/-](\d{2,4})\b")
_DAY_MONTH_YEAR_RE = re.compile(
    r"\b(\d{1,2})\s+([a-zà-ù.]+)(?:\s+(\d{4}))?\b", re.IGNORECASE
)
_MONTH_DAY_YEAR_RE = re.compile(
    r"\b([a-zà-ù.]+)\s+(\d{1,2})(?:,\s*(\d{4})|\s+(\d{4}))?\b", re.IGNORECASE
)
_RELATIVE_RE = re.compile(
    r"^\s*(\d+)\s*(s|sec|second[oi]?|m|min|minut[oi]?|h|hr|hrs|or[ae]|hours?|"
    r"g|giorn[oi]?|d|days?|sett\.?|settiman[ae]|w|weeks?|mes[ei]|mo|months?|"
    r"ann[oi]?|y|years?)(?:\s+(?:fa|ago))?\s*$",
    re.IGNORECASE,
)


def _subtract_months(ref: date, months: int) -> date:
    """Sottrae ``months`` mesi gestendo correttamente il fine mese."""
    total_months = (ref.year * 12 + (ref.month - 1)) - months
    year = total_months // 12
    month = (total_months % 12) + 1
    max_day = calendar.monthrange(year, month)[1]
    return date(year, month, min(ref.day, max_day))


def _safe_date(year: int, month: int, day: int) -> date | None:
    """Costruisce un ``date`` restituendo ``None`` se i valori sono invalidi."""
    try:
        return date(year, month, day)
    except ValueError:
        return None


def parse_facebook_date(
    raw_text: str,
    reference_date: date | None = None,
) -> date | None:
    """Converte una data testuale di Facebook (IT/EN, relativa o assoluta) in ``date``.

    Esempi supportati:
        - ``"2024-05-12"``, ``"12/05/2024"``, ``"12/05/24"``
        - ``"14 marzo 2024 alle ore 18:30"``, ``"14 marzo"``, ``"14 mar 2023"``
        - ``"March 14, 2024"``, ``"March 14"``, ``"14 March 2024"``
        - ``"Oggi"``, ``"Ieri alle ore 09:00"``, ``"Yesterday"``, ``"Adesso"``, ``"Just now"``
        - ``"2 h"``, ``"3 giorni fa"``, ``"2 sett"``, ``"1 mese fa"``, ``"2 years ago"``

    Args:
        raw_text: Stringa estratta dal timestamp del post.
        reference_date: Data di riferimento per risoluzioni relative (default: oggi).

    Returns:
        Oggetto ``datetime.date`` oppure ``None`` se non riconoscibile.
    """
    if not raw_text:
        return None

    ref = reference_date or date.today()
    cleaned = _WHITESPACE_RE.sub(" ", raw_text).strip().lower()
    if not cleaned:
        return None

    # Parole chiave immediate
    if any(token in cleaned for token in ("adesso", "ora", "poco fa", "just now", "oggi", "today")):
        if cleaned in ("adesso", "ora", "poco fa", "just now", "oggi", "today") or cleaned.startswith(
            ("oggi ", "today ")
        ):
            return ref
    if cleaned in ("ieri", "yesterday") or cleaned.startswith(("ieri ", "yesterday ")):
        return ref - timedelta(days=1)

    # Formato ISO YYYY-MM-DD
    iso_match = _ISO_DATE_RE.search(cleaned)
    if iso_match:
        return _safe_date(
            int(iso_match.group(1)),
            int(iso_match.group(2)),
            int(iso_match.group(3)),
        )

    # Formati relativi ("3 giorni fa", "2 h", "1 mese fa", "5m")
    rel_match = _RELATIVE_RE.match(cleaned)
    if rel_match:
        amount = int(rel_match.group(1))
        unit = rel_match.group(2).lower().rstrip(".")
        if unit in ("s", "sec", "secondo", "secondi", "m", "min", "minuto", "minuti", "h", "hr", "hrs", "ora", "ore", "hour", "hours"):
            return ref
        if unit in ("g", "giorno", "giorni", "d", "day", "days"):
            return ref - timedelta(days=amount)
        if unit in ("sett", "settimana", "settimane", "w", "week", "weeks"):
            return ref - timedelta(weeks=amount)
        if unit in ("mese", "mesi", "mo", "month", "months"):
            return _subtract_months(ref, amount)
        if unit in ("anno", "anni", "y", "year", "years"):
            return _subtract_months(ref, amount * 12)

    # Formato numerico europeo DD/MM/YYYY o DD-MM-YY
    num_match = _NUMERIC_DATE_RE.search(cleaned)
    if num_match:
        day, month, year = int(num_match.group(1)), int(num_match.group(2)), int(num_match.group(3))
        if year < 100:
            year += 2000
        return _safe_date(year, month, day)

    # Formato "14 marzo 2024" oppure "14 marzo"
    for match in _DAY_MONTH_YEAR_RE.finditer(cleaned):
        day = int(match.group(1))
        month_name = match.group(2).lower()
        month = _MONTH_MAP.get(month_name)
        if month is None:
            continue
        if match.group(3):
            year = int(match.group(3))
            return _safe_date(year, month, day)
        candidate = _safe_date(ref.year, month, day)
        if candidate and candidate > ref:
            candidate = _safe_date(ref.year - 1, month, day)
        return candidate

    # Formato inglese "March 14, 2024" oppure "March 14"
    for match in _MONTH_DAY_YEAR_RE.finditer(cleaned):
        month_name = match.group(1).lower()
        month = _MONTH_MAP.get(month_name)
        if month is None:
            continue
        day = int(match.group(2))
        year_str = match.group(3) or match.group(4)
        if year_str:
            return _safe_date(int(year_str), month, day)
        candidate = _safe_date(ref.year, month, day)
        if candidate and candidate > ref:
            candidate = _safe_date(ref.year - 1, month, day)
        return candidate

    return None


def is_decoy_preview_text(text: str) -> bool:
    """Riconosce testi decoy/placeholder di Facebook Comet da scartare come anteprima."""
    cleaned = _WHITESPACE_RE.sub(" ", (text or "")).strip().lower()
    return cleaned in (
        "",
        "facebook",
        "mi piace",
        "like",
        "commenta",
        "comment",
        "condividi",
        "share",
        "altro...",
        "altro",
        "see more",
    )


def normalize_text_preview(text: str, max_length: int = 160) -> str:
    """Compatta spazi multipli e tronca il testo di anteprima in modo leggibile."""
    if not text:
        return ""
    compact = _WHITESPACE_RE.sub(" ", text).strip()
    if len(compact) <= max_length:
        return compact
    return compact[: max_length - 1].rstrip() + "…"


def extract_header_text(full_text: str, max_lines: int = 2, max_chars: int = 220) -> str:
    """Estrae solo l'intestazione iniziale di un post per evitare falsi positivi nel corpo.

    Ignora separatori puntati come ``·`` o ``•`` così da catturare header
    spezzati su più nodi (es. ``Nome`` + ``·`` + ``ha condiviso un post``)
    senza includere il corpo del messaggio personale dell'utente.
    """
    if not full_text:
        return ""
    lines: list[str] = []
    for raw_line in full_text.splitlines():
        cleaned = raw_line.strip()
        if not cleaned or cleaned in ("·", "•", "-", "|", "."):
            continue
        lines.append(cleaned)
        if len(lines) >= max_lines:
            break
    header = " ".join(lines)
    return _WHITESPACE_RE.sub(" ", header).strip()[:max_chars]


def detect_share_indicator(
    full_text: str,
    shared_patterns: Sequence[str] | None = None,
    header_regexes: Sequence[str] | None = None,
    own_post_patterns: Sequence[str] | None = None,
    aria_labels: Sequence[str] = (),
    has_embedded_post: bool = False,
    embedded_source_label: str = "",
    is_ghost_empty_post: bool = False,
    ghost_status_patterns: Sequence[str] | None = None,
    external_media_domain: str = "",
) -> tuple[ItemType, str]:
    """Classifica in modo prudente un elemento come ``condivisione``, ``post_fantasma`` o ``post``.

    Per proteggere i post originali dell'utente, la ricerca testuale avviene
    SOLO sull'intestazione del post (prime righe) e sugli attributi ``aria-label``,
    mai in mezzo al corpo libero del messaggio. Riconosce:
    - intestazioni esplicite (``ha condiviso``, ``hai condiviso``, ``shared``);
    - schede sorgente incorporate di un altro autore/pagina/gruppo (sia sopra
      sia sotto l'immagine, es. ``Author ▸ Group``, ``Verified Page``,
      ``Example Page``);
    - GIF/media esterni condivisi senza testo personale (es. ``MEDIA.GIPHY.COM``,
      ``WWW.HILARIOUSGIFS.COM``, ``I.PINIMG.COM``);
    - post fantasma vuoti (es. ``ha aggiornato il suo stato.`` senza testo,
      media o allegati).

    Returns:
        Coppia ``(ItemType, motivo_rilevamento)``.
    """
    clean_embedded = _WHITESPACE_RE.sub(" ", (embedded_source_label or "")).strip()
    clean_domain = _WHITESPACE_RE.sub(" ", (external_media_domain or "")).strip().upper()
    if not full_text or not full_text.strip():
        if has_embedded_post or clean_embedded:
            suffix = f" ({clean_embedded[:80]})" if clean_embedded else ""
            return ItemType.SHARE, f"struttura:autore_diverso_incorporato{suffix}"
        if clean_domain:
            return ItemType.SHARE, f"struttura:media_esterno_condiviso ({clean_domain[:60]})"
        return ItemType.UNKNOWN, "testo_vuoto"

    header = extract_header_text(full_text).lower()
    aria_joined = " ".join(label.strip().lower() for label in aria_labels if label and label.strip())
    search_surfaces = [("header", header)]
    if aria_joined:
        search_surfaces.append(("aria", aria_joined))

    patterns = shared_patterns if shared_patterns is not None else DEFAULT_SHARED_PATTERNS
    regex_list = header_regexes if header_regexes is not None else DEFAULT_HEADER_SHARE_REGEXES
    own_patterns = own_post_patterns if own_post_patterns is not None else DEFAULT_OWN_POST_PATTERNS
    ghost_patterns = (
        ghost_status_patterns
        if ghost_status_patterns is not None
        else DEFAULT_GHOST_STATUS_PATTERNS
    )

    # 1) Segnale esplicito: header/aria contiene "ha condiviso"/"hai condiviso"/"shared"
    for surface_name, text in search_surfaces:
        for pattern in patterns:
            pat = pattern.lower()
            if pat in text:
                return ItemType.SHARE, f"{surface_name}:{pattern.strip()}"
        for raw_re in regex_list:
            try:
                if re.search(raw_re, text, re.IGNORECASE):
                    return ItemType.SHARE, f"{surface_name}_re:{raw_re}"
            except re.error:
                continue

    # 2) Segnale strutturale forte (anche quando manca la scritta "ha condiviso"):
    #    blocco sorgente incorporato (sopra o sotto il contenuto) con un autore/pagina/gruppo diverso
    #    (prima della barra Mi piace/Commenta/Condividi).
    if has_embedded_post or clean_embedded:
        suffix = f" ({clean_embedded[:80]})" if clean_embedded else ""
        return ItemType.SHARE, f"struttura:autore_diverso_incorporato{suffix}"

    # 3) GIF/media esterni condivisi senza messaggio personale (es. MEDIA.GIPHY.COM)
    if clean_domain:
        return ItemType.SHARE, f"struttura:media_esterno_condiviso ({clean_domain[:60]})"

    # 4) Post fantasma vuoto (es. "ha aggiornato il suo stato." privo di testo, foto, video o link)
    if is_ghost_empty_post:
        for pattern in ghost_patterns:
            if pattern.lower() in header:
                return ItemType.GHOST, f"post_fantasma:stato_vuoto ({pattern.strip()})"
        return ItemType.GHOST, "post_fantasma:stato_vuoto"

    # 5) Indicatori espliciti di post/azione personale (es. foto profilo, copertina, stato con contenuto)
    for pattern in own_patterns:
        if pattern.lower() in header:
            return ItemType.POST, f"post_personale:{pattern.strip()}"

    return ItemType.POST, "nessun_indicatore_condivisione"


def classify_item_type(
    full_text: str,
    shared_patterns: Sequence[str] | None = None,
) -> ItemType:
    """Classifica un elemento come ``condivisione`` o ``post`` usando solo l'intestazione."""
    item_type, _ = detect_share_indicator(full_text, shared_patterns=shared_patterns)
    return item_type


def build_item_id(
    url_or_dom_id: str,
    date_raw: str,
    text_preview: str,
) -> str:
    """Genera un identificativo stabile per la deduplicazione locale degli elementi."""
    if url_or_dom_id and url_or_dom_id.strip():
        seed = url_or_dom_id.strip()
    else:
        seed = f"{date_raw.strip()}|{text_preview.strip()[:120]}"
    return hashlib.sha1(seed.encode("utf-8", errors="ignore")).hexdigest()[:16]


def matches_filter(item: PostItem, scan_filter: ScanFilter) -> tuple[bool, str]:
    """Verifica se un ``PostItem`` soddisfa i criteri del ``ScanFilter``.

    Returns:
        Coppia ``(idoneo, motivo)``. ``motivo`` spiega l'eventuale esclusione.
    """
    if scan_filter.item_type_filter is not None:
        if scan_filter.item_type_filter == ItemType.SHARE and scan_filter.include_ghost_posts:
            if item.item_type not in (ItemType.SHARE, ItemType.GHOST):
                return False, f"tipo '{item.item_type.value}' diverso da 'condivisione'/'post_fantasma'"
        elif item.item_type != scan_filter.item_type_filter:
            return False, f"tipo '{item.item_type.value}' diverso da '{scan_filter.item_type_filter.value}'"

    if scan_filter.keyword and scan_filter.keyword.strip():
        kw = scan_filter.keyword.strip().lower()
        haystack = f"{item.text_preview} {item.url_or_dom_id} {item.date_raw}".lower()
        if kw not in haystack:
            return False, f"parola chiave '{scan_filter.keyword.strip()}' non trovata"

    if scan_filter.start_date or scan_filter.end_date:
        if item.parsed_date is None:
            if not scan_filter.include_unknown_dates:
                return False, "data non riconosciuta (esclusa dal filtro)"
        else:
            if scan_filter.start_date and item.parsed_date < scan_filter.start_date:
                return False, f"data {item.parsed_date.isoformat()} precedente a {scan_filter.start_date.isoformat()}"
            if scan_filter.end_date and item.parsed_date > scan_filter.end_date:
                return False, f"data {item.parsed_date.isoformat()} successiva a {scan_filter.end_date.isoformat()}"

    return True, "corrisponde ai filtri"


def deduplicate_items(items: Iterable[PostItem]) -> list[PostItem]:
    """Rimuove elementi duplicati preservando l'ordine originale."""
    seen: set[str] = set()
    unique: list[PostItem] = []
    for item in items:
        if item.item_id in seen:
            continue
        seen.add(item.item_id)
        unique.append(item)
    return unique


def validate_confirmation_phrase(user_input: str, expected_phrase: str) -> bool:
    """Confronta la frase di conferma esplicita (case-sensitive dopo strip)."""
    return user_input.strip() == expected_phrase.strip()


def export_items_json(
    items: Sequence[PostItem],
    output_path: Path,
    metadata: dict | None = None,
) -> Path:
    """Esporta gli elementi scansionati/elaborati in un file JSON UTF-8."""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "exported_at": datetime.now().isoformat(timespec="seconds"),
        "count": len(items),
        "metadata": metadata or {},
        "items": [item.to_dict() for item in items],
    }
    output_path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return output_path


def export_items_csv(items: Sequence[PostItem], output_path: Path) -> Path:
    """Esporta gli elementi scansionati/elaborati in un file CSV UTF-8 con BOM."""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    fieldnames = [
        "item_id",
        "date",
        "date_raw",
        "type",
        "share_reason",
        "text_preview",
        "url_or_dom_id",
        "source",
        "action_taken",
        "reason",
    ]
    with output_path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames)
        writer.writeheader()
        for item in items:
            writer.writerow(item.to_dict())
    return output_path


def export_report(
    report: CleanerReport,
    logs_dir: Path,
    export_json: bool = True,
    export_csv: bool = True,
) -> CleanerReport:
    """Salva i log JSON/CSV del report nella cartella configurata e aggiorna i percorsi."""
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    prefix = f"{report.mode.value}_{report.source.value}_{timestamp}"

    if export_json:
        json_path = export_items_json(
            report.items,
            logs_dir / f"{prefix}.json",
            metadata=report.summary_dict(),
        )
        report.exported_json_path = str(json_path)

    if export_csv:
        csv_path = export_items_csv(
            report.items,
            logs_dir / f"{prefix}.csv",
        )
        report.exported_csv_path = str(csv_path)

    return report
