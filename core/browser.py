"""Gestione ciclo di vita Playwright con profilo persistente o connessione CDP."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from config import BrowserSettings

if TYPE_CHECKING:
    from playwright.sync_api import Browser, BrowserContext, Page, Playwright


class BrowserManager:
    """Gestisce una sessione browser Playwright SEMPRE visibile (non-headless).

    Supporta due modalità:
    - ``persistent``: avvia un profilo utente locale dedicato (``user-data-dir``),
      senza mai copiare o leggere cookie protetti dal profilo di sistema.
    - ``cdp``: si aggancia a un'istanza Chromium/Chrome/Edge già avviata
      dall'utente con ``--remote-debugging-port=9222``.

    Nota: usare tutte le istanze di ``BrowserManager`` sul medesimo thread
    (requisito della sync API di Playwright).
    """

    def __init__(self, settings: BrowserSettings | None = None) -> None:
        self.settings = settings or BrowserSettings()
        if self.settings.headless:
            raise ValueError("La modalità headless non è consentita.")

        self._playwright: Playwright | None = None
        self._browser: Browser | None = None
        self._context: BrowserContext | None = None
        self._page: Page | None = None
        self._is_cdp: bool = False

    @property
    def is_connected(self) -> bool:
        """Indica se contesto e pagina sono attivi."""
        if self._context is None or self._page is None:
            return False
        try:
            return not self._page.is_closed()
        except Exception:
            return False

    @property
    def page(self) -> Page:
        """Restituisce la pagina attiva o solleva ``RuntimeError`` se non connesso."""
        if not self.is_connected or self._page is None:
            raise RuntimeError(
                "Browser non connesso. Avvia il profilo dedicato o connettiti via CDP."
            )
        return self._page

    @property
    def context(self) -> BrowserContext:
        """Restituisce il BrowserContext attivo."""
        if self._context is None:
            raise RuntimeError("Contesto browser non inizializzato.")
        return self._context

    def start(self) -> Page:
        """Avvia Playwright e apre/collega la sessione browser visibile.

        Returns:
            La ``Page`` attiva pronta per navigazione e verifica sessione.
        """
        if self.is_connected and self._page is not None:
            return self._page

        try:
            from playwright.sync_api import sync_playwright
        except ImportError as exc:
            raise RuntimeError(
                "Playwright non è installato. Esegui: "
                "pip install -r requirements.txt && playwright install chromium"
            ) from exc

        self.close()
        self._playwright = sync_playwright().start()

        if self.settings.mode == "cdp":
            self._start_cdp()
        else:
            self._start_persistent()

        page = self._ensure_active_page()
        page.set_default_navigation_timeout(self.settings.navigation_timeout_ms)
        page.set_default_timeout(self.settings.action_timeout_ms)
        return page

    def _start_persistent(self) -> None:
        """Avvia Chromium/Chrome/Edge con cartella ``user-data-dir`` dedicata."""
        assert self._playwright is not None
        profile_dir = self.settings.user_data_dir
        profile_dir.mkdir(parents=True, exist_ok=True)

        launch_kwargs: dict[str, Any] = {
            "user_data_dir": str(profile_dir),
            "headless": False,  # SEMPRE visibile
            "locale": self.settings.locale,
            "viewport": {
                "width": self.settings.viewport_width,
                "height": self.settings.viewport_height,
            },
            "args": [
                "--disable-blink-features=AutomationControlled",
                "--no-first-run",
                "--no-default-browser-check",
            ],
        }
        if self.settings.channel:
            launch_kwargs["channel"] = self.settings.channel

        self._context = self._playwright.chromium.launch_persistent_context(**launch_kwargs)
        self._is_cdp = False

    def _start_cdp(self) -> None:
        """Si connette a un browser locale avviato con remote debugging (CDP)."""
        assert self._playwright is not None
        self._browser = self._playwright.chromium.connect_over_cdp(
            self.settings.cdp_url,
            timeout=self.settings.navigation_timeout_ms,
        )
        self._is_cdp = True

        if self._browser.contexts:
            self._context = self._browser.contexts[0]
        else:
            self._context = self._browser.new_context(
                locale=self.settings.locale,
                viewport={
                    "width": self.settings.viewport_width,
                    "height": self.settings.viewport_height,
                },
            )

    def _ensure_active_page(self) -> Page:
        """Riusa una tab esistente su facebook.com oppure la prima disponibile."""
        assert self._context is not None
        pages = [p for p in self._context.pages if not p.is_closed()]
        for existing in pages:
            if "facebook.com" in (existing.url or "").lower():
                self._page = existing
                return existing
        if pages:
            self._page = pages[0]
            return self._page
        self._page = self._context.new_page()
        return self._page

    def close(self) -> None:
        """Chiude in sicurezza le risorse Playwright.

        In modalità CDP non chiude forzatamente il browser dell'utente, ma
        rilascia soltanto il collegamento Playwright.
        """
        try:
            if self._is_cdp:
                # Non terminare il browser dell'utente in modalità CDP
                if self._browser is not None:
                    self._browser.close()
            else:
                if self._context is not None:
                    self._context.close()
        except Exception:
            pass
        finally:
            self._page = None
            self._context = None
            self._browser = None
            self._is_cdp = False

        if self._playwright is not None:
            try:
                self._playwright.stop()
            except Exception:
                pass
            finally:
                self._playwright = None

    def navigate(self, url: str) -> None:
        """Naviga verso ``url`` attendendo il caricamento DOM."""
        page = self.page
        page.goto(url, wait_until="domcontentloaded", timeout=self.settings.navigation_timeout_ms)
