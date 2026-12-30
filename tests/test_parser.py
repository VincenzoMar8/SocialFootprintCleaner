"""Unit test per parser date/testi, filtri, export JSON/CSV, selettori e guardrail."""

from __future__ import annotations

import csv
import json
import tempfile
import unittest
from datetime import date
from pathlib import Path

from config import CONFIRMATION_PHRASE, BrowserSettings, load_selectors
from core.models import (
    CleanerReport,
    CleanerStats,
    ItemType,
    PostItem,
    RunMode,
    ScanFilter,
    TargetSource,
)
from core.parser import (
    build_item_id,
    classify_item_type,
    deduplicate_items,
    detect_share_indicator,
    export_items_csv,
    export_items_json,
    export_report,
    extract_header_text,
    matches_filter,
    normalize_text_preview,
    parse_facebook_date,
    validate_confirmation_phrase,
)


class TestDateParser(unittest.TestCase):
    """Verifica il parsing delle date Facebook in italiano e inglese."""

    def setUp(self) -> None:
        self.ref = date(2026, 6, 15)

    def test_iso_and_numeric_dates(self) -> None:
        self.assertEqual(parse_facebook_date("2025-11-03", self.ref), date(2025, 11, 3))
        self.assertEqual(parse_facebook_date("14/03/2024", self.ref), date(2024, 3, 14))
        self.assertEqual(parse_facebook_date("05-01-25", self.ref), date(2025, 1, 5))

    def test_italian_textual_dates(self) -> None:
        self.assertEqual(
            parse_facebook_date("14 marzo 2024 alle ore 18:30", self.ref),
            date(2024, 3, 14),
        )
        # Senza anno, già passato nel 2026 -> 2026
        self.assertEqual(parse_facebook_date("10 maggio", self.ref), date(2026, 5, 10))
        # Senza anno, futuro rispetto al 15 giugno 2026 -> anno precedente (2025)
        self.assertEqual(parse_facebook_date("20 novembre", self.ref), date(2025, 11, 20))
        self.assertEqual(parse_facebook_date("Ieri alle ore 09:15", self.ref), date(2026, 6, 14))
        self.assertEqual(parse_facebook_date("Oggi", self.ref), date(2026, 6, 15))
        self.assertEqual(parse_facebook_date("Poco fa", self.ref), date(2026, 6, 15))

    def test_english_textual_dates(self) -> None:
        self.assertEqual(parse_facebook_date("March 14, 2024", self.ref), date(2024, 3, 14))
        self.assertEqual(parse_facebook_date("14 March 2024", self.ref), date(2024, 3, 14))
        self.assertEqual(parse_facebook_date("December 1", self.ref), date(2025, 12, 1))
        self.assertEqual(parse_facebook_date("Yesterday", self.ref), date(2026, 6, 14))
        self.assertEqual(parse_facebook_date("Just now", self.ref), date(2026, 6, 15))

    def test_relative_dates(self) -> None:
        self.assertEqual(parse_facebook_date("2 h", self.ref), date(2026, 6, 15))
        self.assertEqual(parse_facebook_date("5 min fa", self.ref), date(2026, 6, 15))
        self.assertEqual(parse_facebook_date("3 giorni fa", self.ref), date(2026, 6, 12))
        self.assertEqual(parse_facebook_date("2 sett", self.ref), date(2026, 6, 1))
        self.assertEqual(parse_facebook_date("1 mese fa", self.ref), date(2026, 5, 15))
        self.assertEqual(parse_facebook_date("2 years ago", self.ref), date(2024, 6, 15))

    def test_invalid_or_empty_dates(self) -> None:
        self.assertIsNone(parse_facebook_date("", self.ref))
        self.assertIsNone(parse_facebook_date("testo senza data", self.ref))
        self.assertIsNone(parse_facebook_date("32/13/2025", self.ref))


class TestClassificationAndNormalization(unittest.TestCase):
    """Verifica classificazione post/condivisione, anteprima e ID."""

    def test_classify_share_vs_post(self) -> None:
        self.assertEqual(
            classify_item_type("Mario Rossi ha condiviso un link."),
            ItemType.SHARE,
        )
        self.assertEqual(
            classify_item_type("Mario Rossi\n·\nha condiviso un post.\n2 ore fa"),
            ItemType.SHARE,
        )
        self.assertEqual(
            classify_item_type("Hai condiviso il post di Luca Bianchi."),
            ItemType.SHARE,
        )
        self.assertEqual(
            classify_item_type("John shared a video."),
            ItemType.SHARE,
        )
        self.assertEqual(
            classify_item_type("Bellissima giornata al mare!"),
            ItemType.POST,
        )
        self.assertEqual(
            classify_item_type("Hai aggiornato la tua immagine del profilo."),
            ItemType.POST,
        )
        self.assertEqual(classify_item_type("   "), ItemType.UNKNOWN)

    def test_own_post_mentioning_shared_in_body_is_protected(self) -> None:
        own_post = (
            "Jane Doe\n"
            "2 ore fa\n"
            "Oggi mio fratello ha condiviso una bellissima foto con noi!"
        )
        self.assertEqual(extract_header_text(own_post), "Jane Doe 2 ore fa")
        item_type, reason = detect_share_indicator(own_post)
        self.assertEqual(item_type, ItemType.POST)
        self.assertEqual(reason, "nessun_indicatore_condivisione")

    def test_embedded_post_and_aria_detect_share(self) -> None:
        item_type, reason = detect_share_indicator(
            "Jane Doe\n2 ore fa\nGuarda questo",
            has_embedded_post=True,
        )
        self.assertEqual(item_type, ItemType.SHARE)
        self.assertIn("autore_diverso_incorporato", reason)

        item_type2, reason2 = detect_share_indicator(
            "Jane Doe\n2 ore fa",
            aria_labels=["Azioni per questo post condiviso"],
        )
        self.assertEqual(item_type2, ItemType.SHARE)
        self.assertTrue(reason2.startswith(("aria:", "aria_re:")))

    def test_screenshot_group_share_card_detected(self) -> None:
        # Caso reale: nessuna scritta "ha condiviso" nell'header,
        # ma scheda autore/gruppo incorporata sotto la foto prima della barra reazioni.
        item_type, reason = detect_share_indicator(
            "Jane Doe\n31 dicembre 2016",
            has_embedded_post=True,
            embedded_source_label="Alex Smith ▸ Example Group",
        )
        self.assertEqual(item_type, ItemType.SHARE)
        self.assertIn("Alex Smith", reason)
        self.assertEqual(
            parse_facebook_date("31 dicembre 2016\u00a0·"),
            date(2016, 12, 31),
        )

    def test_own_post_without_embedded_source_stays_protected(self) -> None:
        item_type, reason = detect_share_indicator(
            "Jane Doe\n31 dicembre 2016",
            has_embedded_post=False,
            embedded_source_label="",
        )
        self.assertEqual(item_type, ItemType.POST)
        self.assertEqual(reason, "nessun_indicatore_condivisione")

    def test_verified_page_and_nested_card_shares_detected(self) -> None:
        # Pagina verificata sotto l'immagine
        t1, r1 = detect_share_indicator(
            "Jane Doe\n23 dicembre 2016",
            has_embedded_post=True,
            embedded_source_label="Verified Page",
        )
        self.assertEqual(t1, ItemType.SHARE)
        self.assertIn("Verified Page", r1)

        # Pagina annidata sopra l'immagine
        t2, r2 = detect_share_indicator(
            "Jane Doe\n30 dicembre 2016",
            has_embedded_post=True,
            embedded_source_label="Example Page",
        )
        self.assertEqual(t2, ItemType.SHARE)
        self.assertIn("Example Page", r2)

    def test_ghost_empty_status_post_detected_and_filtered(self) -> None:
        # "ha aggiornato il suo stato." senza testo/media/allegati
        t_ghost, r_ghost = detect_share_indicator(
            "Jane Doe ha aggiornato il suo stato.\n30 dicembre 2016",
            is_ghost_empty_post=True,
        )
        self.assertEqual(t_ghost, ItemType.GHOST)
        self.assertIn("post_fantasma", r_ghost)

        # Uno stato personale CON contenuto resta POST (protetto)
        t_real, _ = detect_share_indicator(
            "Jane Doe ha aggiornato il suo stato.\n30 dicembre 2016",
            is_ghost_empty_post=False,
        )
        self.assertEqual(t_real, ItemType.POST)

        ghost_item = PostItem(
            item_id="g1",
            item_type=ItemType.GHOST,
            date_raw="30 dicembre 2016",
            parsed_date=date(2016, 12, 30),
            text_preview="[Post fantasma] Jane Doe ha aggiornato il suo stato.",
            share_reason=r_ghost,
        )
        # Incluso quando filter=SHARE e include_ghost_posts=True
        ok, _ = matches_filter(
            ghost_item,
            ScanFilter(
                start_date=date(2016, 1, 1),
                end_date=date(2016, 12, 31),
                item_type_filter=ItemType.SHARE,
                include_ghost_posts=True,
            ),
        )
        self.assertTrue(ok)
        # Escluso quando include_ghost_posts=False
        nok, _ = matches_filter(
            ghost_item,
            ScanFilter(
                start_date=date(2016, 1, 1),
                end_date=date(2016, 12, 31),
                item_type_filter=ItemType.SHARE,
                include_ghost_posts=False,
            ),
        )
        self.assertFalse(nok)

    def test_external_media_domain_share_detected(self) -> None:
        # Screenshot GIF esterna (MEDIA.GIPHY.COM / WWW.HILARIOUSGIFS.COM / I.PINIMG.COM)
        t1, r1 = detect_share_indicator(
            "Jane Doe\n31 dicembre 2016",
            external_media_domain="MEDIA.GIPHY.COM",
        )
        self.assertEqual(t1, ItemType.SHARE)
        self.assertIn("MEDIA.GIPHY.COM", r1)

        t2, r2 = detect_share_indicator(
            "Jane Doe\n29 dicembre 2016",
            external_media_domain="WWW.HILARIOUSGIFS.COM",
        )
        self.assertEqual(t2, ItemType.SHARE)
        self.assertIn("WWW.HILARIOUSGIFS.COM", r2)

        # Verifica parsing dei formati data reali letti nei log Facebook
        self.assertEqual(
            parse_facebook_date("31 dicembre 2016, visualizza post"),
            date(2016, 12, 31),
        )
        self.assertEqual(
            parse_facebook_date("Mercoledì 21 dicembre 2016 alle ore 23:41 ·"),
            date(2016, 12, 21),
        )

    def test_normalize_text_preview(self) -> None:
        text = "Riga uno\n\n   Riga due\t\tRiga tre"
        self.assertEqual(normalize_text_preview(text), "Riga uno Riga due Riga tre")
        long_text = "a" * 200
        preview = normalize_text_preview(long_text, max_length=50)
        self.assertEqual(len(preview), 50)
        self.assertTrue(preview.endswith("…"))

    def test_build_item_id_deterministic_and_dedup(self) -> None:
        id1 = build_item_id("https://facebook.com/me/posts/123", "10 maggio", "ciao")
        id2 = build_item_id("https://facebook.com/me/posts/123", "altro", "altro")
        self.assertEqual(id1, id2)

        items = [
            PostItem(item_id="a", item_type=ItemType.POST, text_preview="uno"),
            PostItem(item_id="a", item_type=ItemType.POST, text_preview="duplicato"),
            PostItem(item_id="b", item_type=ItemType.SHARE, text_preview="due"),
        ]
        deduped = deduplicate_items(items)
        self.assertEqual([i.item_id for i in deduped], ["a", "b"])


class TestFiltersAndValidation(unittest.TestCase):
    """Verifica validazione filtri, matching e conferma esplicita."""

    def setUp(self) -> None:
        self.sample_share = PostItem(
            item_id="s1",
            item_type=ItemType.SHARE,
            date_raw="10 maggio 2026",
            parsed_date=date(2026, 5, 10),
            text_preview="Articolo interessante su Python",
            url_or_dom_id="https://www.facebook.com/me/posts/111",
        )
        self.sample_no_date = PostItem(
            item_id="u1",
            item_type=ItemType.POST,
            date_raw="",
            parsed_date=None,
            text_preview="Post senza data visibile",
        )

    def test_filter_validation(self) -> None:
        # None e 0 significano illimitato (nessun limite fisso)
        ScanFilter(max_items=None).validate()
        ScanFilter(max_items=0).validate()
        with self.assertRaises(ValueError):
            ScanFilter(max_items=-1).validate()
        with self.assertRaises(ValueError):
            ScanFilter(
                start_date=date(2026, 6, 1),
                end_date=date(2026, 5, 1),
            ).validate()
        with self.assertRaises(ValueError):
            ScanFilter(start_date=date(2026, 5, 1), end_date=None).validate(
                require_date_range=True
            )
        # Protezione solo condivisioni rifiuta "Tutti" (None) e "Solo post" (POST)
        with self.assertRaises(ValueError):
            ScanFilter(
                start_date=date(2026, 5, 1),
                end_date=date(2026, 5, 31),
                item_type_filter=None,
            ).validate(require_date_range=True, require_shares_only=True)
        with self.assertRaises(ValueError):
            ScanFilter(
                start_date=date(2026, 5, 1),
                end_date=date(2026, 5, 31),
                item_type_filter=ItemType.POST,
            ).validate(require_date_range=True, require_shares_only=True)
        # Con ItemType.SHARE passa
        ScanFilter(
            start_date=date(2026, 5, 1),
            end_date=date(2026, 5, 31),
            item_type_filter=ItemType.SHARE,
        ).validate(require_date_range=True, require_shares_only=True)

    def test_matches_filter(self) -> None:
        ok_filter = ScanFilter(
            start_date=date(2026, 5, 1),
            end_date=date(2026, 5, 31),
            item_type_filter=ItemType.SHARE,
            keyword="python",
            max_items=10,
        )
        matched, _ = matches_filter(self.sample_share, ok_filter)
        self.assertTrue(matched)

        wrong_type = ScanFilter(
            start_date=date(2026, 5, 1),
            end_date=date(2026, 5, 31),
            item_type_filter=ItemType.POST,
        )
        matched, reason = matches_filter(self.sample_share, wrong_type)
        self.assertFalse(matched)
        self.assertIn("tipo", reason)

        out_of_range = ScanFilter(
            start_date=date(2026, 6, 1),
            end_date=date(2026, 6, 30),
        )
        matched, reason = matches_filter(self.sample_share, out_of_range)
        self.assertFalse(matched)
        self.assertIn("precedente", reason)

        exclude_unknown = ScanFilter(
            start_date=date(2026, 5, 1),
            end_date=date(2026, 5, 31),
            include_unknown_dates=False,
        )
        matched, _ = matches_filter(self.sample_no_date, exclude_unknown)
        self.assertFalse(matched)

        include_unknown = ScanFilter(
            start_date=date(2026, 5, 1),
            end_date=date(2026, 5, 31),
            include_unknown_dates=True,
        )
        matched, _ = matches_filter(self.sample_no_date, include_unknown)
        self.assertTrue(matched)

    def test_confirmation_phrase(self) -> None:
        self.assertTrue(validate_confirmation_phrase(CONFIRMATION_PHRASE, CONFIRMATION_PHRASE))
        self.assertTrue(validate_confirmation_phrase(f"  {CONFIRMATION_PHRASE}  ", CONFIRMATION_PHRASE))
        self.assertFalse(validate_confirmation_phrase("elimina post", CONFIRMATION_PHRASE))
        self.assertFalse(validate_confirmation_phrase("", CONFIRMATION_PHRASE))


class TestExportAndConfig(unittest.TestCase):
    """Verifica export JSON/CSV, selettori configurabili e guardrail headless."""

    def test_export_json_and_csv(self) -> None:
        item = PostItem(
            item_id="abc123",
            item_type=ItemType.SHARE,
            date_raw="14 marzo 2026",
            parsed_date=date(2026, 3, 14),
            text_preview="Anteprima test con accenti: è à ò",
            url_or_dom_id="https://www.facebook.com/me/posts/999",
            source=TargetSource.ACTIVITY_LOG,
            action_taken="scansionato",
            reason="idoneo (dry-run)",
        )
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            json_path = export_items_json([item], tmp_dir / "out.json", metadata={"mode": "dry_run"})
            csv_path = export_items_csv([item], tmp_dir / "out.csv")

            payload = json.loads(json_path.read_text(encoding="utf-8"))
            self.assertEqual(payload["count"], 1)
            self.assertEqual(payload["items"][0]["date"], "2026-03-14")
            self.assertEqual(payload["items"][0]["type"], "condivisione")

            with csv_path.open("r", encoding="utf-8-sig", newline="") as handle:
                rows = list(csv.DictReader(handle))
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["item_id"], "abc123")
            self.assertIn("è à ò", rows[0]["text_preview"])

    def test_export_report_populates_paths(self) -> None:
        report = CleanerReport(
            mode=RunMode.DRY_RUN,
            source=TargetSource.PROFILE,
            started_at="2026-06-15T10:00:00",
            finished_at="2026-06-15T10:01:00",
            stopped_by_user=False,
            paused_by_safety=False,
            safety_reason="",
            stats=CleanerStats(scanned=3, matched=2, deleted=0, skipped=1, errors=0),
            items=[],
        )
        with tempfile.TemporaryDirectory() as tmp:
            export_report(report, Path(tmp), export_json=True, export_csv=True)
            self.assertTrue(Path(report.exported_json_path).exists())
            self.assertTrue(Path(report.exported_csv_path).exists())

    def test_selectors_json_loads_all_sections(self) -> None:
        selectors = load_selectors()
        for key in ("urls", "session", "safety", "feed", "actions", "classification"):
            self.assertIn(key, selectors)
        self.assertIn("facebook.com", selectors["urls"]["home"])

    def test_headless_mode_is_blocked(self) -> None:
        with self.assertRaises(ValueError):
            BrowserSettings(headless=True)
        with self.assertRaises(ValueError):
            BrowserSettings(mode="invalid_mode")


if __name__ == "__main__":
    unittest.main()
