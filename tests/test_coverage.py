import io
import unittest
import zipfile
from dataclasses import replace

from app import bindings as b
from app import monitor as m


class CoverageTests(unittest.TestCase):
    def setUp(self):
        self.number = "9876543210"
        self.key = "ios_2512_3"
        self.title = "Phone 17, 512 ГБ"
        self.item = m.AvitoItem(self.number, self.title + ", eSIM", 68000, "active", "")
        self.fields = {"model": "Phone 17", "title": self.title, "memorysize": "512 ГБ",
                       "simconfig": "Только eSIM", "id": ""}
        self.row = m.AutoloadRow("Avito", 3, self.fields, 74000, self.number, "", True)

    def verify(self, rows, docs=(), item=None):
        return b.verify(rows, {self.number: item or self.item}, {self.number: {self.key}},
                        {self.key: {self.number}}, {self.key: docs} if docs else {})

    def test_hyperlinks_are_not_values_outside_the_listing_column(self):
        payload = io.BytesIO()
        with zipfile.ZipFile(payload, "w") as archive:
            archive.writestr("xl/workbook.xml", f'<workbook xmlns="{m.XLSX_MAIN_NS}" '
                             f'xmlns:r="{m.XLSX_REL_NS}"><sheets><sheet name="Avito" r:id="w"/></sheets></workbook>')
            archive.writestr("xl/_rels/workbook.xml.rels", f'<Relationships xmlns="{m.XLSX_PACKAGE_REL_NS}">'
                             '<Relationship Id="w" Target="worksheets/s.xml"/></Relationships>')
            archive.writestr("xl/worksheets/s.xml", f'''<worksheet xmlns="{m.XLSX_MAIN_NS}">
                <sheetData>
                <row r="1"><c r="C1"><v>Номер объявления</v></c><c r="D1"><v>Ссылка на обьявление</v></c></row>
                <row r="2"><c r="A2"><v>Id</v></c><c r="B2"><v>Price</v></c></row>
                <row r="3"><c r="A3"><v>product</v></c><c r="B3"><v>900</v></c>
                <c r="C3"><v>9.876543210E9</v></c><c r="D3"><v>Открыть</v></c></row>
                </sheetData><hyperlinks>
                <hyperlink ref="A2" location="https://example.org/doc"/>
                <hyperlink ref="A3" location="https://example.org/product"/>
                <hyperlink ref="B3" location="https://example.org/price"/>
                <hyperlink ref="D3" location="https://example.org/item_{self.number}"/>
                </hyperlinks></worksheet>''')
        (_, values), = m.parse_xlsx_workbook(payload.getvalue())
        row, = m.extract_autoload_rows(m.SheetSource("Avito", "", ""), values)
        self.assertEqual((row.parameters["id"], row.price, row.ad_id), ("product", 900, self.number))
        self.assertTrue(row.references_agree)
        values[2][2] = "1234567890"
        self.assertFalse(m.extract_autoload_rows(m.SheetSource("Avito", "", ""), values)[0].references_agree)

    def test_retained_price_is_observed_separately_and_timer_held(self):
        review = self.verify([self.row])
        self.assertEqual(review.rows, [])
        self.assertEqual(review.uncertain, {self.number})
        monitor = m.Monitor(None)
        monitor.verification = review
        self.assertEqual(monitor._find_issues([], [], {self.number: self.item}), [])
        record = review.observations[self.number]
        self.assertTrue(record["differs"])
        self.assertEqual(record["retained_price"], 74000)
        self.assertIsNone(record["client_candidate"])
        self.assertEqual(record["reason"], "removed_feed_row")

    def test_no_recovery_from_copied_links_or_conflicts(self):
        for rows in ([replace(self.row, row=4)], [replace(self.row, references_agree=False)],
                     [self.row, self.row], [replace(self.row, parameters=dict(self.fields, id="other"))],
                     [replace(self.row, parameters=dict(self.fields, simconfig="SIM + eSIM"))]):
            self.assertFalse(self.verify(rows).retained)
        self.assertFalse(self.verify([self.row], [{"price": "74000"}]).retained)
        self.assertFalse(self.verify([self.row], item=replace(self.item, title="Other 17, 512 ГБ, eSIM")).retained)

    def test_duplicate_id_resolved_by_capacity_not_price(self):
        fields = dict(self.fields, id=self.key)
        second = dict(fields, title="Phone 17, 1024 ГБ", memorysize="1024 ГБ")
        rows = [replace(self.row, parameters=fields), replace(self.row, parameters=second, row=4, price=68000)]
        docs = [dict(second, price="68000"), dict(fields, price="75000")]
        item = replace(self.item, title=self.title)
        result = self.verify(rows, docs, item)
        self.assertEqual(result.rows[0].row, 3)
        self.assertEqual(result.prices[self.number], 75000)
        self.assertEqual(result.recovered[self.number], "memory_variant")
        for bad in ([docs[1], docs[1]], [docs[1]], [dict(docs[0], title=self.title), docs[1]],
                    [docs[0], dict(docs[1], simconfig="2 SIM")]):
            self.assertFalse(self.verify(rows, bad, item).rows)
        self.assertFalse(self.verify(rows, docs, replace(item, title="Phone 17")).rows)

    def test_price_tracking_does_not_invent_feed_or_cross_identity(self):
        def observe(item, previous, stamp):
            review = b.verify([], {item.item_id: item}, {}, {}, {})
            self.assertFalse(review.rows)
            return review.track(previous, stamp)
        first = observe(self.item, {}, "a")
        second = observe(replace(self.item, price=900), first, "b")
        third = observe(replace(self.item, price=900), second, "c")[self.number]
        self.assertEqual((third["since"], third["changed_at"], third["previous_price"]), ("a", "b", 68000))
        self.assertNotIn("previous_price", observe(replace(self.item, title="New"), second, "d")[self.number])

    def test_title_units_do_not_hide_storage_or_cellular(self):
        row = replace(self.row, parameters={"title": "Tablet 13 M4 (2026), 1 ТБ Wi-Fi Blue"})
        products = [m.Product(str(i), "Price", i, {"title": "Tablet 13 M4 2026 " + spec}, 500)
                    for i, spec in enumerate(("1024GB Wi-Fi Blue", "1Tb Wi-Fi+Cellular Blue",
                                              "512 GB Wi-Fi Blue", "1 ТБ Wi-Fi Gray"))]
        self.assertEqual(m.matching_client_products(row, m.product_index(products)(row)), products[:1])
        self.assertFalse(m.product_matches(products[0], row))

    def test_missing_client_details_distinguish_blank_from_absent(self):
        row = replace(self.row, parameters=dict(self.fields, id=self.key))
        for products, expected in (([], "unmatched"), ([m.Product("a", "Price", 2, {"model": "Phone 17"}, None)],
                                                         "empty_price")):
            monitor = m.Monitor(None)
            review = monitor.verification = self.verify([row], [{"price": "74000"}])
            monitor._find_issues(products, review.rows, {self.number: self.item})
            self.assertEqual(review.client_gaps[self.number]["reason"], expected)
            self.assertEqual(review.stats["no_client_price"], 1)

    def test_bad_technical_id_is_not_overridden_by_a_friendly_link(self):
        for raw in ("oops", "9.876543211E9"):
            row = replace(self.row, parameters=dict(self.fields, id=self.key, avitoid=raw))
            self.assertIn("technical_conflict", self.verify([row], [{"price": "74000"}]).gaps)

    def test_unlabelled_candidates_are_never_client_prices(self):
        from unittest.mock import patch
        from app.price_evidence import client_gap, shifted_notebooks
        values = [["Title", "Price", "", "MacBook Air 13 M5 2026 16/1Tb Silver", "115000"],
                  ["", "", "", "MacBook Air 13 M5 2026 16/512Gb Silver", "99000"]]
        shifted = {}
        with patch.object(m, "http_bytes", return_value=b""), patch.object(
                m, "parse_xlsx_workbook", return_value=[("Mac", values)]):
            products = m.fetch_script_price_products("x", True, shifted)
        self.assertEqual(products, [])
        row = replace(self.row, parameters={"title": "MacBook Air 13 (2026, M5) 16/1024 Silver 10C 10G"})
        self.assertEqual(client_gap(row, [], shifted)["candidates"][0]["unconfirmed_price"], 115000)
        values[1][0] = "Existing product"
        self.assertFalse(shifted_notebooks("Mac", values))

    def test_missing_reason_belongs_to_correct_price_block(self):
        values = [["Model", "Price", "Причина без цены"] * 2, ["A", "", "Нет цвета", "B", "", "Нет памяти"]]
        first, second = m.extract_products(m.SheetSource("Price", "", ""), values, True)
        self.assertEqual((first.missing_price_reason, second.missing_price_reason), ("Нет цвета", "Нет памяти"))
        self.assertEqual(second.parameters, {"model": "B"})
