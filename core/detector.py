"""Rilevamento affidabile di sessione Facebook, 2FA/checkpoint, captcha e rate limit."""

from __future__ import annotations

import threading
import time
from typing import TYPE_CHECKING, Any, Callable

from core.models import SafetyAlertType, SessionCheckResult, SessionStatus

if TYPE_CHECKING:
    from playwright.sync_api import Page

LogCallback = Callable[[str], None]


class SessionDetector:
    """Ispeziona la pagina attiva per determinare stato login ed eventuali blocchi.

    Tutti i selettori e pattern testuali provengono da ``selectors.json`` così
    possono essere aggiornati senza modificare il codice Python.
    """

    def __init__(self, selectors: dict[str, Any]) -> None:
        self.selectors = selectors
        self._urls = selectors["urls"]
        self._session_cfg = selectors["session"]
        self._safety_cfg = selectors["safety"]

    def check_session(
        self,
        page: Page,
        navigate_if_needed: bool = True,
    ) -> SessionCheckResult:
        """Verifica lo stato di autenticazione Facebook nella ``page`` fornita.

        Args:
            page: Pagina Playwright attiva.
            navigate_if_needed: Se ``True``, naviga su ``facebook.com`` quando
                la tab corrente non si trova già sul dominio Facebook.

        Returns:
            ``SessionCheckResult`` con stato leggibile per la UI e dettagli.
        """
        try:
            current_url = (page.url or "").lower()
            if navigate_if_needed and "facebook.com" not in current_url:
                page.goto(
                    self._urls["home"],
                    wait_until="domcontentloaded",
                    timeout=30_000,
                )
                page.wait_for_timeout(1200)
            return self.inspect_current_page(page)
        except Exception as exc:
            return SessionCheckResult(
                status=SessionStatus.UNKNOWN,
                url=getattr(page, "url", "") or "",
                details=f"Errore durante la verifica sessione: {exc}",
            )

    def inspect_current_page(self, page: Page) -> SessionCheckResult:
        """Analizza URL, DOM e testo visibile della pagina corrente senza navigare."""
        url = page.url or ""
        lower_url = url.lower()

        # 1) Controlla blocchi di sicurezza / captcha / rate limit
        safety_alert, indicator = self.detect_safety_block(page)
        if safety_alert == SafetyAlertType.CHECKPOINT:
            return SessionCheckResult(
                status=SessionStatus.CHECKPOINT,
                url=url,
                details="Rilevata pagina o richiesta di verifica / 2FA / checkpoint.",
                safety_alert=safety_alert,
                matched_indicator=indicator,
            )
        if safety_alert in (
            SafetyAlertType.CAPTCHA,
            SafetyAlertType.RATE_LIMIT,
            SafetyAlertType.SECURITY_MODAL,
        ):
            return SessionCheckResult(
                status=SessionStatus.CHECKPOINT,
                url=url,
                details=f"Rilevato blocco di sicurezza ({safety_alert.value}): {indicator}",
                safety_alert=safety_alert,
                matched_indicator=indicator,
            )

        # 2) Controllo URL espliciti di login
        for pattern in self._session_cfg.get("logged_out_url_patterns", []):
            if pattern.lower() in lower_url:
                return SessionCheckResult(
                    status=SessionStatus.LOGGED_OUT,
                    url=url,
                    details="Reindirizzato alla pagina di login. Effettua l'accesso manualmente nella finestra browser.",
                    safety_alert=SafetyAlertType.LOGGED_OUT,
                    matched_indicator=pattern,
                )

        # 3) Controllo form di login visibile
        login_sel = self._first_visible_selector(
            page, self._session_cfg.get("login_form_selectors", [])
        )
        if login_sel:
            return SessionCheckResult(
                status=SessionStatus.LOGGED_OUT,
                url=url,
                details="Form di login rilevato. Effettua il login manuale nella finestra browser.",
                safety_alert=SafetyAlertType.LOGGED_OUT,
                matched_indicator=login_sel,
            )

        # 4) Controllo indicatori affidabili di utente autenticato
        logged_in_sel = self._first_visible_selector(
            page, self._session_cfg.get("logged_in_selectors", [])
        )
        if logged_in_sel:
            return SessionCheckResult(
                status=SessionStatus.LOGGED_IN,
                url=url,
                details="Sessione autenticata rilevata correttamente.",
                safety_alert=SafetyAlertType.NONE,
                matched_indicator=logged_in_sel,
            )

        # 5) Fallback: se c'è un cookie c_user non garantisce UI sbloccata,
        # ma aiuta a distinguere pagine in caricamento da logout completo.
        if self._has_cookie(page, "c_user"):
            return SessionCheckResult(
                status=SessionStatus.LOGGED_IN,
                url=url,
                details="Rilevata sessione attiva (verifica visivamente la pagina).",
                safety_alert=SafetyAlertType.NONE,
                matched_indicator="cookie:c_user",
            )

        return SessionCheckResult(
            status=SessionStatus.LOGGED_OUT,
            url=url,
            details="Indicatori di sessione autenticata non trovati. Effettua il login manuale.",
            safety_alert=SafetyAlertType.LOGGED_OUT,
            matched_indicator="no_logged_in_indicators",
        )

    def detect_safety_block(self, page: Page) -> tuple[SafetyAlertType, str]:
        """Rileva captcha, rate limit, modali di sicurezza o checkpoint.

        Non tenta MAI di risolvere o aggirare captcha/verifiche: serve solo a
        mettere immediatamente in pausa l'automazione.
        """
        lower_url = (page.url or "").lower()

        for pattern in self._session_cfg.get("checkpoint_url_patterns", []):
            if pattern.lower() in lower_url:
                return SafetyAlertType.CHECKPOINT, f"url:{pattern}"

        captcha_sel = self._first_visible_selector(
            page, self._safety_cfg.get("captcha_selectors", [])
        )
        if captcha_sel:
            return SafetyAlertType.CAPTCHA, f"selector:{captcha_sel}"

        sec_modal_sel = self._first_visible_selector(
            page, self._safety_cfg.get("security_modal_selectors", [])
        )
        if sec_modal_sel:
            return SafetyAlertType.SECURITY_MODAL, f"selector:{sec_modal_sel}"

        body_text = self._safe_body_text(page)
        if body_text:
            for pattern in self._safety_cfg.get("rate_limit_text_patterns", []):
                if pattern.lower() in body_text:
                    return SafetyAlertType.RATE_LIMIT, f"text:{pattern}"

            for pattern in self._safety_cfg.get("captcha_text_patterns", []):
                if pattern.lower() in body_text:
                    return SafetyAlertType.CAPTCHA, f"text:{pattern}"

            for pattern in self._safety_cfg.get("security_modal_text_patterns", []):
                if pattern.lower() in body_text:
                    return SafetyAlertType.SECURITY_MODAL, f"text:{pattern}"

            for pattern in self._session_cfg.get("checkpoint_text_patterns", []):
                if pattern.lower() in body_text:
                    return SafetyAlertType.CHECKPOINT, f"text:{pattern}"

        return SafetyAlertType.NONE, ""

    def wait_for_manual_login(
        self,
        page: Page,
        stop_event: threading.Event,
        poll_interval_s: float = 2.0,
        timeout_s: float = 300.0,
        on_log: LogCallback | None = None,
        on_status: Callable[[SessionCheckResult], None] | None = None,
    ) -> SessionCheckResult:
        """Attende che l'utente completi login/2FA/checkpoint nella finestra visibile."""
        start = time.monotonic()
        last_status: SessionStatus | None = None

        while not stop_event.is_set():
            result = self.inspect_current_page(page)
            if on_status and result.status != last_status:
                on_status(result)
                last_status = result.status

            if result.status == SessionStatus.LOGGED_IN:
                if on_log:
                    on_log("Login manuale completato: sessione verificata.")
                return result

            if time.monotonic() - start >= timeout_s:
                if on_log:
                    on_log("Timeout in attesa del login manuale.")
                return result

            stop_event.wait(poll_interval_s)

        return SessionCheckResult(
            status=last_status or SessionStatus.LOGGED_OUT,
            url=page.url or "",
            details="Attesa login manuale annullata dall'utente.",
        )

    @staticmethod
    def _first_visible_selector(page: Page, selectors: list[str]) -> str:
        """Restituisce il primo selettore CSS visibile tra quelli elencati."""
        for sel in selectors:
            try:
                loc = page.locator(sel).first
                if loc.count() > 0 and loc.is_visible(timeout=500):
                    return sel
            except Exception:
                continue
        return ""

    @staticmethod
    def _safe_body_text(page: Page) -> str:
        """Legge una porzione del testo visibile della pagina in lowercase."""
        try:
            text = page.locator("body").inner_text(timeout=1500)
            return text[:8000].lower()
        except Exception:
            return ""

    @staticmethod
    def _has_cookie(page: Page, cookie_name: str) -> bool:
        """Controlla la presenza di un cookie di sessione nel contesto Playwright."""
        try:
            cookies = page.context.cookies(["https://www.facebook.com"])
            return any(c.get("name") == cookie_name and c.get("value") for c in cookies)
        except Exception:
            return False
