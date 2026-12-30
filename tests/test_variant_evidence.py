import os
import unittest
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import patch

from app import admin_bot, bindings, gaps
from app import monitor as m
from app.price_evidence import shifted_notebooks


def client(line, price, **fields):
    return m.Product(str(line), "Прайс", line, fields, price)


def ad(line, price, **fields):
    return m.AutoloadRow("Выгрузка", line, dict(fields, id="unit-%s" % line),
                         price, str(1000000 + line), "")


class VariantTests(unittest.TestCase):
    def compare(self, rows, products, sources=None, shifted=None, values=None):
        bot = m.Monitor(None)
        bot.shifted = shifted or {}
        review = bot.verification = bindings.Verification()
        active = {r.ad_id: m.AvitoItem(r.ad_id, "Short title", (values or {}).get(r.ad_id, r.price),
                                     "active", "") for r in rows}
        review.prices = {r.ad_id: r.price for r in rows}
        return review, bot._find_issues(products, rows, active, source_rows=sources)

    def setUp(self):
        self.mac = ad(5, 80000, category="Ноутбуки", vendor="Apple", model="MacBook Pro 14 (2023)",
                      title="MacBook Pro 14 M3 8/1024 Space Grey", color="серый", ramsize="8", condition="Новое")
        self.price = client(11, 79000, model="MacBook Pro 14 (2023)", ramsize="8 ГБ", color="серый",
                            memorysize="1 ТБ", condition="Новое", casecondition="", screencondition="",
                            akb="", devicehistory="", simconfig="")
        self.phone = ad(1, 15000, vendor="Brand", model="Note 17", memorysize="128 ГБ",
                        title="Brand Note 17 5G, 128 ГБ", color="синий", ramsize="6 ГБ")

    def test_notebook_units_mixed_template_and_reordered_candidates(self):
        other = replace(self.price, row=9, price=80000, parameters=dict(self.price.parameters, memorysize="512 ГБ"))
        for products in [[other, self.price], [self.price, other]]:
            check, (issue,) = self.compare([self.mac], products)
            self.assertEqual(issue.product, self.price)
            self.assertEqual(issue.match_category, "notebook_title")
            self.assertIn("8/1024", m.issue_example(issue))
            self.assertFalse(check.client_gaps)

    def test_notebook_rejects_conflicting_storage_ram_cpu_finish_or_condition(self):
        for bad in [dict(ssdsize="512"), dict(memorysize="2 ТБ"), dict(ramsize="16"),
                    dict(color="белый"), dict(condition="Б/у"), dict(processor="Apple M3 Pro"),
                    dict(title="MacBook Pro 14 M3 8/1024 Space Grey 2/512")]:
            row = replace(self.mac, parameters=dict(self.mac.parameters, **bad))
            self.assertFalse(self.compare([row], [self.price])[1], bad)
        other = replace(self.mac, row=7, parameters=dict(self.mac.parameters,
                                                        title="MacBook Pro 14 M3 Max 8/1024 Space Grey"))
        self.assertFalse(self.compare([self.mac], [self.price], [other, self.mac])[1])
        self.assertFalse(self.compare([self.mac], [self.price, replace(self.price, price=60000)])[1])

    def test_explicit_network_in_feed_title_and_client_model(self):
        p = client(17, 15000, model="Note 17", memorysize="128 ГБ", color="синий", ramsize="6 ГБ")
        fast = replace(p, row=18, price=17000, parameters=dict(p.parameters, model="Note 17 5G"))
        _, (issue,) = self.compare([self.phone], [p, fast])
        self.assertEqual(issue.product, fast)
        self.assertIn("5G", m.issue_title(issue))
        self.assertEqual(issue.match_category, "network_title")
        other = replace(fast, parameters=dict(fast.parameters, color="красный"))
        review, issues = self.compare([self.phone], [p, other])
        self.assertFalse(issues)
        self.assertIn(self.phone.ad_id, review.missing_client)
        plain = replace(self.phone, parameters=dict(self.phone.parameters, title="Brand Note 17, 128 ГБ"))
        self.assertFalse(self.compare([plain], [fast])[1])

    def test_ambiguous_sim_never_uses_cheapest_duplicate_of_same_sim(self):
        row = replace(self.phone, parameters=dict(self.phone.parameters, simconfig="Не знаю"))
        p = client(10, 500, model="Note 17", simconfig="Только eSIM")
        self.assertFalse(m.matching_client_products(row, [p, replace(p, price=400)]))
        other = replace(p, price=400, parameters=dict(p.parameters, simconfig="2 SIM"))
        self.assertEqual([other], m.matching_client_products(row, [p, other]))

    def test_duplicate_rows_are_diagnostic_only_even_when_surrounded_by_matches(self):
        names = ["A", "B", "C", "Standard", "Advanced", "Standard", "Advanced", "D", "E", "F"]
        rows = [ad(i + 90, 15000, title=t) for i, t in enumerate(names)]
        products = [client(i + 1, 9000 + i, title=t) for i, t in enumerate(names)]
        focus = rows[5]
        for group in (products, list(reversed(products))):
            check, issues = self.compare([focus], group, rows)
            self.assertFalse(issues)
            gap = check.client_gaps[focus.ad_id]
            self.assertEqual(gap["aligned_row"], ["Прайс", 6, 9005])
            self.assertEqual(gap["reference_delta"], -5995)
            self.assertEqual(len(gap["options"]), 2)
        for incomplete in (rows[1:], rows[:-1], rows[:4] + rows[5:], rows + [rows[4]]):
            check, _ = self.compare([focus], products, incomplete)
            self.assertNotIn("aligned_row", check.client_gaps[focus.ad_id])
        check, (issue,) = self.compare([focus], products, rows, values={focus.ad_id: 18000})
        self.assertIsNone(issue.product.price)
        self.assertNotIn("Прайс 4", m.issue_example(issue))

    def test_unlabelled_price_does_not_trigger_alert_or_bridge_chip_variants(self):
        row = ad(7, 120000, title="MacBook Air 13 (2026, M5) 16/512 Silver 10C 8G")
        shifted = shifted_notebooks("Mac", [["Title", "Price", "", "MacBook Air 13 M5 2026 16/512Gb Silver", "115000"]])
        check, issues = self.compare([row], [], shifted=shifted)
        self.assertFalse(issues)
        self.assertEqual(check.client_gaps[row.ad_id]["reference_delta"], -5000)
        second = replace(row, row=8, parameters=dict(row.parameters, title=row.title.replace("8G", "10G")))
        check, _ = self.compare([row], [], [row, second], shifted)
        self.assertNotIn("reference_delta", check.client_gaps[row.ad_id])

    def test_diagnostics_do_not_bridge_capacity_ram_or_condition(self):
        for cause, overrides in [("storage_missing", dict(memorysize="256 ГБ")),
                                 ("ram_missing", dict(ramsize="8 ГБ")),
                                 ("condition_conflict", dict(condition="Б/у"))]:
            fields = dict(model="Note 17", memorysize="128 ГБ", color="синий", ramsize="6 ГБ")
            row = ad(8, 20000, **fields, condition="Новое")
            check, issues = self.compare([row], [client(4, 10000, **dict(fields, **overrides))])
            self.assertFalse(issues)
            self.assertEqual(check.client_gaps[row.ad_id]["detail"], cause)

    def test_admin_pages_use_saved_state_only_and_escape_markup(self):
        from pathlib import Path
        cfg = SimpleNamespace(project_name="One & Two", state_path=Path("data/state"))
        meta = {"last_checked_at": "2026-12-30T09:00:00+00:00", "missing_client_details": {
            str(10000+i): {"title": "Phone <test>", "reason": "empty_price", "row": i,
                           "source_reasons": ["https://example.org/private"]} for i in range(5)}}
        with patch.object(gaps, "load_state", return_value={"__monitor__": meta}), \
                patch.object(m, "urlopen", side_effect=AssertionError):
            text, keyboard = gaps.page([cfg], "gaps")
            self.assertIn("5", text)
            text, keyboard = gaps.page([cfg], keyboard["inline_keyboard"][0][0]["callback_data"])
            self.assertIn("12:00 МСК", text)
            self.assertIn("Phone &lt;test&gt;", text)
            self.assertNotIn("example.org", text)
            self.assertNotIn("10004", text)
            text, _ = gaps.page([cfg], keyboard["inline_keyboard"][0][0]["callback_data"])
            self.assertIn("10004", text)
            with patch.dict(os.environ, TELEGRAM_ADMIN_USER_IDS="7"):
                bot = admin_bot.AdminBot(cfg)
            with patch.object(bot, "_send") as send, patch.object(admin_bot, "all_project_configs", return_value=[cfg]):
                for uid, kind in [(8, "private"), (7, "group"), (7, "private")]:
                    bot._handle_callback({"from": {"id": uid}, "message": {"chat": {"id": 7, "type": kind}},
                                          "data": "gaps"}, {})
                send.assert_called_once()

    def test_used_template_requires_condition_battery_and_all_material_fields(self):
        fields = dict(model="Phone", memorysize="128 ГБ", ramsize="6 ГБ", simconfig="SIM + eSIM",
                      color="зелёный", akb="79", condition="Б/у", devicehistory="Активированный")
        row = ad(5, 80000, **fields)
        person = client(8, 82000, **fields, screencondition="", casecondition="")
        _, (issue,) = self.compare([row], [person])
        self.assertEqual(issue.match_category, "battery_match")
        for override in (dict(akb="77"), dict(condition="Новое"), dict(casecondition="Царапины"),
                         dict(screencondition="Трещина"), dict(color="белый")):
            other = replace(person, parameters=dict(person.parameters, **override))
            review, issues = self.compare([row], [other])
            self.assertFalse(issues)
            self.assertIn(row.ad_id, review.missing_client)
            if "casecondition" in override:
                self.assertIn("Царапины", gaps.explain(review.client_gaps[row.ad_id]))
        self.assertFalse(self.compare([row], [person, replace(person, row=9, price=80000)])[1])

    def test_laptop_without_secondary_hdd_and_mixed_condition_template(self):
        row = replace(self.mac, parameters=dict(self.mac.parameters, hddsize="Нет", ssdsize="1 ТБ"))
        self.assertEqual(self.compare([row], [self.price])[1][0].match_category, "notebook_title")
        other = replace(self.price, parameters=dict(self.price.parameters, casecondition="Есть следы"))
        review, issues = self.compare([row], [other])
        self.assertFalse(issues)
        gap = review.client_gaps[row.ad_id]
        self.assertEqual(gap["nearby_rows"][0]["row"], 11)
        self.assertIn("Есть следы", gaps.explain(gap))
        self.assertNotIn("other_titles", gap)

    def test_samsung_model_requires_title_brand_unique_sku_and_known_attributes(self):
        fields = dict(memorysize="256 ГБ", ramsize="12 ГБ", color="серый", condition="Б/у",
                      casecondition="Царапины", screencondition="Без дефектов", devicehistory="Активированный")
        row = ad(5, 51000, model="Galaxy S24 Ultra", vendor="Samsung", category="Телефоны",
                 title="Samsung S24 Ultra", simconfig="Не знаю", **fields)
        item = client(8, 51990, model="Samsung S24 Ultra", simconfig="SIM + eSIM", **fields)
        check, (issue,) = self.compare([row], [item])
        self.assertIn("проверить SIM", m.issue_example(issue))
        self.assertEqual(check.variant_matches[row.ad_id]["method"], "galaxy_unknown_sim")
        for overrides in (dict(model="Galaxy S24+"), dict(title="Samsung S24"), dict(vendor="Google"),
                          dict(ramsize="8 ГБ"), dict(color="желтый"), dict(casecondition="Без дефектов"),
                          dict(simconfig="2 SIM"), dict(akb="77")):
            other = replace(row, parameters=dict(row.parameters, **overrides))
            self.assertFalse(self.compare([other], [item])[1], overrides)
        for override in (dict(simconfig="2 SIM"), dict(model="Samsung Galaxy S24 Ultra"), {}):
            other = replace(item, row=9, price=49990, parameters=dict(item.parameters, **override))
            self.assertFalse(self.compare([row], [item, other])[1])

    def test_blank_case_only_yields_reference_price(self):
        fields = dict(model="iPhone 14", ramsize="6 ГБ", memorysize="128 ГБ", akb="74",
                      condition="Б/у", color="синий", simconfig="2 SIM", screencondition="Без дефектов",
                      devicehistory="Активированный")
        row = ad(1, 20000, casecondition="Без дефектов", **fields)
        item = client(2, 21000, casecondition="", **fields)
        check, issues = self.compare([row], [item])
        self.assertFalse(issues)
        gap = check.client_gaps[row.ad_id]
        self.assertEqual(gap["reference_delta"], 1000)
        self.assertIn("корпуса", gaps.explain(gap))
        for changes in (dict(screencondition="Царапины"), dict(akb=""), dict(color="черный"),
                        dict(akb="75"), dict(casecondition="Царапины")):
            other = replace(item, parameters=dict(item.parameters, **changes))
            check, issues = self.compare([row], [other])
            self.assertFalse(issues)
            self.assertNotIn("reference_delta", check.client_gaps[row.ad_id])
        check, _ = self.compare([row], [item, item])
        self.assertNotIn("reference_delta", check.client_gaps[row.ad_id])

    def test_missing_macbook_model_does_not_suggest_another_generation(self):
        check, issues = self.compare([self.mac], [client(3, 150000, title="MacBook Pro 14 M5")])
        self.assertFalse(issues)
        gap = check.client_gaps[self.mac.ad_id]
        self.assertEqual(gap["detail"], "notebook_model_missing")
        self.assertIn("(2023)", gaps.explain(gap))
        self.assertNotIn("M5", gaps.explain(gap))
