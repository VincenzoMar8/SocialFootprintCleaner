"""CustomTkinter desktop GUI for SocialFootprintCleaner."""

from __future__ import annotations

import calendar
import os
import queue
import threading
import tkinter as tk
from datetime import date, datetime, timedelta
from tkinter import messagebox
from typing import Any, Callable

try:
    import customtkinter as ctk
except ImportError as exc:  # pragma: no cover - optional GUI dependency in tests
    raise RuntimeError(
        "CustomTkinter is not installed. Run: pip install -r requirements.txt"
    ) from exc

from config import (
    DEFAULT_CDP_URL,
    AppConfig,
    BrowserSettings,
    ensure_runtime_dirs,
    load_selectors,
)
from core.browser import BrowserManager
from core.cleaner import FacebookCleanerEngine
from core.detector import SessionDetector
from core.models import (
    CleanerReport,
    CleanerStats,
    ItemType,
    RunMode,
    SafetyAlertType,
    ScanFilter,
    SessionCheckResult,
    SessionStatus,
    TargetSource,
)

_SOURCE_LABELS = {
    TargetSource.PROFILE: "Personal Profile",
    TargetSource.ACTIVITY_LOG: "Activity Log",
}

_TYPE_LABELS = {
    ItemType.SHARE: "Shares only",
    ItemType.POST: "Posts only",
    ItemType.GHOST: "Ghost posts",
    ItemType.UNKNOWN: "Unknown",
}


class BrowserWorker:
    """Dedicated worker thread for all synchronous Playwright calls.

    Playwright's sync API is bound to the thread that initializes it: this
    queue serializes all browser operations onto a single worker thread.
    """

    def __init__(self) -> None:
        self._queue: queue.Queue[tuple[str, Callable[[], None]] | None] = queue.Queue()
        self._thread = threading.Thread(target=self._loop, name="PlaywrightWorker", daemon=True)
        self._thread.start()

    def submit(self, name: str, fn: Callable[[], None]) -> None:
        """Enqueue a callable to execute on the Playwright worker thread."""
        self._queue.put((name, fn))

    def shutdown(self) -> None:
        """Gracefully terminate the worker thread."""
        self._queue.put(None)

    def _loop(self) -> None:
        while True:
            item = self._queue.get()
            if item is None:
                break
            _, fn = item
            try:
                fn()
            finally:
                self._queue.task_done()


class DatePickerDialog(ctk.CTkToplevel):
    """Graphical monthly calendar date picker built with pure CustomTkinter."""

    _MONTH_NAMES = (
        "",
        "January", "February", "March", "April", "May", "June",
        "July", "August", "September", "October", "November", "December",
    )
    _WEEKDAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")

    def __init__(
        self,
        master: tk.Misc,
        initial_date: date | None = None,
        title: str = "Select date",
    ) -> None:
        super().__init__(master)
        self.title(title)
        self.geometry("330x325")
        self.resizable(False, False)
        self.transient(master)
        self.grab_set()

        today = date.today()
        self._selected: date | None = initial_date
        base = initial_date or today
        self._year = base.year
        self._month = base.month
        self.result: date | None = None

        outer = ctk.CTkFrame(self, fg_color="transparent")
        outer.pack(fill="both", expand=True, padx=12, pady=12)

        # Month / year navigation bar
        nav = ctk.CTkFrame(outer, fg_color="transparent")
        nav.pack(fill="x", pady=(0, 8))

        ctk.CTkButton(nav, text="◀", width=34, command=self._prev_month).pack(side="left")

        self.month_label = ctk.CTkLabel(
            nav,
            text="",
            font=ctk.CTkFont(size=14, weight="bold"),
        )
        self.month_label.pack(side="left", expand=True)

        years = [str(y) for y in range(2004, today.year + 2)]
        self.year_var = tk.StringVar(value=str(self._year))
        self.year_menu = ctk.CTkOptionMenu(
            nav,
            values=years,
            variable=self.year_var,
            width=78,
            command=self._on_year_change,
        )
        self.year_menu.pack(side="right", padx=(6, 4))

        ctk.CTkButton(nav, text="▶", width=34, command=self._next_month).pack(side="right")

        # Weekday headers
        hdr = ctk.CTkFrame(outer, fg_color="transparent")
        hdr.pack(fill="x")
        for col, name in enumerate(self._WEEKDAYS):
            hdr.grid_columnconfigure(col, weight=1)
            ctk.CTkLabel(
                hdr,
                text=name,
                font=ctk.CTkFont(size=11, weight="bold"),
                text_color="gray70",
            ).grid(row=0, column=col, pady=(0, 4))

        # Days grid
        self._grid_frame = ctk.CTkFrame(outer, fg_color="transparent")
        self._grid_frame.pack(fill="both", expand=True)
        for col in range(7):
            self._grid_frame.grid_columnconfigure(col, weight=1)

        # Footer buttons
        footer = ctk.CTkFrame(outer, fg_color="transparent")
        footer.pack(fill="x", pady=(8, 0))
        ctk.CTkButton(
            footer,
            text="Today",
            width=80,
            fg_color="#2563EB",
            hover_color="#1D4ED8",
            command=lambda: self._pick(date.today()),
        ).pack(side="left")
        ctk.CTkButton(
            footer,
            text="Cancel",
            width=80,
            fg_color="gray40",
            hover_color="gray30",
            command=self._cancel,
        ).pack(side="right")

        self.protocol("WM_DELETE_WINDOW", self._cancel)
        self._render_calendar()

    def _render_calendar(self) -> None:
        for child in self._grid_frame.winfo_children():
            child.destroy()

        self.month_label.configure(text=self._MONTH_NAMES[self._month])
        self.year_var.set(str(self._year))

        today = date.today()
        weeks = calendar.Calendar(firstweekday=0).monthdayscalendar(self._year, self._month)
        for row_idx, week in enumerate(weeks):
            for col_idx, day_num in enumerate(week):
                if day_num == 0:
                    ctk.CTkLabel(self._grid_frame, text="").grid(row=row_idx, column=col_idx, pady=2)
                    continue
                d = date(self._year, self._month, day_num)
                if self._selected and d == self._selected:
                    fg_color = "#16A34A"
                    hover_color = "#15803D"
                elif d == today:
                    fg_color = "#2563EB"
                    hover_color = "#1D4ED8"
                else:
                    fg_color = "gray28"
                    hover_color = "gray38"

                ctk.CTkButton(
                    self._grid_frame,
                    text=str(day_num),
                    width=36,
                    height=30,
                    fg_color=fg_color,
                    hover_color=hover_color,
                    command=lambda chosen=d: self._pick(chosen),
                ).grid(row=row_idx, column=col_idx, padx=2, pady=2)

    def _prev_month(self) -> None:
        if self._month == 1:
            self._month = 12
            self._year = max(2004, self._year - 1)
        else:
            self._month -= 1
        self._render_calendar()

    def _next_month(self) -> None:
        max_year = date.today().year + 1
        if self._month == 12:
            self._month = 1
            self._year = min(max_year, self._year + 1)
        else:
            self._month += 1
        self._render_calendar()

    def _on_year_change(self, val: str) -> None:
        try:
            self._year = int(val)
        except ValueError:
            return
        self._render_calendar()

    def _pick(self, chosen: date) -> None:
        self.result = chosen
        self.destroy()

    def _cancel(self) -> None:
        self.result = None
        self.destroy()


class ConfirmDeleteDialog(ctk.CTkToplevel):
    """Modal confirmation dialog with scope summary and a 3-second safety timer."""

    def __init__(
        self,
        master: tk.Misc,
        source: TargetSource,
        scan_filter: ScanFilter,
        shares_only: bool = True,
        countdown_seconds: int = 3,
    ) -> None:
        super().__init__(master)
        self.title("Confirm Deletion")
        self.geometry("540x410")
        self.resizable(False, False)
        self.transient(master)
        self.grab_set()

        self.confirmed = False
        self._remaining = max(0, int(countdown_seconds))
        self._timer_id: str | None = None

        container = ctk.CTkFrame(self, fg_color="transparent")
        container.pack(fill="both", expand=True, padx=20, pady=18)

        title = ctk.CTkLabel(
            container,
            text="WARNING: Live Deletion on Facebook",
            font=ctk.CTkFont(size=18, weight="bold"),
            text_color="#E05252",
        )
        title.pack(anchor="w", pady=(0, 8))

        if shares_only:
            extra = " + empty ghost posts" if scan_filter.include_ghost_posts else ""
            ctk.CTkLabel(
                container,
                text=f"Personal post protection ON: ONLY shared posts{extra} will be deleted.",
                font=ctk.CTkFont(size=12, weight="bold"),
                text_color="#22C55E",
            ).pack(anchor="w", pady=(0, 6))

        ctk.CTkLabel(
            container,
            text="Please review the operation scope carefully:",
            font=ctk.CTkFont(size=13, weight="bold"),
        ).pack(anchor="w", pady=(4, 4))

        limit_label = (
            str(scan_filter.max_items)
            if (scan_filter.max_items and scan_filter.max_items > 0)
            else "Unlimited (until end of feed / date range)"
        )
        type_label = (
            _TYPE_LABELS.get(scan_filter.item_type_filter, scan_filter.item_type_filter.value)
            if scan_filter.item_type_filter
            else "All (posts + shares)"
        )
        summary_text = (
            f"• Source: {_SOURCE_LABELS.get(source, source.value)}\n"
            f"• Date range: {scan_filter.start_date.isoformat()}  →  {scan_filter.end_date.isoformat()}\n"
            f"• Content type: {type_label}\n"
            f"• Original post protection: {'Yes (shares only)' if shares_only else 'No'}\n"
            f"• Include empty ghost posts: {'Yes' if scan_filter.include_ghost_posts else 'No'}\n"
            f"• Keyword filter: {scan_filter.keyword.strip() or 'None'}\n"
            f"• Max items: {limit_label}\n"
            f"• Include items with unknown date: {'Yes' if scan_filter.include_unknown_dates else 'No (safer)'}"
        )
        summary_box = ctk.CTkTextbox(container, height=145, wrap="word")
        summary_box.insert("1.0", summary_text)
        summary_box.configure(state="disabled")
        summary_box.pack(fill="x", pady=(0, 12))

        self.hint_label = ctk.CTkLabel(
            container,
            text="The confirm button will unlock automatically when the countdown reaches zero.\n"
            "The browser stays visible at all times — you can Pause or Stop whenever needed.",
            font=ctk.CTkFont(size=11),
            text_color="gray70",
            justify="left",
        )
        self.hint_label.pack(anchor="w", pady=(0, 16))

        btn_row = ctk.CTkFrame(container, fg_color="transparent")
        btn_row.pack(fill="x")

        ctk.CTkButton(
            btn_row,
            text="Cancel",
            fg_color="gray40",
            hover_color="gray30",
            command=self._cancel,
        ).pack(side="left", expand=True, fill="x", padx=(0, 8))

        self.confirm_btn = ctk.CTkButton(
            btn_row,
            text=f"Confirm & Delete ({self._remaining})" if self._remaining > 0 else "Confirm & Delete",
            fg_color="#C93B3B",
            hover_color="#A82D2D",
            state="disabled" if self._remaining > 0 else "normal",
            command=self._confirm,
        )
        self.confirm_btn.pack(side="right", expand=True, fill="x", padx=(8, 0))

        self.protocol("WM_DELETE_WINDOW", self._cancel)
        if self._remaining > 0:
            self._timer_id = self.after(1000, self._tick_countdown)

    def _tick_countdown(self) -> None:
        self._remaining -= 1
        if self._remaining > 0:
            self.confirm_btn.configure(
                text=f"Confirm & Delete ({self._remaining})",
                state="disabled",
            )
            self._timer_id = self.after(1000, self._tick_countdown)
        else:
            self._timer_id = None
            self.confirm_btn.configure(text="Confirm & Delete", state="normal")

    def _cancel_timer(self) -> None:
        if self._timer_id is not None:
            try:
                self.after_cancel(self._timer_id)
            except Exception:
                pass
            self._timer_id = None

    def _confirm(self) -> None:
        if self._remaining <= 0:
            self._cancel_timer()
            self.confirmed = True
            self.destroy()

    def _cancel(self) -> None:
        self._cancel_timer()
        self.confirmed = False
        self.destroy()


class SocialFootprintApp(ctk.CTk):
    """Main desktop application for Facebook session checks and shared-post cleanup."""

    def __init__(self, config: AppConfig | None = None) -> None:
        super().__init__()
        ctk.set_appearance_mode("System")
        ctk.set_default_color_theme("blue")

        self.config = config or AppConfig()
        ensure_runtime_dirs(self.config)
        self.selectors = load_selectors(self.config.selectors_path)

        self.title("SocialFootprintCleaner — Facebook Post Manager")
        self.geometry("1040x800")
        self.minsize(920, 720)

        self._worker = BrowserWorker()
        self._browser: BrowserManager | None = None
        self._detector = SessionDetector(self.selectors)
        self._stop_event = threading.Event()
        self._pause_event = threading.Event()
        self._is_running = False
        self._session_status = SessionStatus.DISCONNECTED

        self._build_ui()
        self._apply_date_preset("Last 30 days")
        self._log("Application started. Safe Dry-Run mode is enabled by default.")
        self._log(f"Selectors loaded from: {self.config.selectors_path}")
        self.protocol("WM_DELETE_WINDOW", self._on_close)

    def _build_ui(self) -> None:
        self.grid_columnconfigure(0, weight=1)
        self.grid_rowconfigure(4, weight=1)

        # Header with session badge
        header = ctk.CTkFrame(self)
        header.grid(row=0, column=0, sticky="ew", padx=14, pady=(12, 6))
        header.grid_columnconfigure(0, weight=1)

        ctk.CTkLabel(
            header,
            text="SocialFootprintCleaner",
            font=ctk.CTkFont(size=22, weight="bold"),
        ).grid(row=0, column=0, sticky="w", padx=14, pady=(10, 0))
        ctk.CTkLabel(
            header,
            text="Local Playwright automation (always-visible browser, no Graph API, no cookie extraction)",
            font=ctk.CTkFont(size=12),
            text_color="gray70",
        ).grid(row=1, column=0, sticky="w", padx=14, pady=(0, 10))

        self.status_badge = ctk.CTkLabel(
            header,
            text=f"Status: {SessionStatus.DISCONNECTED.value}",
            font=ctk.CTkFont(size=13, weight="bold"),
            corner_radius=8,
            padx=14,
            pady=6,
            fg_color="#4B5563",
            text_color="white",
        )
        self.status_badge.grid(row=0, column=1, rowspan=2, padx=14, pady=10, sticky="e")

        # Browser & session panel
        conn = ctk.CTkFrame(self)
        conn.grid(row=1, column=0, sticky="ew", padx=14, pady=6)
        conn.grid_columnconfigure(3, weight=1)

        ctk.CTkLabel(
            conn, text="1. Browser & Session", font=ctk.CTkFont(size=14, weight="bold")
        ).grid(row=0, column=0, columnspan=4, sticky="w", padx=12, pady=(8, 4))

        self.conn_mode_var = tk.StringVar(value="persistent")
        ctk.CTkRadioButton(
            conn,
            text="Dedicated local profile (user-data-dir)",
            variable=self.conn_mode_var,
            value="persistent",
            command=self._toggle_conn_fields,
        ).grid(row=1, column=0, padx=12, pady=4, sticky="w")
        ctk.CTkRadioButton(
            conn,
            text="Existing Chrome/Edge (Remote Debugging CDP)",
            variable=self.conn_mode_var,
            value="cdp",
            command=self._toggle_conn_fields,
        ).grid(row=1, column=1, padx=12, pady=4, sticky="w")

        ctk.CTkLabel(conn, text="Engine:").grid(row=1, column=2, padx=(10, 4), pady=4, sticky="e")
        self.channel_var = tk.StringVar(value="Chromium (Playwright)")
        self.channel_menu = ctk.CTkOptionMenu(
            conn,
            values=["Chromium (Playwright)", "Microsoft Edge", "Google Chrome"],
            variable=self.channel_var,
            width=180,
        )
        self.channel_menu.grid(row=1, column=3, padx=(0, 12), pady=4, sticky="w")

        ctk.CTkLabel(conn, text="CDP Endpoint:").grid(row=2, column=0, padx=12, pady=4, sticky="w")
        self.cdp_entry = ctk.CTkEntry(conn, width=280)
        self.cdp_entry.insert(0, DEFAULT_CDP_URL)
        self.cdp_entry.configure(state="disabled")
        self.cdp_entry.grid(row=2, column=1, padx=12, pady=4, sticky="w")

        conn_btns = ctk.CTkFrame(conn, fg_color="transparent")
        conn_btns.grid(row=3, column=0, columnspan=4, sticky="ew", padx=12, pady=(6, 10))

        self.connect_btn = ctk.CTkButton(
            conn_btns, text="Open / Connect Browser", command=self._on_connect
        )
        self.connect_btn.pack(side="left", padx=(0, 8))

        self.check_btn = ctk.CTkButton(
            conn_btns, text="Check Session", command=self._on_check_session
        )
        self.check_btn.pack(side="left", padx=(0, 8))

        self.wait_login_btn = ctk.CTkButton(
            conn_btns,
            text="Wait for Manual Login",
            fg_color="#2B6CB0",
            command=self._on_wait_login,
        )
        self.wait_login_btn.pack(side="left", padx=(0, 8))

        self.disconnect_btn = ctk.CTkButton(
            conn_btns,
            text="Disconnect",
            fg_color="gray40",
            hover_color="gray30",
            command=self._on_disconnect,
        )
        self.disconnect_btn.pack(side="left")

        # Safe mode & filters panel
        flt = ctk.CTkFrame(self)
        flt.grid(row=2, column=0, sticky="ew", padx=14, pady=6)
        flt.grid_columnconfigure((1, 3, 5), weight=1)

        ctk.CTkLabel(
            flt, text="2. Safe Mode & Filters", font=ctk.CTkFont(size=14, weight="bold")
        ).grid(row=0, column=0, columnspan=4, sticky="w", padx=12, pady=(8, 4))

        self.dry_run_var = tk.BooleanVar(value=self.config.default_dry_run)
        self.dry_run_switch = ctk.CTkSwitch(
            flt,
            text="Dry-Run Mode (safe scan, no deletions)",
            variable=self.dry_run_var,
            command=self._on_dry_run_toggle,
            progress_color="#16A34A",
        )
        self.dry_run_switch.grid(row=0, column=4, columnspan=2, sticky="e", padx=12, pady=(8, 4))

        # Filter row 1
        ctk.CTkLabel(flt, text="Source:").grid(row=1, column=0, padx=(12, 4), pady=4, sticky="w")
        self.source_var = tk.StringVar(value="Personal Profile")
        ctk.CTkOptionMenu(
            flt,
            values=["Personal Profile", "Activity Log"],
            variable=self.source_var,
        ).grid(row=1, column=1, padx=4, pady=4, sticky="ew")

        ctk.CTkLabel(flt, text="Type:").grid(row=1, column=2, padx=(12, 4), pady=4, sticky="w")
        self.type_var = tk.StringVar(value="Shares only")
        self.type_menu = ctk.CTkOptionMenu(
            flt,
            values=["Shares only", "All", "Posts only"],
            variable=self.type_var,
        )
        self.type_menu.grid(row=1, column=3, padx=4, pady=4, sticky="ew")

        ctk.CTkLabel(flt, text="Max items:").grid(row=1, column=4, padx=(12, 4), pady=4, sticky="w")
        self.max_items_entry = ctk.CTkEntry(flt, width=90, placeholder_text="Unlimited")
        if self.config.default_max_items and self.config.default_max_items > 0:
            self.max_items_entry.insert(0, str(self.config.default_max_items))
        self.max_items_entry.grid(row=1, column=5, padx=(4, 12), pady=4, sticky="w")

        # Filter row 2 (date range)
        ctk.CTkLabel(flt, text="Period:").grid(row=2, column=0, padx=(12, 4), pady=4, sticky="w")
        self.preset_var = tk.StringVar(value="Last 30 days")
        ctk.CTkOptionMenu(
            flt,
            values=[
                "Last 30 days",
                "Last 90 days",
                "Last year",
                "From 2005 to today",
                "Custom",
            ],
            variable=self.preset_var,
            command=self._apply_date_preset,
        ).grid(row=2, column=1, padx=4, pady=4, sticky="ew")

        ctk.CTkLabel(flt, text="From:").grid(row=2, column=2, padx=(12, 4), pady=4, sticky="w")
        start_wrap = ctk.CTkFrame(flt, fg_color="transparent")
        start_wrap.grid(row=2, column=3, padx=4, pady=4, sticky="ew")
        start_wrap.grid_columnconfigure(0, weight=1)
        self.start_date_entry = ctk.CTkEntry(start_wrap, placeholder_text="YYYY-MM-DD")
        self.start_date_entry.grid(row=0, column=0, sticky="ew")
        ctk.CTkButton(
            start_wrap,
            text="📅",
            width=36,
            fg_color="gray35",
            hover_color="gray45",
            command=lambda: self._open_date_picker(self.start_date_entry, "Start date"),
        ).grid(row=0, column=1, padx=(4, 0))

        ctk.CTkLabel(flt, text="To:").grid(row=2, column=4, padx=(12, 4), pady=4, sticky="w")
        end_wrap = ctk.CTkFrame(flt, fg_color="transparent")
        end_wrap.grid(row=2, column=5, padx=(4, 12), pady=4, sticky="ew")
        end_wrap.grid_columnconfigure(0, weight=1)
        self.end_date_entry = ctk.CTkEntry(end_wrap, placeholder_text="YYYY-MM-DD")
        self.end_date_entry.grid(row=0, column=0, sticky="ew")
        ctk.CTkButton(
            end_wrap,
            text="📅",
            width=36,
            fg_color="gray35",
            hover_color="gray45",
            command=lambda: self._open_date_picker(self.end_date_entry, "End date"),
        ).grid(row=0, column=1, padx=(4, 0))

        # Filter row 3 (keyword + exports)
        ctk.CTkLabel(flt, text="Keyword:").grid(row=3, column=0, padx=(12, 4), pady=4, sticky="w")
        self.keyword_entry = ctk.CTkEntry(flt, placeholder_text="Optional (matches preview/URL)")
        self.keyword_entry.grid(row=3, column=1, columnspan=2, padx=4, pady=4, sticky="ew")

        self.include_unknown_var = tk.BooleanVar(value=False)
        ctk.CTkCheckBox(
            flt,
            text="Include unknown dates",
            variable=self.include_unknown_var,
        ).grid(row=3, column=3, padx=8, pady=4, sticky="w")

        self.export_json_var = tk.BooleanVar(value=True)
        ctk.CTkCheckBox(flt, text="Export JSON", variable=self.export_json_var).grid(
            row=3, column=4, padx=4, pady=4, sticky="w"
        )
        self.export_csv_var = tk.BooleanVar(value=True)
        ctk.CTkCheckBox(flt, text="Export CSV", variable=self.export_csv_var).grid(
            row=3, column=5, padx=(4, 12), pady=4, sticky="w"
        )

        # Filter row 4 (personal post protection + ghost posts + reuse open tab)
        self.only_shares_lock_var = tk.BooleanVar(value=True)
        ctk.CTkCheckBox(
            flt,
            text="Protect personal posts (shares only)",
            variable=self.only_shares_lock_var,
            command=self._on_shares_lock_toggle,
            text_color="#22C55E",
        ).grid(row=4, column=0, columnspan=2, padx=12, pady=(4, 10), sticky="w")

        self.include_ghost_var = tk.BooleanVar(value=True)
        ctk.CTkCheckBox(
            flt,
            text="Include ghost posts (empty status)",
            variable=self.include_ghost_var,
        ).grid(row=4, column=2, columnspan=2, padx=8, pady=(4, 10), sticky="w")

        self.use_current_page_var = tk.BooleanVar(value=False)
        ctk.CTkCheckBox(
            flt,
            text="Use currently open page (do not reload)",
            variable=self.use_current_page_var,
        ).grid(row=4, column=4, columnspan=2, padx=(4, 12), pady=(4, 10), sticky="e")

        # Actions & counters panel
        ctrl = ctk.CTkFrame(self)
        ctrl.grid(row=3, column=0, sticky="ew", padx=14, pady=6)

        btns = ctk.CTkFrame(ctrl, fg_color="transparent")
        btns.pack(fill="x", padx=12, pady=(10, 6))

        self.scan_btn = ctk.CTkButton(
            btns,
            text="Start Scan (Dry-Run)",
            fg_color="#16A34A",
            hover_color="#15803D",
            command=self._on_start_scan,
        )
        self.scan_btn.pack(side="left", padx=(0, 8))

        self.delete_btn = ctk.CTkButton(
            btns,
            text="Delete Filtered Posts…",
            fg_color="#C93B3B",
            hover_color="#A82D2D",
            state="disabled",
            command=self._on_start_delete,
        )
        self.delete_btn.pack(side="left", padx=(0, 8))

        self.pause_btn = ctk.CTkButton(
            btns,
            text="Pause",
            fg_color="#D97706",
            hover_color="#B45309",
            state="disabled",
            command=self._on_toggle_pause,
        )
        self.pause_btn.pack(side="left", padx=(0, 8))

        self.stop_btn = ctk.CTkButton(
            btns,
            text="Stop",
            fg_color="#4B5563",
            hover_color="#374151",
            state="disabled",
            command=self._on_stop,
        )
        self.stop_btn.pack(side="left", padx=(0, 8))

        self.diag_btn = ctk.CTkButton(
            btns,
            text="DOM Diagnostics",
            fg_color="#2563EB",
            hover_color="#1D4ED8",
            command=self._on_diagnose_dom,
        )
        self.diag_btn.pack(side="left", padx=(0, 8))

        ctk.CTkButton(
            btns,
            text="Open Logs Folder",
            fg_color="gray35",
            hover_color="gray25",
            command=self._on_open_logs,
        ).pack(side="right")

        # Live counters
        stats_row = ctk.CTkFrame(ctrl, fg_color="transparent")
        stats_row.pack(fill="x", padx=12, pady=(2, 10))
        self.stat_labels: dict[str, ctk.CTkLabel] = {}
        for key, label_text in (
            ("scanned", "Scanned"),
            ("matched", "Matched"),
            ("deleted", "Deleted"),
            ("skipped", "Skipped"),
            ("errors", "Errors"),
            ("scrolls", "Scrolls"),
        ):
            card = ctk.CTkFrame(stats_row)
            card.pack(side="left", expand=True, fill="x", padx=4)
            ctk.CTkLabel(card, text=label_text, font=ctk.CTkFont(size=11), text_color="gray70").pack(
                pady=(6, 0)
            )
            val_label = ctk.CTkLabel(card, text="0", font=ctk.CTkFont(size=20, weight="bold"))
            val_label.pack(pady=(0, 6))
            self.stat_labels[key] = val_label

        # Live log console
        log_frame = ctk.CTkFrame(self)
        log_frame.grid(row=4, column=0, sticky="nsew", padx=14, pady=(6, 12))
        log_frame.grid_rowconfigure(1, weight=1)
        log_frame.grid_columnconfigure(0, weight=1)

        log_header = ctk.CTkFrame(log_frame, fg_color="transparent")
        log_header.grid(row=0, column=0, sticky="ew", padx=12, pady=(8, 4))
        ctk.CTkLabel(
            log_header, text="Live Log", font=ctk.CTkFont(size=14, weight="bold")
        ).pack(side="left")
        ctk.CTkButton(
            log_header, text="Clear Log", width=90, height=26, command=self._clear_log
        ).pack(side="right")

        self.log_box = ctk.CTkTextbox(log_frame, font=ctk.CTkFont(family="Consolas", size=12))
        self.log_box.grid(row=1, column=0, sticky="nsew", padx=12, pady=(0, 10))
        self.log_box.configure(state="disabled")

    # ------------------------------------------------------------------
    # UI handlers
    # ------------------------------------------------------------------

    def _toggle_conn_fields(self) -> None:
        is_cdp = self.conn_mode_var.get() == "cdp"
        self.cdp_entry.configure(state="normal" if is_cdp else "disabled")
        self.channel_menu.configure(state="disabled" if is_cdp else "normal")

    def _on_shares_lock_toggle(self) -> None:
        if self.only_shares_lock_var.get():
            self.type_var.set("Shares only")
            self._log(
                "Personal post protection ON: deletion is restricted to shared posts only."
            )
        else:
            self._log(
                "[WARNING] Personal post protection was disabled by the user."
            )

    def _on_dry_run_toggle(self) -> None:
        dry_on = self.dry_run_var.get()
        if not dry_on:
            self._log(
                "Dry-Run disabled: the delete button is unlocked "
                "(a confirmation dialog with a 3-second timer will still be shown)."
            )
        else:
            self._log("Dry-Run re-enabled: no deletions can be performed.")
        self._refresh_buttons()

    def _apply_date_preset(self, preset: str) -> None:
        today = date.today()
        if preset == "Last 30 days":
            start = today - timedelta(days=30)
            end = today
        elif preset == "Last 90 days":
            start = today - timedelta(days=90)
            end = today
        elif preset == "Last year":
            start = today - timedelta(days=365)
            end = today
        elif preset == "From 2005 to today":
            start = date(2005, 1, 1)
            end = today
        else:
            return

        self.start_date_entry.delete(0, "end")
        self.start_date_entry.insert(0, start.isoformat())
        self.end_date_entry.delete(0, "end")
        self.end_date_entry.insert(0, end.isoformat())

    def _open_date_picker(self, entry: ctk.CTkEntry, title: str) -> None:
        raw = entry.get().strip()
        initial: date | None = None
        if raw:
            try:
                initial = date.fromisoformat(raw)
            except ValueError:
                initial = None

        picker = DatePickerDialog(self, initial_date=initial, title=title)
        self.wait_window(picker)
        if picker.result is not None:
            entry.delete(0, "end")
            entry.insert(0, picker.result.isoformat())
            self.preset_var.set("Custom")

    def _build_browser_settings(self) -> BrowserSettings:
        mode = self.conn_mode_var.get()
        channel_map = {
            "Chromium (Playwright)": "",
            "Microsoft Edge": "msedge",
            "Google Chrome": "chrome",
        }
        return BrowserSettings(
            mode=mode,
            user_data_dir=self.config.browser.user_data_dir,
            cdp_url=self.cdp_entry.get().strip() or DEFAULT_CDP_URL,
            channel=channel_map.get(self.channel_var.get(), ""),
            headless=False,
        )

    def _read_filters(
        self,
        require_date_range: bool,
        require_shares_only: bool = False,
    ) -> ScanFilter | None:
        raw_max = self.max_items_entry.get().strip()
        if not raw_max or raw_max == "0":
            max_items: int | None = None
        else:
            try:
                max_items = int(raw_max)
            except ValueError:
                messagebox.showerror(
                    "Invalid Filter",
                    "'Max items' must be blank (unlimited) or a whole number.",
                )
                return None

        start_date = self._parse_iso_input(self.start_date_entry.get().strip(), "Start date")
        if start_date == "INVALID":
            return None
        end_date = self._parse_iso_input(self.end_date_entry.get().strip(), "End date")
        if end_date == "INVALID":
            return None

        type_map = {
            "All": None,
            "Shares only": ItemType.SHARE,
            "Posts only": ItemType.POST,
        }
        scan_filter = ScanFilter(
            start_date=start_date,
            end_date=end_date,
            item_type_filter=type_map.get(self.type_var.get()),
            keyword=self.keyword_entry.get().strip(),
            max_items=max_items,
            include_unknown_dates=self.include_unknown_var.get(),
            include_ghost_posts=self.include_ghost_var.get(),
        )
        try:
            scan_filter.validate(
                require_date_range=require_date_range,
                require_shares_only=require_shares_only,
            )
        except ValueError as exc:
            messagebox.showerror("Invalid Filter", str(exc))
            return None
        return scan_filter

    @staticmethod
    def _parse_iso_input(raw: str, label: str) -> date | None | str:
        if not raw:
            return None
        try:
            return date.fromisoformat(raw)
        except ValueError:
            messagebox.showerror(
                "Invalid Date",
                f"{label} is invalid: use YYYY-MM-DD format (e.g. 2026-05-14).",
            )
            return "INVALID"

    def _selected_source(self) -> TargetSource:
        return (
            TargetSource.ACTIVITY_LOG
            if self.source_var.get() == "Activity Log"
            else TargetSource.PROFILE
        )

    # ------------------------------------------------------------------
    # Async operations on BrowserWorker
    # ------------------------------------------------------------------

    def _on_connect(self) -> None:
        if self._is_running:
            return
        try:
            settings = self._build_browser_settings()
        except ValueError as exc:
            messagebox.showerror("Configuration Error", str(exc))
            return

        self._set_running(True)
        self._log(
            f"Connecting browser in '{settings.mode}' mode"
            f"{' (' + settings.cdp_url + ')' if settings.mode == 'cdp' else ' (' + str(settings.user_data_dir) + ')'}…"
        )

        def job() -> None:
            try:
                if self._browser is not None:
                    self._browser.close()
                self._browser = BrowserManager(settings)
                page = self._browser.start()
                result = self._detector.check_session(page, navigate_if_needed=True)
                self._post_status(result)
                self._post_log(f"Browser connected. Status: {result.status.value} — {result.details}")
            except Exception as exc:
                self._post_log(f"[ERROR] Browser connection failed: {exc}")
                self._post_status(
                    SessionCheckResult(status=SessionStatus.DISCONNECTED, details=str(exc))
                )
            finally:
                self.after(0, lambda: self._set_running(False))

        self._worker.submit("connect", job)

    def _on_check_session(self) -> None:
        if self._is_running:
            return
        if self._browser is None or not self._browser.is_connected:
            self._log("Browser is not connected. Click 'Open / Connect Browser' first.")
            return

        self._set_running(True)

        def job() -> None:
            try:
                assert self._browser is not None
                result = self._detector.check_session(self._browser.page, navigate_if_needed=True)
                self._post_status(result)
                self._post_log(f"Session check: {result.status.value} — {result.details}")
            except Exception as exc:
                self._post_log(f"[ERROR] Session check failed: {exc}")
            finally:
                self.after(0, lambda: self._set_running(False))

        self._worker.submit("check_session", job)

    def _on_wait_login(self) -> None:
        if self._is_running:
            return
        if self._browser is None or not self._browser.is_connected:
            self._log("Browser is not connected. Click 'Open / Connect Browser' first.")
            return

        self._stop_event.clear()
        self._pause_event.clear()
        self._set_running(True)
        self._log("Waiting for manual login / 2FA / checkpoint in the browser window…")

        def job() -> None:
            try:
                assert self._browser is not None
                result = self._detector.wait_for_manual_login(
                    self._browser.page,
                    stop_event=self._stop_event,
                    poll_interval_s=self.config.delays.poll_login_interval_s,
                    on_log=self._post_log,
                    on_status=self._post_status,
                )
                self._post_status(result)
            except Exception as exc:
                self._post_log(f"[ERROR] Waiting for login failed: {exc}")
            finally:
                self.after(0, lambda: self._set_running(False))

        self._worker.submit("wait_login", job)

    def _on_disconnect(self) -> None:
        self._stop_event.set()
        self._pause_event.clear()

        def job() -> None:
            if self._browser is not None:
                self._browser.close()
                self._browser = None
            self._post_status(SessionCheckResult(status=SessionStatus.DISCONNECTED))
            self._post_log("Browser disconnected.")

        self._worker.submit("disconnect", job)

    def _on_diagnose_dom(self) -> None:
        if self._is_running:
            return
        if self._browser is None or not self._browser.is_connected:
            self._log("Browser is not connected. Click 'Open / Connect Browser' first.")
            return

        self._set_running(True)

        def job() -> None:
            try:
                assert self._browser is not None
                engine = FacebookCleanerEngine(
                    browser=self._browser,
                    detector=self._detector,
                    selectors=self.selectors,
                    config=self.config,
                )
                engine.diagnose_page(self._browser.page, on_log=self._post_log)
            except Exception as exc:
                self._post_log(f"[DIAG] Error: {exc}")
            finally:
                self.after(0, lambda: self._set_running(False))

        self._worker.submit("diagnose_dom", job)

    def _on_start_scan(self) -> None:
        scan_filter = self._read_filters(require_date_range=False, require_shares_only=False)
        if scan_filter is None:
            return
        self._launch_engine(RunMode.DRY_RUN, self._selected_source(), scan_filter)

    def _on_start_delete(self) -> None:
        if self.dry_run_var.get():
            messagebox.showinfo(
                "Dry-Run Enabled",
                "Turn off 'Dry-Run Mode' to unlock deletion.",
            )
            return

        shares_only = self.only_shares_lock_var.get()
        if shares_only and self.type_var.get() != "Shares only":
            self.type_var.set("Shares only")
            self._log(
                "Type filter reset to 'Shares only' (personal post protection is ON)."
            )

        scan_filter = self._read_filters(
            require_date_range=True,
            require_shares_only=shares_only,
        )
        if scan_filter is None:
            return

        source = self._selected_source()
        dialog = ConfirmDeleteDialog(
            self,
            source=source,
            scan_filter=scan_filter,
            shares_only=shares_only,
            countdown_seconds=3,
        )
        self.wait_window(dialog)
        if not dialog.confirmed:
            self._log("Deletion canceled by the user.")
            return

        self._launch_engine(RunMode.DELETE, source, scan_filter)

    def _launch_engine(self, mode: RunMode, source: TargetSource, scan_filter: ScanFilter) -> None:
        if self._is_running:
            return
        if self._browser is None or not self._browser.is_connected:
            messagebox.showwarning(
                "Browser Disconnected",
                "Connect the browser first (dedicated profile or CDP) and check the session.",
            )
            return

        self._stop_event.clear()
        self._pause_event.clear()
        self._update_stats(CleanerStats())
        self.pause_btn.configure(text="Pause")
        self._set_running(True)

        export_json = self.export_json_var.get()
        export_csv = self.export_csv_var.get()
        use_current_page = self.use_current_page_var.get()
        shares_only = self.only_shares_lock_var.get()

        def job() -> None:
            try:
                assert self._browser is not None
                engine = FacebookCleanerEngine(
                    browser=self._browser,
                    detector=self._detector,
                    selectors=self.selectors,
                    config=self.config,
                )
                report = engine.run(
                    mode=mode,
                    source=source,
                    scan_filter=scan_filter,
                    stop_event=self._stop_event,
                    pause_event=self._pause_event,
                    export_json=export_json,
                    export_csv=export_csv,
                    use_current_page=use_current_page,
                    shares_only=shares_only,
                    on_log=self._post_log,
                    on_stats=self._post_stats,
                    on_safety_pause=self._post_safety_pause,
                )
                self.after(0, lambda r=report: self._show_report_dialog(r))
            except Exception as exc:
                self._post_log(f"[CRITICAL ERROR] Run interrupted: {exc}")
                self.after(
                    0,
                    lambda msg=str(exc): messagebox.showerror("Execution Error", msg),
                )
            finally:
                self.after(0, lambda: self._set_running(False))

        self._worker.submit("run_engine", job)

    def _on_toggle_pause(self) -> None:
        if not self._is_running:
            return
        if self._pause_event.is_set():
            self._pause_event.clear()
            self.pause_btn.configure(text="Pause")
            self._log("Resume requested.")
        else:
            self._pause_event.set()
            self.pause_btn.configure(text="Resume")
            self._log("Paused by the user.")

    def _on_stop(self) -> None:
        self._stop_event.set()
        self._pause_event.clear()
        self.pause_btn.configure(text="Pause")
        self._log("Stop requested…")

    def _on_open_logs(self) -> None:
        self.config.logs_dir.mkdir(parents=True, exist_ok=True)
        try:
            os.startfile(str(self.config.logs_dir))  # type: ignore[attr-defined]
        except AttributeError:
            messagebox.showinfo("Logs Folder", str(self.config.logs_dir))
        except Exception as exc:
            messagebox.showerror("Error Opening Folder", str(exc))

    # ------------------------------------------------------------------
    # Thread-safe callbacks
    # ------------------------------------------------------------------

    def _post_log(self, message: str) -> None:
        self.after(0, lambda m=message: self._log(m))

    def _post_stats(self, stats: CleanerStats) -> None:
        snapshot = CleanerStats(
            scanned=stats.scanned,
            matched=stats.matched,
            deleted=stats.deleted,
            skipped=stats.skipped,
            errors=stats.errors,
            scrolls=stats.scrolls,
        )
        self.after(0, lambda s=snapshot: self._update_stats(s))

    def _post_status(self, result: SessionCheckResult) -> None:
        self.after(0, lambda r=result: self._update_status_badge(r.status))

    def _post_safety_pause(self, alert: SafetyAlertType, reason: str) -> None:
        def _notify() -> None:
            self.pause_btn.configure(text="Resume")
            self._update_status_badge(SessionStatus.CHECKPOINT)
            messagebox.showwarning(
                "Automatic Safety Pause",
                f"A safety block was detected ({alert.value}).\n\n"
                f"{reason}\n\n"
                "Automation has been paused. Please intervene manually in the "
                "browser window, then click 'Resume' or 'Stop'.",
            )

        self.after(0, _notify)

    def _update_status_badge(self, status: SessionStatus) -> None:
        self._session_status = status
        color_map = {
            SessionStatus.LOGGED_IN: "#15803D",
            SessionStatus.LOGGED_OUT: "#B45309",
            SessionStatus.CHECKPOINT: "#B91C1C",
            SessionStatus.DISCONNECTED: "#4B5563",
            SessionStatus.UNKNOWN: "#6D28D9",
        }
        self.status_badge.configure(
            text=f"Status: {status.value}",
            fg_color=color_map.get(status, "#4B5563"),
        )

    def _update_stats(self, stats: CleanerStats) -> None:
        self.stat_labels["scanned"].configure(text=str(stats.scanned))
        self.stat_labels["matched"].configure(text=str(stats.matched))
        self.stat_labels["deleted"].configure(text=str(stats.deleted))
        self.stat_labels["skipped"].configure(text=str(stats.skipped))
        self.stat_labels["errors"].configure(text=str(stats.errors))
        self.stat_labels["scrolls"].configure(text=str(stats.scrolls))

    def _log(self, message: str) -> None:
        ts = datetime.now().strftime("%H:%M:%S")
        self.log_box.configure(state="normal")
        self.log_box.insert("end", f"[{ts}] {message}\n")
        self.log_box.see("end")
        self.log_box.configure(state="disabled")

    def _clear_log(self) -> None:
        self.log_box.configure(state="normal")
        self.log_box.delete("1.0", "end")
        self.log_box.configure(state="disabled")

    def _set_running(self, running: bool) -> None:
        self._is_running = running
        self._refresh_buttons()

    def _refresh_buttons(self) -> None:
        running = self._is_running
        dry_on = self.dry_run_var.get()

        self.connect_btn.configure(state="disabled" if running else "normal")
        self.check_btn.configure(state="disabled" if running else "normal")
        self.wait_login_btn.configure(state="disabled" if running else "normal")
        self.scan_btn.configure(state="disabled" if running else "normal")
        self.diag_btn.configure(state="disabled" if running else "normal")
        self.delete_btn.configure(state="disabled" if (running or dry_on) else "normal")
        self.dry_run_switch.configure(state="disabled" if running else "normal")
        self.pause_btn.configure(state="normal" if running else "disabled")
        self.stop_btn.configure(state="normal" if running else "disabled")

    def _show_report_dialog(self, report: CleanerReport) -> None:
        files = []
        if report.exported_json_path:
            files.append(f"JSON: {report.exported_json_path}")
        if report.exported_csv_path:
            files.append(f"CSV: {report.exported_csv_path}")
        files_text = "\n".join(files) if files else "No files exported."

        status_line = "Completed"
        if report.stopped_by_user:
            status_line = "Stopped by user"
        elif report.paused_by_safety:
            status_line = f"Paused for safety: {report.safety_reason}"

        messagebox.showinfo(
            "Final Report",
            f"Mode: {report.mode.value}\n"
            f"Outcome: {status_line}\n\n"
            f"• Scanned: {report.stats.scanned}\n"
            f"• Matched: {report.stats.matched}\n"
            f"• Deleted: {report.stats.deleted}\n"
            f"• Skipped: {report.stats.skipped}\n"
            f"• Errors: {report.stats.errors}\n\n"
            f"{files_text}",
        )

    def _on_close(self) -> None:
        self._stop_event.set()
        self._pause_event.clear()

        def _cleanup() -> None:
            if self._browser is not None:
                self._browser.close()
                self._browser = None

        self._worker.submit("shutdown_cleanup", _cleanup)
        self._worker.shutdown()
        self.destroy()


def run_app() -> None:
    """Entry point to launch the desktop GUI."""
    app = SocialFootprintApp()
    app.mainloop()
