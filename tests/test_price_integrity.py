from __future__ import annotations

import io
import json
import logging
import os
import tempfile
import traceback
import unittest
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError, URLError

from app import bindings as b
from app import delivery
from app import monitor as m
from app.admin_bot import AdminBot
from app.main import SafeFormatter, next_start, startup_delay
from app.projects import all_project_configs, save_projects


def row(feed, number, sim, price, line=4):
    return m.AutoloadRow("Avito", line, {"id": feed, "model": "Phone", "simconfig": sim},
                         price, number, "obsolete")


def item(number, price):
    return m.AvitoItem(number, "Phone", price, "active", "current")


def issue(feed="first", number="12345", price=100):
    ad = row(feed, number, "eSIM", 90)
    client = m.Product("x", "P", 7, {"model": "Phone"}, price)
    return m.Issue("avito:" + number, client, ad, item(number, 90), ("client",),
                   match_category="exact", xml_price=90)


class PriceTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.config = m.Config("Test", (), (), (), (), "dummy", "chat", "cid", "unused",
                               self.root / "state.json", 60, timedelta(hours=5), timedelta(hours=5), 100, False)
        self.monitor = m.Monitor(self.config)
        self.now = datetime(2026, 12, 29, 8, 29, tzinfo=timezone.utc)
        self.patch(m, "now_utc", side_effect=lambda: self.now)
        self.patch(m, "urlopen", side_effect=AssertionError("network disabled"))
        self.patch(b, "build_opener", side_effect=AssertionError("network disabled"))
        self.send = self.patch(m, "send_telegram", return_value=101)
        self.edit = self.patch(m, "edit_telegram")
        self.delete = self.patch(m, "delete_telegram")
        self.active = {"12345": item("12345", 140990), "22222": item("22222", 155990)}
        self.rows = [row("first", "12345", "Только eSIM", 140990),
                     row("second", "12345", "SIM + eSIM", 155990, 5)]
        self.reverse = {"12345": {"first"}, "22222": {"second"}}
        self.forward = {"first": {"12345"}, "second": {"22222"}}
        self.xml = {"first": [{"price": "140990"}], "second": [{"price": "155990"}]}
        self.products = [m.Product(str(i), "Price", i, {k: v for k, v in r.parameters.items() if k != "id"},
                                   r.price) for i, r in enumerate(self.rows)]

    def patch(self, obj, name, **options):
        p = patch.object(obj, name, **options)
        self.addCleanup(p.stop)
        return p.start()

    def state(self):
        return m.load_state(self.config.state_path)

    def verify(self):
        result = b.verify(self.rows, self.active, self.reverse, self.forward, self.xml)
        self.monitor.verification = result
        return result

    def test_correct_pair_order_and_urls(self):
        for _ in range(2):
            v = self.verify()
            self.assertEqual(len(v.rows), 2)
            self.assertTrue(all(r.url == "current" for r in v.rows))
            self.assertEqual(self.monitor._find_issues(self.products, v.rows, self.active), [])
            self.assertEqual(v.stats["duplicate_numbers"], 1)
            self.rows.reverse()

    def test_unverified_duplicates_never_pick_a_winner(self):
        with self.assertLogs(level="WARNING"):
            self.assertEqual(self.monitor._find_issues(self.products, self.rows, self.active), [])

    def test_blank_and_old_ids_recovered(self):
        self.rows = [replace(self.rows[0], ad_id=None), replace(self.rows[1], ad_id="88888")]
        v = self.verify()
        self.assertEqual([r.ad_id for r in v.rows], ["12345", "22222"])
        self.assertEqual((v.stats["stale_number"], v.stats["blank_number"]), (1, 1))

    def test_real_alert_in_correct_variant(self):
        self.active["22222"] = item("22222", 150000)
        v = self.verify()
        result, = self.monitor._find_issues(self.products, v.rows, self.active)
        self.assertEqual((result.avito.item_id, result.xml_price, result.autoload.row), ("22222", 155990, 5))
        text = m.issue_example(result)
        for part in ("№22222", "Id second", "XML", "SIM + eSIM", "150 000"):
            self.assertIn(part, text)

    def test_conflicting_maps_and_duplicate_ids(self):
        self.forward["second"].add("12345")
        self.assertIn("22222", self.verify().uncertain)
        self.rows.append(replace(self.rows[0], row=12))
        self.assertFalse(self.verify().rows)

    def test_duplicate_xml_or_wrong_sim_is_held(self):
        self.xml["first"] *= 2
        self.xml["second"][0]["simconfig"] = "Только eSIM"
        v = self.verify()
        self.assertFalse(v.rows)
        self.assertEqual((v.stats["variant_conflict"], v.stats["duplicate_xml"]), (1, 1))

    def test_xml_and_missing_client(self):
        self.xml["first"][0]["price"] = "143000"
        v = self.verify()
        with self.assertLogs(level="WARNING"):
            x, = self.monitor._find_issues([], v.rows, self.active)
        self.assertIsNone(x.product.price)
        self.assertEqual(x.xml_price, 143000)
        self.assertIn("не проверена", m.issue_example(x))

    def test_ambiguous_prices_are_not_a_client_quote(self):
        v = self.verify()
        self.products.append(replace(self.products[0], price=123))
        self.assertFalse(self.monitor._find_issues(self.products, v.rows, self.active))
        self.assertIn("12345", v.missing_client)

    def test_no_price_guessing(self):
        for bad in ("-500", "0", "999 - 1200", True, float("inf"), "100 руб 10"):
            self.assertIsNone(m.parse_price(bad))
        for valid in ("155\u00a0990 ₽", "155 990,00", "155\u202f990", 155990.0):
            self.assertEqual(m.parse_price(valid), 155990)
        self.assertFalse(m.is_price_header("OldPrice"))
        self.assertTrue(m.is_price_header("Цена Price"))

    def test_xml_values_and_size_of_batch(self):
        docs = b.read_xml(b"<Ads><Ad><Id>A</Id><Price>55</Price></Ad></Ads>")
        self.assertEqual(docs["A"][0]["price"], "55")
        self.assertRaises(m.MonitorError, b.read_xml, b"<!DOCTYPE Ads><Ads/>")
        with patch.object(b, "avito_json", return_value={"items": [{"avito_id": 1, "ad_id": "A"}]}) as api, \
             patch.object(b.time, "sleep"):
            self.assertEqual(b.resolve_batch({}, [str(i) for i in range(101)], True), {"1": {"A"}})
            self.assertEqual(api.call_count, 2)
        with patch.object(b, "avito_json", return_value={}):
            self.assertRaises(m.MonitorError, b.resolve_batch, {}, ["1"], True)

    def test_monitor_uses_read_only_mapping_api(self):
        def read(url, headers):
            self.assertTrue(url.startswith(m.AVITO_API))
            if url.endswith("/accounts/self"):
                return {"id": 22}
            if "items/ad_ids?" in url or "items/avito_ids?" in url:
                return {"items": [{"avito_id": int(n), "ad_id": next(iter(keys))} for n, keys in self.reverse.items()]}
            if url.endswith("/reports"):
                return {"reports": []}
            self.fail("unexpected call")
        with patch.object(b, "avito_json", side_effect=read), patch.object(b, "get_avito_token", return_value="x"), \
             patch.object(b, "published_feed", return_value=(self.xml, "https")), \
             patch.object(b, "fetch_active_avito_items", return_value=self.active), \
             patch.object(m, "fetch_script_price_products", return_value=self.products), \
             patch.object(m, "fetch_avito_autoload_rows", return_value=self.rows):
            self.monitor.config = replace(self.config, client_spreadsheet_ids=("a",), autoload_spreadsheet_ids=("b",))
            self.assertEqual(self.monitor.run_once().issues, 0)
            self.assertEqual(self.state()["__monitor__"]["coverage"]["verified"], 2)

    def test_timer_survives_unknown_and_pauses(self):
        self.monitor._notify([issue()])
        self.now += timedelta(hours=2)
        v = self.verify()
        v.uncertain.add("12345")
        self.assertEqual(self.monitor._notify([]), (0, 0))
        self.assertIn("paused_at", self.state()["avito:12345"])
        self.now += timedelta(hours=10)
        v.uncertain.clear()
        self.monitor._notify([issue()])
        self.send.assert_not_called()
        self.now += timedelta(hours=3)
        self.monitor._notify([issue()])
        self.send.assert_called_once()

    def test_new_id_resets_but_new_row_does_not(self):
        self.monitor._notify([issue()])
        self.now += timedelta(hours=4)
        changed = replace(issue(), autoload=replace(issue().autoload, row=342))
        self.monitor._notify([changed])
        self.assertNotEqual(self.state()["avito:12345"]["first_seen"], self.now.isoformat())
        self.now += timedelta(hours=2)
        self.monitor._notify([issue("new")])
        self.assertEqual(self.state()["avito:12345"]["first_seen"], self.now.isoformat())
        self.send.assert_not_called()

    def test_incomplete_page_does_not_clear_timer(self):
        self.monitor._notify([issue()])
        v = self.verify()
        v.active.discard("12345")
        v.stats["incomplete"] = 1
        for _ in range(3):
            self.monitor._notify([])
        self.assertIn("avito:12345", self.state())
        v.stats["incomplete"] = 0
        self.monitor._notify([])
        self.assertIn("avito:12345", self.state())
        self.monitor._notify([])
        self.assertNotIn("avito:12345", self.state())

    def test_delivery_recovers_second_part(self):
        self.send.side_effect = [101, m.RequestError(), 102]
        items = [issue("a" + str(i), str(i + 10000)) for i in range(20)]
        with patch.object(m, "issue_digests", return_value=["part1", "part2"]):
            self.assertRaises(m.RequestError, self.monitor._notify, items, True)
        s = self.state()
        self.assertEqual(s["__monitor__"]["outbox"]["parts"], [[101, "part1"]])
        self.assertEqual(s[items[0].key]["notified"], "false")
        self.now += timedelta(minutes=3)
        delivery.retry(self.config)
        self.assertEqual([c.args[1] for c in self.send.call_args_list], ["part1", "part2", "part2"])
        self.assertEqual(m.report_message_ids(self.state()["__monitor__"]), [101, 102])
        self.assertEqual(self.state()[items[0].key]["notified"], "true")

    def test_edit_network_error_does_not_send_duplicate(self):
        self.monitor._notify([issue()], True)
        self.edit.side_effect = m.RequestError()
        self.assertRaises(m.RequestError, self.monitor._notify, [issue(price=123)])
        self.send.assert_called_once()
        self.delete.assert_not_called()

    def test_failed_delete_persists(self):
        self.monitor._notify([issue()], True)
        self.delete.side_effect = [m.RequestError(), None]
        self.monitor._notify([])
        self.assertEqual(self.state()["__monitor__"]["pending_delete"], [101])
        self.now += timedelta(minutes=3)
        delivery.retry(self.config)
        self.assertNotIn("pending_delete", self.state()["__monitor__"])

    def test_dry_run_never_writes_or_replays(self):
        dry = replace(self.config, dry_run=True)
        self.assertEqual(m.Monitor(dry)._notify([issue()], True), (0, 0))
        self.assertEqual(m.replay_saved_report(dry), 0)
        with patch.dict(os.environ, {"TELEGRAM_ADMIN_USER_IDS": "123"}):
            self.assertFalse(AdminBot(dry).enabled)
        self.assertFalse(list(self.root.iterdir()))
        self.send.assert_not_called()

    def test_redaction_even_in_traceback(self):
        private = "private_example_material"
        error = URLError(private)
        with patch.object(m, "urlopen", side_effect=error):
            try:
                m.http_text("https://example.invalid/" + private)
            except m.MonitorError:
                self.assertNotIn(private, traceback.format_exc())
            else:
                self.fail("network failure ignored")
        record = logging.LogRecord("test", 40, "", 1, "https://example.invalid/" + private, (), None)
        self.assertNotIn(private, SafeFormatter().format(record))

    def test_rate_limit_and_idempotent_edit(self):
        body = io.BytesIO(b'{"parameters":{"retry_after":33}}')
        error = HTTPError("https://api.telegram.org/hidden", 429, "private", {}, body)
        with patch.object(m, "urlopen", side_effect=error):
            with self.assertRaises(m.RequestError) as e:
                m.http_text("https://api.telegram.org/hidden")
        self.assertEqual(e.exception.retry_after, 33)
        with patch.object(m.time, "sleep") as sleep, patch.object(m, "_telegram_next", 0), \
             patch.object(m, "http_text", side_effect=[e.exception, m.RequestError(400, 0, "unchanged")]):
            self.assertTrue(m.telegram_request(self.config, "editMessageText", {}))
            sleep.assert_any_call(33)

    def test_bad_registry_entry_does_not_disable_neighbors(self):
        save_projects(self.config, [{}, dict(name="Good", client_spreadsheet_id="c", autoload_spreadsheet_id="a",
                                             avito_client_id="av", avito_client_secret="unused")])
        self.assertEqual(len(all_project_configs(self.config)), 2)

    def test_config_and_schedule(self):
        path = self.root / "config.json"
        path.write_text(json.dumps({"client_spreadsheet_id": "a", "autoload_spreadsheet_id": "b"}))
        with patch.dict(os.environ, {"MONITOR_CONFIG_PATH": str(path), "TELEGRAM_BOT_TOKEN": "dummy",
                                     "TELEGRAM_CHAT_ID": "x", "AVITO_CLIENT_ID": "y", "AVITO_CLIENT_SECRET": "z"}):
            self.assertEqual(m.Config.from_environment().client_spreadsheet_ids, ("a",))
        self.assertEqual(next_start(100, 1600, 3600), 3700)
        self.assertEqual(next_start(100, 3900, 3600), 3900)
        self.monitor._notify([])
        with patch("app.main.now_utc", return_value=self.now + timedelta(minutes=22)):
            self.assertEqual(startup_delay(self.config), 38 * 60)

    def test_corrected_legacy_collision_cannot_inherit_timer(self):
        old = (self.now - timedelta(days=1)).isoformat()
        m.save_state(self.config.state_path, {"avito:12345": {"first_seen": old, "notified": "true"}})
        self.verify()
        self.monitor._notify([issue()])
        self.assertEqual(self.state()["avito:12345"]["first_seen"], self.now.isoformat())
        self.send.assert_not_called()

    def test_superseded_partial_delivery_is_cleaned(self):
        self.send.side_effect = [101, m.RequestError()]
        with patch.object(m, "issue_digests", return_value=["a", "b"]):
            self.assertRaises(m.RequestError, self.monitor._notify, [issue()], True)
        self.monitor._notify([])
        self.delete.assert_called_once_with(self.config, 101)
        self.assertNotIn("outbox", self.state()["__monitor__"])

    def test_persistent_drop_does_not_count_as_price_fix(self):
        v = self.verify()
        v.stats["active"] = 200
        self.monitor._notify([issue()])
        v.active = {"22222"}
        v.stats["active"] = 1
        for _ in range(3):
            self.assertEqual(self.monitor._notify([])[1], 0)
        self.assertIn("avito:12345", self.state())
        self.assertEqual(self.state()["__monitor__"]["before_drop"], 200)
        self.send.assert_called_once()

    def test_active_api_shape_cannot_silently_clear_state(self):
        with patch.object(m, "avito_json", return_value={"meta": {"per_page": 100}}):
            self.assertRaises(m.MonitorError, m.fetch_active_avito_items, self.config, {"test": "test"})

    def test_price_index_preserves_order_and_model_aliases(self):
        products = self.products + [
            m.Product("other", "Other", 6, {"title": "Product Гарантия"}, 123),
            m.Product("other2", "Other", 7, {"model": "Galaxy S26+", "vendor": "Samsung"}, 70),
        ]
        lookup = m.product_index(products)
        for ad in self.rows + [
                replace(self.rows[0], parameters={"title": "Product"}),
                replace(self.rows[0], parameters={"model": "Samsung Galaxy S26 Plus", "vendor": "Samsung"})]:
            self.assertEqual(m.matching_client_products(ad, products), m.matching_client_products(ad, lookup(ad)))


if __name__ == "__main__":
    unittest.main()
