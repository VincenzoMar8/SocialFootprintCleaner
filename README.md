# SocialFootprintCleaner

A local desktop application built with **Python**, **Playwright**, and **CustomTkinter** to verify your Facebook session and safely scan or delete **shared posts**, **external media/GIF shares**, and **empty ghost status posts** from your personal profile — while keeping your original personal posts protected.

> **Built with AI**: This entire project was **vibe-coded with Gemini Helium**.

> **Disclaimer (Automation Risks & Terms of Service)**
>
> Automating the Facebook web interface may violate **Meta / Facebook Terms of Service** and can trigger temporary limits, checkpoints, or account restrictions.
>
> - Use this tool **at your own risk**, exclusively on your own personal account.
> - **No Facebook Graph API** is used, and **no protected system cookies** are ever read or copied.
> - **No CAPTCHA / 2FA / anti-bot bypass** is attempted — when detected, automation pauses immediately for manual intervention.
> - Always start with **Dry-Run Mode** (enabled by default) and review the exported JSON/CSV log before deleting.

---

## Real-World Benchmark (2010–2016 Timeline Cleanup)

Tested on a real personal Facebook profile spanning **February 2010 to December 2016** (English UI, Italian Facebook locale):

| Run | Duration | Scrolls | Scanned | Matched | Deleted | Skipped | Errors | Safety Pauses |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| **Full Dry-Run Scan** (`2010-02-07` → `2016-12-27`) | **2h 43m 58s** | 547 | 752 | 611 | 0 | 141 | 0 | 0 |
| **Full Deletion Run** (`2010-02-07` → `2016-12-27`) | **1h 32m 48s** | 13 | 748 | 609 | **609** | 139 | **0** | 0 |
| **Post-Cleanup Rescan** *(after manually hiding items)* | **4m 11s** | 67 | 123 | 2 | 0 | 121 | 0 | 0 |

### Breakdown of the 609 Deleted Items
- **247** external media / GIF domain shares (e.g. `MEDIA.GIPHY.COM`, `WWW.HILARIOUSGIFS.COM`, `I.PINIMG.COM`)
- **232** embedded author / page / group shares (including verified pages, nested cards above media, and group reshares)
- **130** empty ghost status posts (`updated their status` with no text, media, or attachment)

> Deletion was significantly faster than the initial dry-run scan (**~1h 33m** vs **~2h 44m**) because deleting items from the top causes Facebook to collapse the timeline upward automatically — requiring only **13 scrolls** instead of **547**.

---

## Features

- **Always-Visible Browser Automation**:
  - Strictly enforces non-headless mode (`headless=False` in `BrowserSettings`).
  - Supports a **dedicated local profile** (`data/browser_profile/`) or attaching to an **already-running Chrome/Edge instance via CDP** (`--remote-debugging-port=9222`).
- **Session & Safety Detection**:
  - Detects `"Logged in"`, `"Logged out / Manual login required"`, and `"Checkpoint / Verification required"`.
  - Automatically detects CAPTCHAs, rate limits, security modals, and unexpected logouts — immediately pauses automation until you resolve them manually.
- **Safe-by-Default Workflow**:
  - **Dry-Run Mode** enabled by default (scans, classifies, counts, and exports without deleting anything).
  - **Personal Post Protection (`Shares only`)**: blocks deletion of original personal posts at both the UI level and inside the cleaner engine immediately before clicking.
  - **Explicit 3-Second Countdown Confirmation**: review the full operation scope (source, date range, content type, protection flags, keyword, item cap) while the delete button unlocks after a 3-second countdown.
  - **Graphical Calendar Date Pickers** (`📅`) plus period presets (`Last 30 days`, `Last 90 days`, `Last year`, `From 2005 to today`, `Custom`).
- **Smart Share & Ghost-Post Detection** *(supports both Italian and English Facebook UIs)*:
  - Header share indicators (`shared a post`, `ha condiviso`, `hai condiviso`, etc.) — checked **only** on post headers and `aria-label`s, never inside your message body.
  - Embedded author / group / page cards placed **above or below** media (including verified pages and `Author ▸ Group` cards).
  - External GIF / image domain shares (`MEDIA.GIPHY.COM`, etc.) **only when no personal caption was written**.
  - Optional **empty ghost status posts** (legacy broken status updates with no body text, media, or links).
  - Prioritizes **your share timestamp** (top header / `"view post"` / `"visualizza post"`) over the original post's timestamp, with fallback to the embedded date.
  - Filters out Facebook Comet anti-scraper decoy text (e.g. hidden `"Facebook"` spans) and comment links (`?comment_id=`).
- **Resilient Deletion Engine**:
  - **DOM-pinned targets (`data-sfc-delete-target`)** + **double pre-click re-verification** (after scrolling into view and waiting) so a shifting timeline never causes the wrong post to be deleted.
  - **DOM-node seen tracking (`data-sfc-seen`)** so duplicate ghost posts on the same day or shifting `aria-posinset` indices are handled safely.
  - **Unlimited scanning by default**: keeps going until the feed genuinely stops loading / scrolling, or stops early after **3 consecutive posts older than `start_date`**. An optional `Max items` cap is still available.
  - Randomized human-like delays, **Pause / Resume / Stop** controls, live counters, real-time log console, **DOM Diagnostics** tool, and automatic **JSON + CSV** export to `data/logs/`.
- **Configurable Selectors (`selectors.json`)**:
  - All CSS/ARIA selectors and IT/EN text patterns live in `selectors.json` so you can adapt the tool if Facebook changes its UI.

---

## Known Limitations

- **Legacy Facebook game posts and unsupported old formats are skipped**: during the real-world cleanup above, the final rescan still left roughly **~100 skipped items** (after hiding a few manually). Many of those are old Facebook game shares/activity updates or legacy post formats that no longer expose standard share/embedded-card markers in the modern Comet DOM. This is intentional to favor **safety (false negatives)** over accidentally deleting original personal posts.
- **Facebook UI / selector fragility**: Facebook periodically alters its DOM structure, ARIA labels, and timestamp obfuscation. Use the built-in **DOM Diagnostics** button and update `selectors.json` if needed.
- **Activity Log redirects**: on some Facebook accounts `/me/allactivity` loads empty or requires manual navigation. You can navigate manually in the visible browser window and tick **"Use currently open page (do not reload)"**.
- **Anti-automation risk**: keep randomized delays enabled and avoid aggressive runs.

---

## Project Structure

```text
SocialFootprintCleaner/
├── main.py                 # Desktop app entry point
├── config.py               # Central config, delay bounds, limits, and selector loader
├── selectors.json          # Isolated IT/EN Facebook UI selectors and text patterns
├── requirements.txt        # Python dependencies
├── core/
│   ├── __init__.py
│   ├── models.py           # Dataclasses and enums (SessionStatus, ItemType, ScanFilter, Report)
│   ├── parser.py           # IT/EN date parser, share/ghost classifier, filters, JSON/CSV export
│   ├── browser.py          # Playwright manager (persistent profile or CDP, always visible)
│   ├── detector.py         # Session, 2FA/checkpoint, CAPTCHA, and rate-limit detection
│   └── cleaner.py          # Resilient dry-run scan & DOM-pinned deletion engine
├── ui/
│   ├── __init__.py
│   └── app.py              # English CustomTkinter GUI with DatePickerDialog & countdown modal
└── tests/
    ├── __init__.py
    └── test_parser.py      # Unit tests for date parsing, classification, filters, and export
```

---

## Quick Start (Windows / PowerShell)

1. **Create and activate a virtual environment** (Python 3.11+ recommended):

   ```powershell
   python -m venv .venv
   .\.venv\Scripts\Activate.ps1
   ```

2. **Install dependencies**:

   ```powershell
   pip install -r requirements.txt
   ```

3. **Install Playwright's Chromium** *(or select Microsoft Edge / Google Chrome from the `Engine` dropdown)*:

   ```powershell
   playwright install chromium
   ```

4. **Launch the app**:

   ```powershell
   .\.venv\Scripts\python.exe main.py
   ```

### Recommended Usage Flow
1. Click **Open / Connect Browser** and log in manually to Facebook inside the visible window (complete any 2FA/checkpoint if prompted).
2. Keep **Dry-Run Mode** ON, leave **Protect personal posts (shares only)** checked, pick your date range (e.g. `From 2005 to today` or custom `📅` calendar dates), and leave **Max items** blank for unlimited.
3. Click **Start Scan (Dry-Run)** and review the generated JSON/CSV report in `data/logs/`.
4. Toggle **Dry-Run Mode** OFF, click **Delete Filtered Posts…**, review the summary, wait for the 3-second countdown, and click **Confirm & Delete**.

### Optional: Connect to an Already-Open Browser (CDP)
Launch Edge or Chrome with a dedicated profile and remote debugging enabled:

```powershell
# Microsoft Edge (Windows PowerShell)
& "C:\Program Files (x86)\Microsoft Edge\Application\msedge.exe" --remote-debugging-port=9222 --user-data-dir="$env:USERPROFILE\SocialCleanerEdgeProfile"

# Google Chrome (Windows PowerShell)
& "C:\Program Files\Google\Chrome\Application\chrome.exe" --remote-debugging-port=9222 --user-data-dir="$env:USERPROFILE\SocialCleanerChromeProfile"
```

Then select **Existing Chrome/Edge (Remote Debugging CDP)** in the app and connect to `http://127.0.0.1:9222`.

---

## Running Unit Tests

All tests use Python's standard `unittest` module (also compatible with `pytest`):

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
```

---

## Privacy Note

The `data/` directory (containing your local browser session `data/browser_profile/` and exported logs `data/logs/`) is excluded via `.gitignore`. **Never commit `data/` or `*.log` files to a public repository.**
