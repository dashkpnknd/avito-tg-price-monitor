import unittest
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from app.admin_bot import spreadsheet_id
from app.projects import all_project_configs, config_for_project, save_projects
from app.monitor import (
    AvitoItem,
    AutoloadRow,
    Config,
    Issue,
    Monitor,
    MonitorError,
    Product,
    SheetSource,
    extract_autoload_rows,
    extract_products,
    fetch_script_price_products,
    cell,
    classify_unmatched_client_row,
    canonical_title,
    avito_json,
    fetch_active_avito_items,
    issue_example,
    issue_digests,
    http_text,
    parse_phone_title,
    product_matches,
    matching_client_products,
    replay_saved_report,
    replace_telegram_report,
    unmatched_client_note,
    load_state,
    save_state,
)


class MatchingTests(unittest.TestCase):
    def notification_config(self, directory: str) -> Config:
        return Config(
            project_name="Тестовый проект",
            client_sources=(),
            client_spreadsheet_ids=(),
            autoload_sources=(),
            autoload_spreadsheet_ids=(),
            telegram_token="test-token",
            telegram_chat_id="-1001",
            avito_client_id="client",
            avito_client_secret="secret",
            state_path=Path(directory) / "state.json",
            check_interval_minutes=60,
            mismatch_grace=timedelta(hours=5),
            notification_repeat=timedelta(hours=24),
            max_avito_pages=1,
            dry_run=False,
        )

    def test_disabled_base_project_keeps_registry_projects_running(self):
        with TemporaryDirectory() as directory:
            base = replace(self.notification_config(directory), monitor_enabled=False)
            save_projects(base, [{
                "name": "Другой город", "client_spreadsheet_id": "client-sheet",
                "autoload_spreadsheet_id": "autoload-sheet",
                "avito_client_id": "client", "avito_client_secret": "secret",
                "delay_hours": 5,
            }])
            configs = all_project_configs(base)
            self.assertEqual(["Другой город"], [config.project_name for config in configs])
            self.assertTrue(configs[0].monitor_enabled)

    def test_retired_sheet_redirect_is_scoped_to_the_exact_feed_pair(self):
        with TemporaryDirectory() as directory:
            base = self.notification_config(directory)
            entry = dict(name="Test", client_spreadsheet_id="old", autoload_spreadsheet_id="feed",
                         avito_client_id="client", avito_client_secret="secret")
            original = config_for_project(base, entry)
            save_state(base.state_path.parent / "retired-client-sheets.json", {"feed": {"old": "new"}})
            cfg = config_for_project(base, entry)
            self.assertEqual(cfg.state_path, original.state_path)
            self.assertEqual(cfg.client_spreadsheet_ids, ("new",))
            self.assertEqual(cfg.client_sources[0].spreadsheet_id, "new")
            for key, value, expected in [("autoload_spreadsheet_id", "other", "old"),
                                         ("client_spreadsheet_id", "future", "future")]:
                self.assertEqual(config_for_project(base, {**entry, key: value}).client_spreadsheet_ids, (expected,))

    @staticmethod
    def notification_issue() -> Issue:
        product = Product("product", "Телефоны (авито)", 2, {"title": "iPhone"}, 100)
        autoload = AutoloadRow("Avito", 2, {"title": "iPhone"}, 90, "123", "")
        avito = AvitoItem("123", "iPhone", 90, "active", "")
        return Issue("product:123", product, autoload, avito, ("цена не дошла из клиентской таблицы в автозагрузку",))

    def test_unconfirmed_issue_stays_out_of_report_until_grace_period(self):
        issue = self.notification_issue()
        started = datetime(2026, 10, 1, 9, tzinfo=timezone.utc)
        with TemporaryDirectory() as directory:
            monitor = Monitor(self.notification_config(directory))
            with patch("app.monitor.now_utc", return_value=started), patch(
                "app.monitor.send_telegram", return_value=42
            ) as sent:
                monitor._notify([issue])
                sent.assert_not_called()
            with patch("app.monitor.now_utc", return_value=started + timedelta(hours=5)), patch(
                "app.monitor.edit_telegram"
            ) as edited, patch("app.monitor.send_telegram", return_value=42) as sent:
                monitor._notify([issue])
                edited.assert_not_called()
                sent.assert_called_once()
            with patch("app.monitor.now_utc", return_value=started + timedelta(hours=29)), patch(
                "app.monitor.send_telegram", return_value=43
            ) as sent, patch("app.monitor.delete_telegram") as deleted:
                monitor._notify([issue])
                sent.assert_called_once()
                deleted.assert_called_once_with(monitor.config, 42)
            self.assertEqual(["43"], load_state(monitor.config.state_path)["__monitor__"]["report_message_ids"])

    def test_same_avito_ad_keeps_one_timer_when_client_row_changes(self):
        row = AutoloadRow("Avito", 2, {"model": "Pixel 11"}, 90, "123", "")
        active = {"123": AvitoItem("123", "Pixel 11", 90, "active", "")}
        monitor = Monitor(None)
        first = monitor._find_issues([Product("old-row", "Телефоны", 2, {"model": "Pixel 11"}, 100)], [row], active)
        moved = monitor._find_issues([Product("new-row", "Телефоны", 3, {"model": "Pixel 11"}, 100)], [row], active)
        self.assertEqual("avito:123", first[0].key)
        self.assertEqual(first[0].key, moved[0].key)

    def test_active_listing_without_feed_row_is_recorded_for_audit(self):
        active = {"123": AvitoItem("123", "Pixel 11", 90000, "active", "")}
        with self.assertLogs(level="WARNING") as logs:
            self.assertEqual([], Monitor(None)._find_issues([], [], active))
        self.assertIn('listings=[["123","Pixel 11",90000]]', "\n".join(logs.output))

    def test_existing_all_clear_card_is_removed_without_waiting_for_morning(self):
        checked = datetime(2026, 12, 1, 10, tzinfo=timezone.utc)
        old_text = "🏪 <b>Тестовый проект</b>\n\n✅ Всё в порядке, подтверждённых расхождений цен нет."
        with TemporaryDirectory() as directory:
            monitor = Monitor(self.notification_config(directory))
            save_state(monitor.config.state_path, {"__monitor__": {
                "report_message_ids": ["42"], "report_messages": [old_text],
                "report_signature": "ok", "report_format_version": "2",
                "last_digest_at": checked.isoformat(),
            }})
            with patch("app.monitor.now_utc", return_value=checked + timedelta(minutes=5)), patch(
                "app.monitor.delete_telegram"
            ) as deleted, patch("app.monitor.send_telegram") as sent:
                self.assertEqual(0, replay_saved_report(monitor.config))
                monitor._notify([])
                deleted.assert_called_once_with(monitor.config, 42)
                sent.assert_not_called()

    def test_existing_client_row_timer_migrates_to_avito_ad_id(self):
        started = datetime(2026, 11, 22, 9, tzinfo=timezone.utc)
        with TemporaryDirectory() as directory:
            monitor = Monitor(self.notification_config(directory))
            save_state(monitor.config.state_path, {
                "old-client-row:123": {"first_seen": started.isoformat(), "notified": "false"},
            })
            issue = self.notification_issue()
            issue = Issue("avito:123", issue.product, issue.autoload, issue.avito, issue.reasons)
            with patch("app.monitor.now_utc", return_value=started + timedelta(hours=5)), patch(
                "app.monitor.send_telegram", return_value=42
            ) as sent:
                monitor._notify([issue])
                self.assertIn("1 позиция", sent.call_args.args[1])
            state = load_state(monitor.config.state_path)
            self.assertNotIn("old-client-row:123", state)
            self.assertEqual(started.isoformat(), state["avito:123"]["first_seen"])

    def test_replays_saved_report_without_a_new_price_check(self):
        issue = self.notification_issue()
        checked = datetime(2026, 11, 18, 12, tzinfo=timezone.utc)
        with TemporaryDirectory() as directory:
            monitor = Monitor(self.notification_config(directory))
            with patch("app.monitor.now_utc", return_value=checked), patch(
                "app.monitor.send_telegram", return_value=42
            ) as first_send:
                monitor._notify([issue], force_notify=True)
            original_text = first_send.call_args.args[1]
            with patch("app.monitor.now_utc", return_value=checked + timedelta(minutes=10)), patch(
                "app.monitor.send_telegram", return_value=43
            ) as replay_send, patch("app.monitor.delete_telegram") as deleted, patch(
                "app.monitor.fetch_active_avito_items", side_effect=AssertionError("Avito must not be queried")
            ):
                self.assertEqual(1, replay_saved_report(monitor.config))
            self.assertEqual(original_text, replay_send.call_args.args[1])
            deleted.assert_called_once_with(monitor.config, 42)
            meta = load_state(monitor.config.state_path)["__monitor__"]
            self.assertEqual(["43"], meta["report_message_ids"])
            self.assertEqual([original_text], meta["report_messages"])

    def test_does_not_replay_an_outdated_report(self):
        checked = datetime(2026, 11, 18, 12, tzinfo=timezone.utc)
        with TemporaryDirectory() as directory:
            monitor = Monitor(self.notification_config(directory))
            with patch("app.monitor.now_utc", return_value=checked), patch(
                "app.monitor.send_telegram", return_value=42
            ):
                monitor._notify([self.notification_issue()], force_notify=True)
            with patch("app.monitor.now_utc", return_value=checked + timedelta(hours=4)), patch(
                "app.monitor.send_telegram"
            ) as sent:
                with self.assertRaises(MonitorError):
                    replay_saved_report(monitor.config)
                sent.assert_not_called()

    def test_transient_issue_stays_silent(self):
        issue = self.notification_issue()
        started = datetime(2026, 10, 1, 9, tzinfo=timezone.utc)
        with TemporaryDirectory() as directory:
            monitor = Monitor(self.notification_config(directory))
            with patch("app.monitor.now_utc", return_value=started), patch(
                "app.monitor.send_telegram", return_value=42
            ):
                monitor._notify([issue])
            with patch("app.monitor.now_utc", return_value=started + timedelta(hours=1)), patch(
                "app.monitor.send_telegram"
            ) as sent, patch("app.monitor.edit_telegram") as edited:
                monitor._notify([issue])
                sent.assert_not_called()
                edited.assert_not_called()
            with patch("app.monitor.now_utc", return_value=started + timedelta(hours=2)), patch(
                "app.monitor.send_telegram"
            ) as sent, patch("app.monitor.edit_telegram") as edited:
                monitor._notify([])
                sent.assert_not_called()
                edited.assert_not_called()
            meta = load_state(monitor.config.state_path)["__monitor__"]
            self.assertNotIn("report_message_ids", meta)
            self.assertEqual("ok", meta["report_signature"])

    def test_leaves_an_old_report_when_telegram_refuses_deletion(self):
        issue = self.notification_issue()
        started = datetime(2026, 10, 1, 9, tzinfo=timezone.utc)
        with TemporaryDirectory() as directory:
            monitor = Monitor(self.notification_config(directory))
            with patch("app.monitor.now_utc", return_value=started), patch("app.monitor.send_telegram", return_value=42):
                monitor._notify([issue], force_notify=True)
            with patch("app.monitor.now_utc", return_value=started + timedelta(hours=1)), patch(
                "app.monitor.send_telegram", return_value=43
            ), patch("app.monitor.delete_telegram", side_effect=MonitorError("too old")) as deleted:
                monitor._notify([issue], force_notify=True)
                deleted.assert_called_once_with(monitor.config, 42)
            self.assertEqual(["43"], load_state(monitor.config.state_path)["__monitor__"]["report_message_ids"])

    def test_removes_the_card_when_the_issue_is_resolved(self):
        issue = self.notification_issue()
        started = datetime(2026, 10, 1, 9, tzinfo=timezone.utc)
        with TemporaryDirectory() as directory:
            monitor = Monitor(self.notification_config(directory))
            with patch("app.monitor.now_utc", return_value=started), patch(
                "app.monitor.send_telegram", return_value=42
            ):
                monitor._notify([issue], force_notify=True)
            with patch("app.monitor.now_utc", return_value=started + timedelta(hours=1)), patch(
                "app.monitor.delete_telegram"
            ) as deleted, patch("app.monitor.send_telegram") as sent, patch(
                "app.monitor.edit_telegram"
            ) as edited:
                monitor._notify([])
                deleted.assert_called_once_with(monitor.config, 42)
                sent.assert_not_called()
                edited.assert_not_called()
            self.assertNotIn("report_messages", load_state(monitor.config.state_path)["__monitor__"])

    def test_message_count_can_grow_and_shrink_without_duplicate_cards(self):
        with TemporaryDirectory() as directory:
            config = self.notification_config(directory)
            with patch("app.monitor.edit_telegram") as edited, patch(
                "app.monitor.send_telegram", side_effect=[102, 103]
            ) as sent, patch("app.monitor.delete_telegram") as deleted:
                ids, changed = replace_telegram_report(config, [101], ["A changed", "B", "C"], ["A old"])
                self.assertEqual([101, 102, 103], ids)
                self.assertEqual(3, changed)
                edited.assert_called_once_with(config, 101, "A changed")
                self.assertEqual(2, sent.call_count)
                deleted.assert_not_called()
            with patch("app.monitor.edit_telegram") as edited, patch("app.monitor.send_telegram") as sent, patch(
                "app.monitor.delete_telegram"
            ) as deleted:
                ids, changed = replace_telegram_report(config, [101, 102, 103], ["A newest"], ["A changed", "B", "C"])
                self.assertEqual([101], ids)
                self.assertEqual(1, changed)
                edited.assert_called_once_with(config, 101, "A newest")
                sent.assert_not_called()
                self.assertEqual([102, 103], [call.args[1] for call in deleted.call_args_list])

    def test_partial_growth_cleans_up_new_cards_and_restores_old_text(self):
        with TemporaryDirectory() as directory:
            config = self.notification_config(directory)
            with patch("app.monitor.edit_telegram") as edited, patch(
                "app.monitor.send_telegram", side_effect=[102, MonitorError("send failed")]
            ), patch("app.monitor.delete_telegram") as deleted:
                with self.assertRaises(MonitorError):
                    replace_telegram_report(config, [101], ["A changed", "B", "C"], ["A old"])
                self.assertEqual(["A changed", "A old"], [call.args[2] for call in edited.call_args_list])
                deleted.assert_called_once_with(config, 102)

    def test_manual_report_stays_live_before_the_normal_grace_period(self):
        issue = self.notification_issue()
        started = datetime(2026, 10, 1, 9, tzinfo=timezone.utc)
        with TemporaryDirectory() as directory:
            monitor = Monitor(self.notification_config(directory))
            with patch("app.monitor.now_utc", return_value=started), patch(
                "app.monitor.send_telegram", return_value=42
            ):
                monitor._notify([issue], force_notify=True)
            with patch("app.monitor.now_utc", return_value=started + timedelta(hours=1)), patch(
                "app.monitor.delete_telegram"
            ) as deleted:
                monitor._notify([issue])
                deleted.assert_not_called()

    def test_second_manual_report_is_suppressed_for_five_minutes(self):
        issue = self.notification_issue()
        started = datetime(2026, 10, 1, 9, tzinfo=timezone.utc)
        with TemporaryDirectory() as directory:
            monitor = Monitor(self.notification_config(directory))
            with patch("app.monitor.now_utc", return_value=started), patch(
                "app.monitor.send_telegram", return_value=42
            ):
                monitor._notify([issue], force_notify=True)
            with patch("app.monitor.now_utc", return_value=started + timedelta(minutes=2)), patch(
                "app.monitor.send_telegram"
            ) as sent:
                monitor._notify([issue], force_notify=True)
                sent.assert_not_called()

    def test_extracts_google_spreadsheet_id_for_admin_wizard(self):
        self.assertEqual(
            "1abc_DEF-123456789012345",
            spreadsheet_id("https://docs.google.com/spreadsheets/d/1abc_DEF-123456789012345/edit#gid=0"),
        )
        self.assertIsNone(spreadsheet_id("https://example.test/not-a-sheet"))

    def test_extracts_title_price_products(self):
        rows = [["Title", "Price"], ["Apple Watch SE 3 (2025) 40mm Midnight", "24 990"]]
        products = extract_products(SheetSource("Часы", "id", "gid"), rows)
        self.assertEqual(1, len(products))
        self.assertEqual(24990, products[0].price)
        self.assertEqual("Apple Watch SE 3 (2025) 40mm Midnight", products[0].parameters["title"])

    def test_requires_all_client_parameters(self):
        product = Product("key", "Клиент", 2, {"model": "iPhone 16", "memorysize": "128 ГБ", "color": "Черный"}, 59990)
        matching = AutoloadRow("Авито", 2, {"model": "iPhone 16", "memorysize": "128ГБ", "color": "черный", "akb": ""}, 59990, "123456", "")
        different_memory = AutoloadRow("Авито", 3, {"model": "iPhone 16", "memorysize": "256 ГБ", "color": "черный"}, 59990, "123457", "")
        self.assertTrue(product_matches(product, matching))
        self.assertFalse(product_matches(product, different_memory))

    def test_storage_units_are_not_equated_by_source_matcher(self):
        product = Product(
            "client-1", "Телефоны (авито)", 42,
            {"model": "iPhone 17 Pro Max", "memorysize": "1 ТБ", "color": "серебристый"}, 134499,
        )
        row = AutoloadRow(
            "Авито", 5,
            {"model": "iPhone 17 Pro Max", "memorysize": "1024 ГБ", "color": "серебристый"},
            134499, "123", "",
        )
        self.assertFalse(product_matches(product, row))
        self.assertEqual([product], matching_client_products(row, [product]))

    def test_android_template_metadata_does_not_block_matching(self):
        rows = [
            ["Причина без цены", "Vendor", "Model", "SimConfig", "Color", "MemorySize", "RamSize", "Price"],
            ["", "Google", "Pixel 10", "SIM + eSIM", "синий", "256 ГБ", "12 ГБ", "73990"],
            ["", "Xiaomi", "17 Ultra", "SIM + eSIM", "белый", "512 ГБ", "16 ГБ", "109990"],
        ]
        products = extract_products(SheetSource("Телефоны", "id", "gid"), rows)
        self.assertNotIn("причинабезцены", products[0].parameters)
        pixel = AutoloadRow("Авито", 775, {
            "vendor": "Google", "model": "Pixel 10", "simconfig": "SIM + eSIM",
            "color": "синий", "memorysize": "256 ГБ", "ramsize": "12 ГБ",
        }, 73990, "123", "")
        xiaomi = AutoloadRow("Авито", 757, {
            "vendor": "Xiaomi", "model": "17 Ultra", "simconfig": "SIM + eSIM",
            "color": "белый", "memorysize": "512 ГБ", "ramsize": "16 ГБ",
        }, 109990, "456", "")
        active = {
            "123": AvitoItem("123", "Google Pixel 10", 73990, "active", ""),
            "456": AvitoItem("456", "Xiaomi 17 Ultra", 109990, "active", ""),
        }
        self.assertEqual([], Monitor(None)._find_issues(products, [pixel, xiaomi], active))

    def test_script_price_reader_uses_all_price_tabs_in_workbook_order(self):
        sheets = [
            ("Основной прайс", [["Model", "Color", "Price"], ["Pixel 10", "синий", "73990"]]),
            ("Рабочий лист", [["Model", "Color"], ["Pixel 10", "синий"]]),
            ("Телефоны (авито)", [["Model", "Color", "Price"], ["Pixel 10", "синий", "74990"]]),
        ]
        with patch("app.monitor.http_bytes", return_value=b"xlsx"), patch("app.monitor.parse_xlsx_workbook", return_value=sheets):
            products = fetch_script_price_products("client-id")
        self.assertEqual(["Основной прайс", "Телефоны (авито)"], [p.source_name for p in products])
        row = AutoloadRow("Avito - Мобильные телефоны", 3, {"model": "Pixel 10", "color": "синий"}, 73990, "1", "")
        self.assertEqual([products[0], products[1]], matching_client_products(row, products))
        self.assertEqual([], Monitor(None)._find_issues(products, [row], {
            "1": AvitoItem("1", "Pixel 10", 73990, "active", "")
        }))

    def test_registry_category_list_does_not_limit_script_price_tabs(self):
        base = self.notification_config("/tmp")
        project = config_for_project(base, {
            "name": "Город", "client_spreadsheet_id": "client-id", "autoload_spreadsheet_id": "autoload-id",
            "avito_client_id": "id", "avito_client_secret": "secret", "client_tab_names": ["Телефоны"],
        })
        self.assertEqual("Все листы прайса", project.client_sources[0].name)
        self.assertFalse(project.client_sources[0].gid.startswith("tab:"))

    def test_all_script_metadata_aliases_are_ignored_on_both_sides(self):
        for alias in ("Причина без цены", "Причина отсутствия цены", "Reason Without Price", "Missing Price Reason"):
            with self.subTest(alias=alias):
                product = extract_products(
                    SheetSource("Телефоны", "id", "gid"),
                    [[alias, "Model", "Color", "Price"], ["", "Pixel 10", "синий", "73990"]],
                )[0]
                row = extract_autoload_rows(
                    SheetSource("Avito", "id", "gid"),
                    [[alias, "Model", "Color", "Price", "Ссылка на объявление"],
                     ["", "Pixel 10", "синий", "73990", "https://www.avito.ru/x_123456"]],
                )[0]
                self.assertTrue(product_matches(product, row))
                self.assertEqual({"model", "color"}, set(product.parameters))
                self.assertNotIn(alias.lower().replace(" ", ""), row.parameters)

    def test_source_uses_first_exact_row_and_distinct_color_stays_distinct(self):
        products = [
            Product("one", "Телефоны", 10, {"model": "17 Ultra", "memorysize": "1024 ГБ", "color": "белый"}, 123990),
            Product("two", "Телефоны", 11, {"model": "17 Ultra", "memorysize": "1 ТБ", "color": "белый"}, 124990),
            Product("three", "Телефоны", 12, {"model": "17 Ultra", "memorysize": "1 ТБ", "color": "черный"}, 124990),
        ]
        row = AutoloadRow("Авито", 100, {"model": "17 Ultra", "memorysize": "1 ТБ", "color": "белый"}, 124990, "1", "")
        self.assertEqual([products[1]], matching_client_products(row, products))
        self.assertFalse(product_matches(products[2], row))

    def test_source_uses_first_row_for_duplicate_skus(self):
        products = [
            Product("one", "Телефоны", 10, {"model": "17 Ultra", "memorysize": "1 ТБ", "color": "белый"}, 123990),
            Product("two", "Телефоны", 11, {"model": "17 Ultra", "memorysize": "1 ТБ", "color": "белый"}, 124990),
        ]
        row = AutoloadRow("Авито", 100, {"model": "17 Ultra", "memorysize": "1 ТБ", "color": "белый"}, 123990, "1", "")
        active = {"1": AvitoItem("1", "Xiaomi 17 Ultra", 123990, "active", "")}
        issues = Monitor(None)._find_issues(products, [row], active)
        self.assertEqual([], issues)

    def test_live_log_xiaomi_1024gb_matches_client_without_false_alert(self):
        # The price-to-Avito log for KingStore Нижневартовск marks Avito R757
        # "Нет в прайсе" and client R302 "Нет в Авито" on 2026-11-13.
        client = Product("xiaomi", "Телефоны", 302, {
            "vendor": "Xiaomi", "model": "17 Ultra", "simconfig": "SIM + eSIM",
            "color": "белый", "memorysize": "1024 ГБ", "ramsize": "16 ГБ",
        }, 123990)
        row = AutoloadRow("Avito - Мобильные телефоны", 757, {
            "vendor": "Xiaomi", "model": "17 Ultra", "simconfig": "SIM + eSIM",
            "color": "белый", "memorysize": "1 ТБ", "ramsize": "16 ГБ",
        }, 123990, "8577805795", "")
        active = {row.ad_id: AvitoItem(row.ad_id, "Xiaomi 17 Ultra", 123990, "active", "")}
        issues = Monitor(None)._find_issues([client], [row], active)
        self.assertEqual([], issues)
        self.assertEqual([client], matching_client_products(row, [client]))
        active[row.ad_id] = AvitoItem(row.ad_id, "Xiaomi 17 Ultra", 124990, "active", "")
        issues = Monitor(None)._find_issues([client], [row], active)
        self.assertEqual(1, len(issues))
        self.assertEqual(client, issues[0].product)
        self.assertEqual(("цена не дошла из автозагрузки в Авито",), issues[0].reasons)

    def test_android_brand_prefix_and_ram_units_match_only_when_vendor_agrees(self):
        client = Product("pixel", "Телефоны", 42, {
            "vendor": "Google", "model": "Pixel 10", "memorysize": "256 ГБ",
            "ramsize": "12 GB", "color": "синий", "simconfig": "SIM + eSIM",
        }, 73990)
        row = AutoloadRow("Автозагрузка", 100, {
            "vendor": "Google", "model": "Google Pixel 10", "memorysize": "256 GB",
            "ramsize": "12 ГБ", "color": "синий", "simconfig": "SIM + eSIM",
        }, 73990, "123", "")
        self.assertEqual([client], matching_client_products(row, [client]))
        wrong_vendor = AutoloadRow(row.source_name, row.row, {**row.parameters, "vendor": "Xiaomi"}, row.price, row.ad_id, row.url)
        self.assertEqual([], matching_client_products(wrong_vendor, [client]))
        wrong_color = AutoloadRow(row.source_name, row.row, {**row.parameters, "color": "черный"}, row.price, row.ad_id, row.url)
        self.assertEqual([], matching_client_products(wrong_color, [client]))

    def test_ambiguous_equivalent_rows_do_not_claim_a_client_price(self):
        clients = [
            Product("one", "Телефоны", 42, {"model": "17 Ultra", "memorysize": "1024 ГБ", "color": "белый"}, 123990),
            Product("two", "Телефоны", 43, {"model": "17 Ultra", "memorysize": "1024 GB", "color": "белый"}, 124990),
        ]
        row = AutoloadRow("Автозагрузка", 100, {"model": "17 Ultra", "memorysize": "1 ТБ", "color": "белый"}, 123990, "123", "")
        self.assertEqual([], matching_client_products(row, clients))
        with self.assertLogs(level="WARNING") as logs:
            issues = Monitor(None)._find_issues(clients, [row], {"123": AvitoItem("123", "Xiaomi 17 Ultra", 123990, "active", "")})
        self.assertEqual([], issues)
        self.assertIn("without a confident client match", logs.output[0])

    def test_duplicate_equivalent_rows_with_the_same_price_use_first_row(self):
        products = [
            Product("first", "Телефоны", 42, {"model": "17 Ultra", "memorysize": "1024 ГБ", "color": "белый"}, 123990),
            Product("second", "Телефоны", 43, {"model": "17 Ultra", "memorysize": "1024 GB", "color": "белый"}, 123990),
        ]
        row = AutoloadRow("Автозагрузка", 100, {"model": "17 Ultra", "memorysize": "1 ТБ", "color": "белый"}, 123990, "123", "")
        self.assertEqual([products[0]], matching_client_products(row, products))

    def test_saved_ihub_report_links_unknown_client_sim_to_one_listing(self):
        # 13 Nov log: iHub iPhone 16 Plus R148 says "Нет в Авито" while
        # autoload R323 retains a price and says "Нет в прайсе".
        client = Product("ihub-148", "телефоны", 148, {
            "model": "iPhone 16 Plus", "memorysize": "128 ГБ", "color": "голубой",
            "simconfig": "Не знаю", "ramsize": "8 ГБ",
        }, 76990)
        row = AutoloadRow("Avito - Мобильные телефоны", 323, {
            "model": "iPhone 16 Plus", "memorysize": "128 ГБ", "color": "голубой",
            "simconfig": "SIM + eSIM", "ramsize": "8 ГБ",
        }, 78990, "8577523182", "")
        self.assertFalse(product_matches(client, row))
        self.assertEqual([client], matching_client_products(row, [client]))
        issues = Monitor(None)._find_issues([client], [row], {
            row.ad_id: AvitoItem(row.ad_id, "iPhone 16 Plus", 78990, "active", "")
        })
        self.assertEqual(1, len(issues))
        self.assertEqual(client, issues[0].product)
        self.assertEqual(("цена не дошла из клиентской таблицы в автозагрузку",), issues[0].reasons)

    def test_title_only_console_rows_ignore_sale_terms_but_keep_disc_variant(self):
        clients = [
            Product("disc", "пс", 3, {"title": "Sony PlayStation 5 Slim + Дисковод Рассрочка"}, 76990),
            Product("digital", "пс", 4, {"title": "Sony PlayStation 5 Slim Гарантия Рассрочка"}, 75990),
            Product("pro", "пс", 5, {"title": "Sony PlayStation 5 Pro Гарантия Рассрочка"}, 135990),
        ]
        titles = ["Sony PlayStation 5 Slim Дисковод", "Sony PlayStation 5 Slim", "Sony PlayStation 5 Pro"]
        for index, title in enumerate(titles):
            with self.subTest(title=title):
                row = AutoloadRow("Avito - Игровые приставки", index + 3, {
                    "title": title, "model": "PlayStation 5 Slim" if index < 2 else "PlayStation 5 Pro",
                }, [77990, 73990, 133990][index], str(index + 1), "")
                self.assertEqual([clients[index]], matching_client_products(row, clients))
        self.assertNotEqual(canonical_title(titles[0]), canonical_title(titles[1]))
        self.assertEqual("galaxys25+", canonical_title("Galaxy S25+ Рассрочка"))

    def test_saved_iphone_examples_keep_capacity_distinct_and_use_lowest_unknown_sim_price(self):
        kaluga_clients = [
            Product("sim", "Телефоны", 152, {
                "model": "iPhone 17", "simconfig": "SIM + eSIM", "memorysize": "256 ГБ", "color": "белый",
            }, 76490),
            Product("capacity", "Телефоны", 157, {
                "model": "iPhone 17", "simconfig": "Только eSIM", "memorysize": "512 ГБ", "color": "белый",
            }, 88490),
        ]
        kaluga_row = AutoloadRow("Avito - Мобильные телефоны", 383, {
            "model": "iPhone 17", "simconfig": "Только eSIM", "memorysize": "256 ГБ", "color": "белый",
        }, 74990, "383", "")
        self.assertEqual([], matching_client_products(kaluga_row, kaluga_clients))

        belgorod_clients = [
            Product("esim", "телефоны", 221, {
                "vendor": "Apple", "model": "iPhone 17 Pro", "simconfig": "Только eSIM",
                "memorysize": "512 ГБ", "color": "серебристый", "ramsize": "12 ГБ",
            }, 112900),
            Product("sim", "телефоны", 258, {
                "vendor": "Apple", "model": "iPhone 17 Pro", "simconfig": "SIM + eSIM",
                "memorysize": "512 ГБ", "color": "серебристый", "ramsize": "12 ГБ",
            }, 123900),
        ]
        belgorod_row = AutoloadRow("Avito - Мобильные телефоны", 396, {
            "vendor": "Apple", "model": "iPhone 17 Pro", "simconfig": "Не знаю",
            "memorysize": "512 ГБ", "color": "серебристый", "ramsize": "12 ГБ",
        }, 123900, "396", "")
        self.assertEqual([belgorod_clients[0]], matching_client_products(belgorod_row, belgorod_clients))
        issues = Monitor(None)._find_issues(belgorod_clients, [belgorod_row], {
            "396": AvitoItem("396", "iPhone 17 Pro", 123900, "active", "")
        })
        self.assertEqual(1, len(issues))
        self.assertEqual(("цена не дошла из клиентской таблицы в автозагрузку",), issues[0].reasons)

    def test_unknown_sim_lowest_price_requires_same_other_sku_fields(self):
        candidates = [
            Product("small", "Телефоны", 1, {"model": "Pixel 10", "memorysize": "128 ГБ", "simconfig": "SIM + eSIM"}, 40000),
            Product("large", "Телефоны", 2, {"model": "Pixel 10", "memorysize": "256 ГБ", "simconfig": "Только eSIM"}, 50000),
        ]
        row = AutoloadRow("Avito", 3, {"model": "Pixel 10", "memorysize": "256 ГБ", "simconfig": "Не знаю"}, 50000, "3", "")
        self.assertEqual([candidates[1]], matching_client_products(row, candidates))
        row = AutoloadRow("Avito", 4, {"model": "Pixel 10", "memorysize": "512 ГБ", "simconfig": "Не знаю"}, 50000, "4", "")
        self.assertEqual([], matching_client_products(row, candidates))

    def test_saved_kingstore_s25_plus_row_exists_with_blank_client_price(self):
        rows = [
            ["Vendor", "Model", "SimConfig", "Color", "MemorySize", "RamSize", "Price"],
            ["Samsung", "Galaxy S25+", "SIM + eSIM", "синий", "256 ГБ", "12 ГБ", ""],
        ]
        source = SheetSource("Телефоны", "id", "gid")
        self.assertEqual([], extract_products(source, rows))
        client = extract_products(source, rows, include_unpriced=True)
        self.assertEqual(1, len(client))
        self.assertIsNone(client[0].price)
        row = AutoloadRow("Avito - Мобильные телефоны", 472, {
            "vendor": "Samsung", "model": "Galaxy S25+", "simconfig": "SIM + eSIM",
            "color": "синий", "memorysize": "256 ГБ", "ramsize": "12 ГБ",
        }, 70990, "123", "")
        with self.assertLogs(level="INFO") as logs:
            issues = Monitor(None)._find_issues(client, [row], {"123": AvitoItem("123", "Galaxy S25+", 70990, "active", "")})
        self.assertEqual([], issues)
        self.assertTrue(any("client row but no client price" in line for line in logs.output))
        self.assertTrue(any("Телефоны:2" in line for line in logs.output))
        with self.assertLogs(level="INFO"):
            issues = Monitor(None)._find_issues(client, [row], {"123": AvitoItem("123", "Galaxy S25+", 71990, "active", "")})
        self.assertEqual(("цена не дошла из автозагрузки в Авито",), issues[0].reasons)
        self.assertEqual(client[0], issues[0].product)
        self.assertIn("Клиент: <b>цена не указана</b>", issue_example(issues[0]))

    def test_exact_blank_client_row_beats_fuzzy_priced_sim_candidate(self):
        exact_blank = Product("blank", "Телефоны", 10, {
            "model": "iPhone 17", "memorysize": "256 ГБ", "color": "белый", "simconfig": "Только eSIM"
        }, None)
        fuzzy_priced = Product("priced", "Телефоны", 11, {
            "model": "iPhone 17", "memorysize": "256 ГБ", "color": "белый", "simconfig": "Не знаю"
        }, 75990)
        row = AutoloadRow("Автозагрузка", 383, exact_blank.parameters, 74990, "123", "")
        self.assertEqual([exact_blank], matching_client_products(row, [fuzzy_priced, exact_blank]))
        with self.assertLogs(level="INFO"):
            issues = Monitor(None)._find_issues([fuzzy_priced, exact_blank], [row], {
                "123": AvitoItem("123", "iPhone 17", 74990, "active", "")
            })
        self.assertEqual([], issues)

    def test_unknown_sim_does_not_override_an_exact_variant_or_merge_two_known_variants(self):
        unknown = Product("unknown", "телефоны", 10, {"model": "Pixel 10", "memorysize": "256 ГБ", "color": "синий", "simconfig": "Не знаю"}, 73990)
        exact = Product("exact", "телефоны", 11, {"model": "Pixel 10", "memorysize": "256 ГБ", "color": "синий", "simconfig": "SIM + eSIM"}, 74990)
        row = AutoloadRow("Avito", 30, {"model": "Pixel 10", "memorysize": "256 ГБ", "color": "синий", "simconfig": "SIM + eSIM"}, 74990, "123", "")
        self.assertEqual([exact], matching_client_products(row, [unknown, exact]))
        different = AutoloadRow(row.source_name, row.row, {**row.parameters, "simconfig": "Только eSIM"}, row.price, row.ad_id, row.url)
        self.assertEqual([unknown], matching_client_products(different, [unknown, exact]))
        ambiguous = Product("unknown2", "телефоны", 12, unknown.parameters, 72990)
        self.assertEqual([], matching_client_products(different, [unknown, exact, ambiguous]))

    def test_numeric_sheet_cells_match_apps_script_display_form(self):
        self.assertEqual("400", cell([400.0], 0))

    def test_classifies_sim_without_creating_a_match(self):
        product = Product(
            "client-1", "Телефоны", 395,
            {"vendor": "HONOR", "model": "400", "memorysize": "256 ГБ", "ramsize": "12 ГБ", "color": "черный", "simconfig": ""}, 34990,
        )
        row = AutoloadRow(
            "Авито", 846,
            {"vendor": "HONOR", "model": "400", "memorysize": "256 ГБ", "ramsize": "12 ГБ", "color": "черный", "simconfig": "Только eSIM"}, 34990, "123", "",
        )
        self.assertFalse(product_matches(product, row))
        category, note = classify_unmatched_client_row(row, [product])
        self.assertEqual("different_sim", category)
        self.assertIn("SIM", note)

    def test_unmatched_note_names_the_field_that_prevents_a_match(self):
        product = Product(
            "client-1", "Телефоны (авито)", 42,
            {"model": "iPhone 17 Pro Max", "memorysize": "1024 ГБ", "color": "серебристый", "simconfig": "Только eSIM"}, 134499,
        )
        row = AutoloadRow(
            "Авито", 5,
            {"model": "iPhone 17 Pro Max", "memorysize": "1 ТБ", "color": "серебристый", "simconfig": "не знаю"},
            134499, "123", "",
        )
        note = unmatched_client_note(row, [product])
        self.assertIn("SIM: «Только eSIM» ↔ «не знаю»", note)
        self.assertNotIn("SKU совпадает", note)

    def test_unmatched_note_never_picks_between_equally_close_candidates(self):
        products = [
            Product("one", "Телефоны (авито)", 42, {"model": "iPhone 17", "memorysize": "128 ГБ", "color": "черный"}, 1),
            Product("two", "Телефоны (авито)", 43, {"model": "iPhone 17", "memorysize": "128 ГБ", "color": "белый"}, 1),
        ]
        row = AutoloadRow(
            "Авито", 5, {"model": "iPhone 17", "memorysize": "128 ГБ", "color": "красный"}, 1, "123", ""
        )
        note = unmatched_client_note(row, products)
        self.assertIn("2 одинаково близких кандидата", note)
        self.assertIn("автоматически не выбрано", note)

    def test_extracts_avito_id_from_url(self):
        rows = [
            ["Заголовок объявления Title", "Цена Price", "Ссылка на объявление"],
            ["Apple Watch SE 3", "24990", "https://www.avito.ru/gatchina/x_8479075727"],
        ]
        parsed = extract_autoload_rows(SheetSource("Авито", "id", "gid"), rows)
        self.assertEqual("8479075727", parsed[0].ad_id)
        self.assertEqual(24990, parsed[0].price)

    def test_parses_limestore_phone_title(self):
        self.assertEqual(
            {"model": "iPhone 16E", "memorysize": "128 гб", "color": "черный"},
            parse_phone_title("iPhone 16E 128Gb black"),
        )
        self.assertEqual(
            {"model": "iPhone 14 plus", "memorysize": "128 гб", "color": "голубой"},
            parse_phone_title("14 plus 128 blue"),
        )

    def test_splits_a_full_report_without_dropping_items(self):
        issues = []
        for index in range(12):
            title = "Товар %s %s" % (index, "x" * 1100)
            product = Product("product-%s" % index, "Телефоны (авито)", index + 2, {"title": title}, 100)
            autoload = AutoloadRow("Avito", index + 2, {"title": title}, 90, str(index), "")
            avito = AvitoItem(str(index), title, 90, "active", "")
            issues.append(Issue("issue-%s" % index, product, autoload, avito, ("цена не дошла из клиентской таблицы в автозагрузку",)))
        batches = issue_digests("Тест", issues, timedelta(hours=5), datetime(2026, 10, 1, tzinfo=timezone.utc))
        self.assertGreater(len(batches), 1)
        self.assertTrue(all(len(batch) <= 3900 for batch in batches))
        full_text = "\n".join(batches)
        for index in range(12):
            self.assertIn("Товар %s" % index, full_text)

    def test_compact_report_has_only_name_and_three_prices(self):
        product = Product("pixel", "Телефоны", 2, {"vendor": "Google", "model": "Pixel 11 Pro", "simconfig": "SIM + eSIM", "color": "оранжевый", "memorysize": "1 ТБ", "ramsize": "16 ГБ"}, 115990)
        row = AutoloadRow("Avito", 3, dict(product.parameters), 105490, "123", "https://www.avito.ru/example")
        issue = Issue("pixel:123", product, row, AvitoItem("123", "Pixel 11 Pro", 105490, "active", ""), ("цена не дошла из клиентской таблицы в автозагрузку",))
        message = issue_digests("9:41 Калуга", [issue], timedelta(hours=5), datetime(2026, 11, 18, tzinfo=timezone.utc))[0]
        self.assertIn("🏪 <b>9:41 Калуга</b>", message)
        self.assertIn("<b>1 позиция</b> не синхронизировалась за 5 ч 0 мин", message)
        self.assertIn("<b>Google Pixel 11 Pro SIM + eSIM оранжевый 1 ТБ 16 ГБ</b>", message)
        self.assertIn("👤 Клиент: <b>115 990 ₽</b>", message)
        self.assertNotIn("Открыть объявление", message)
        self.assertNotIn("Vendor:", message)

    def test_short_ad_title_does_not_hide_configuration(self):
        from app.monitor import issue_signature
        product = Product("16", "Телефоны", 50, {"model": "iPhone 16", "memorysize": "256 ГБ"}, 69990)
        def listing(color):
            fields = {"title": "iPhone 16, 256 ГБ\nРеклама", "vendor": "Apple",
                      "simconfig": "Не знаю", "color": color}
            row = AutoloadRow("Avito", 312, fields, 69920, "123", "")
            return Issue("avito:123", product, row, None, ("цена",))

        white = listing("белый")
        self.assertEqual(issue_example(white).splitlines()[0],
                         "<b>Apple iPhone 16 SIM не указана белый 256 ГБ</b>")
        self.assertNotEqual(issue_signature([white]), issue_signature([listing("розовый")]))

    def test_noyabrsk_unpriced_listing_is_not_a_price_mismatch(self):
        description = "Samsung Galaxy S25 Ultra, 512 ГБ\n\n✨Нoвый\n💯Оригинальный\nКод поставки: k-8677"
        product = Product("s25", "телефоны", 12, {"title": description}, None)
        row = AutoloadRow("Avito - Мобильные телефоны", 15, {"title": description}, None, "123", "")
        avito = AvitoItem("123", "Samsung Galaxy S25 Ultra, 512 ГБ", 83990, "active", "")
        self.assertEqual([], Monitor(None)._find_issues([product], [row], {"123": avito}))
        old_card = Issue("s25:123", product, row, avito, ("цена не дошла из автозагрузки в Авито",))
        card = issue_example(old_card)
        self.assertIn("Samsung Galaxy S25 Ultra, 512 ГБ", card)
        self.assertNotIn("Оригинальный", card)
        self.assertNotIn("Код поставки", card)

    def test_clean_result_stays_silent_even_at_morning_refresh(self):
        with TemporaryDirectory() as directory:
            monitor = Monitor(self.notification_config(directory))
            morning = datetime(2026, 11, 18, 6, tzinfo=timezone.utc)
            with patch("app.monitor.send_telegram") as sent:
                for day in (0, 1):
                    with patch("app.monitor.now_utc", return_value=morning + timedelta(days=day)):
                        monitor._notify([])
                sent.assert_not_called()

    def test_mentions_only_once_on_a_multipart_alert(self):
        with TemporaryDirectory() as directory:
            monitor = Monitor(self.notification_config(directory))
            with patch.dict("os.environ", {"ALERT_MENTIONS": "@first @second @third"}), patch(
                "app.monitor.send_telegram", side_effect=range(1, 100)
            ) as sent:
                monitor._notify([self.notification_issue()] * 60, force_notify=True)
                self.assertGreater(sent.call_count, 1)
                self.assertIn("@first @second @third", sent.call_args_list[0].args[1])
                for call in sent.call_args_list[1:]:
                    self.assertNotIn("@first", call.args[1])

    def test_skips_a_partial_avito_resource_without_stopping_the_project(self):
        with TemporaryDirectory() as directory:
            config = self.notification_config(directory)
            payload = {
                "resources": [
                    {"id": 1, "price": 100, "status": "active", "title": "Complete"},
                    {"id": 2, "status": "active", "title": "No price"},
                ],
                "meta": {"per_page": 25},
            }
            with patch("app.monitor.get_avito_token", return_value="token"), patch("app.monitor.avito_json", return_value=payload):
                items = fetch_active_avito_items(config)
        self.assertEqual(["1"], list(items))

    def test_rate_limit_waits_for_the_retry_window_without_a_live_request(self):
        with patch("app.monitor.http_text", side_effect=[MonitorError("HTTP 429 for Avito"), '{"resources": []}']) as request, patch("app.monitor.time.sleep") as sleep:
            payload = avito_json("https://example.test/items", {})
        self.assertEqual([], payload["resources"])
        self.assertEqual(2, request.call_count)
        sleep.assert_called_once_with(60)

    def test_rate_limit_respects_retry_after_header(self):
        with patch("app.monitor.http_text", side_effect=[MonitorError("HTTP 429 for Avito: Retry-After: 90"), '{}']) as request, patch("app.monitor.time.sleep") as sleep:
            self.assertEqual({}, avito_json("https://example.test/items", {}))
        self.assertEqual(2, request.call_count)
        sleep.assert_called_once_with(90)

    def test_temporary_avito_network_error_is_retried(self):
        with patch("app.monitor.http_text", side_effect=[MonitorError("Network error for Avito: timed out"), '{}']) as request, patch("app.monitor.time.sleep") as sleep:
            self.assertEqual({}, avito_json("https://example.test/items", {}))
        self.assertEqual(2, request.call_count)
        sleep.assert_called_once_with(1)

    def test_read_timeout_is_reported_as_a_network_error(self):
        with patch("app.monitor.urlopen", side_effect=TimeoutError("timed out")):
            with self.assertRaisesRegex(MonitorError, "Network error"):
                http_text("https://example.test/items")

    def test_unlinked_client_row_does_not_claim_the_product_is_missing(self):
        autoload = AutoloadRow(
            "Avito", 2,
            {"title": "iPhone 17 Pro Max, 1 ТБ", "color": "серебристый", "simconfig": "Только eSIM"},
            134499, "123", "",
        )
        issue = Issue(
            "missing-client", Product("autoload:123", "Автозагрузка", 2, {"title": "iPhone 17 Pro Max, 1 ТБ"}, 134499),
            autoload, AvitoItem("123", "iPhone 17 Pro Max, 1 ТБ", 134499, "active", ""),
            ("Нет соответствующей цены в клиентской таблице",),
        )
        card = issue_example(issue)
        self.assertIn("Клиент: <b>не проверена</b>", card)
        self.assertNotIn("подходящая строка не сопоставлена", card)
        self.assertNotIn("Цвет:", card)
        self.assertNotIn("SIM:", card)

    def test_renders_diagnostic_note_for_an_unmatched_client_row(self):
        autoload = AutoloadRow("Avito", 2, {"title": "iPhone", "model": "iPhone 17"}, 100, "123", "")
        issue = Issue(
            "missing-client", Product("autoload:123", "Автозагрузка", 2, {"title": "iPhone"}, 100),
            autoload, AvitoItem("123", "iPhone", 100, "active", ""),
            ("Нет соответствующей цены в клиентской таблице",),
            "Возможный кандидат: лист «Телефоны», строка 42. Отличается: SIM.",
        )
        self.assertNotIn("Возможный кандидат", issue_example(issue))

    def test_unmatched_diagnostic_does_not_claim_client_product_is_absent(self):
        row = AutoloadRow("Avito - Смарт-часы", 69, {"title": "Samsung Galaxy Watch 9 44mm Silver"}, 25990, "123", "")
        note = unmatched_client_note(row, [])
        self.assertIn("Не удалось подтвердить клиентскую строку", note)
        self.assertNotIn("в клиентской таблице не найдены", note)

    def test_unlinked_client_still_checks_autoload_price_against_avito(self):
        row = AutoloadRow("Avito - Мобильные телефоны", 777, {
            "model": "Pixel 10 Pro", "memorysize": "128 ГБ", "color": "бежевый"
        }, 79990, "123", "")
        active = {"123": AvitoItem("123", "Pixel 10 Pro", 81990, "active", "")}
        with self.assertLogs(level="WARNING"):
            issues = Monitor(None)._find_issues([], [row], active)
        self.assertEqual(1, len(issues))
        self.assertEqual(("цена не дошла из автозагрузки в Авито",), issues[0].reasons)
        self.assertIn("Автозагрузка: <b>79 990", issue_example(issues[0]))
        self.assertIn("Авито: <b>81 990", issue_example(issues[0]))
        self.assertNotIn("подходящая строка не сопоставлена", issue_example(issues[0]))

    def test_keeps_phone_title_for_a_readable_digest_without_matching_on_it(self):
        rows = [["НОВЫЙ", "Lime Store Наличка"], ["iPhone 16E 128Gb black", "57 990"]]
        product = extract_products(
            SheetSource("Телефоны", "id", "gid", "phone_cash", "НОВЫЙ", "Lime Store Наличка"), rows
        )[0]
        matching = AutoloadRow(
            "Авито", 2, {"model": "iPhone 16E", "memorysize": "128 ГБ", "color": "черный"}, 57490, "1", ""
        )
        self.assertEqual("iPhone 16E 128Gb black", product.title)
        self.assertTrue(product_matches(product, matching))

    def test_ignores_an_active_avito_listing_missing_from_autoload(self):
        issues = Monitor(None)._find_issues(
            [], [], {"123": AvitoItem("123", "iPhone 18 Pro", 290990, "active", "https://example.test/ad")}
        )
        self.assertEqual([], issues)

    def test_ignores_second_hand_autoload_row(self):
        product = Product("key", "Телефоны (авито)", 2, {"title": "Used phone"}, 100)
        used = AutoloadRow("Автозагрузка", 5, {"title": "Used phone", "condition": "Хорошее"}, 90, "123", "")
        active = {"123": AvitoItem("123", "Used phone", 90, "active", "https://example.test/ad")}
        self.assertEqual([], Monitor(None)._find_issues([product], [used], active))

    def test_ignores_client_product_with_only_an_archived_autoload_row(self):
        product = Product("key", "Клиент", 2, {"title": "Archived phone"}, 100)
        archived = AutoloadRow("Автозагрузка", 5, {"title": "Archived phone"}, 100, "123", "")
        self.assertEqual([], Monitor(None)._find_issues([product], [archived], {}))


if __name__ == "__main__":
    unittest.main()
