from __future__ import annotations

import csv
from collections import defaultdict
import fcntl
import hashlib
import html
import io
import json
import logging
import math
from http.client import HTTPException
import os
import re
import tempfile
import time
import threading
import unicodedata
import zipfile
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence, Tuple
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen


GOOGLE_EXPORT = "https://docs.google.com/spreadsheets/d/{sheet_id}/gviz/tq?gid={gid}&tqx=out:csv"
GOOGLE_XLSX_EXPORT = "https://docs.google.com/spreadsheets/d/{sheet_id}/export?format=xlsx"
AVITO_API = "https://api.avito.ru"
UTC = timezone.utc
XLSX_MAIN_NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
XLSX_REL_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
XLSX_PACKAGE_REL_NS = "http://schemas.openxmlformats.org/package/2006/relationships"


class MonitorError(RuntimeError):
    pass


@dataclass(frozen=True)
class SheetSource:
    name: str
    spreadsheet_id: str
    gid: str
    kind: str = "strict_price"
    title_column: str = ""
    price_column: str = ""


@dataclass(frozen=True)
class Config:
    project_name: str
    client_sources: Tuple[SheetSource, ...]
    client_spreadsheet_ids: Tuple[str, ...]
    autoload_sources: Tuple[SheetSource, ...]
    autoload_spreadsheet_ids: Tuple[str, ...]
    telegram_token: str
    telegram_chat_id: str
    avito_client_id: str
    avito_client_secret: str
    state_path: Path
    check_interval_minutes: int
    mismatch_grace: timedelta
    notification_repeat: timedelta
    max_avito_pages: int
    dry_run: bool
    monitor_enabled: bool = True

    @classmethod
    def from_environment(cls) -> "Config":
        def required(name: str) -> str:
            value = os.getenv(name, "").strip()
            if not value:
                raise MonitorError("Missing required environment variable: %s" % name)
            return value

        path = Path(required("MONITOR_CONFIG_PATH"))
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError as error:
            raise MonitorError("Monitor config is missing: %s" % path) from error
        except json.JSONDecodeError as error:
            raise MonitorError("Monitor config is not valid JSON: %s" % error) from error

        def sources(name: str) -> Tuple[SheetSource, ...]:
            values = raw.get(name)
            if not isinstance(values, list) or not values:
                raise MonitorError("config.%s must contain at least one sheet" % name)
            result: List[SheetSource] = []
            for value in values:
                try:
                    result.append(
                        SheetSource(
                            str(value["name"]),
                            str(value["spreadsheet_id"]),
                            str(value["gid"]),
                            str(value.get("kind", "strict_price")),
                            str(value.get("title_column", "")),
                            str(value.get("price_column", "")),
                        )
                    )
                except (KeyError, TypeError) as error:
                    raise MonitorError("Invalid entry in config.%s" % name) from error
            return tuple(result)

        client_spreadsheet_id = str(raw.get("client_spreadsheet_id") or "").strip()
        autoload_spreadsheet_id = str(raw.get("autoload_spreadsheet_id") or "").strip()
        # New projects only need the workbook itself. The source script scans
        # every price-bearing tab when its optional sheet name is blank.
        # client_sources is kept as
        # a backwards-compatible input for already configured projects.
        client_sources = (
            (SheetSource("Все листы прайса", client_spreadsheet_id, ""),)
            if client_spreadsheet_id
            else sources("client_sources")
        )
        autoload_sources = (
            (SheetSource("Все листы Avito", autoload_spreadsheet_id, ""),)
            if autoload_spreadsheet_id
            else sources("autoload_sources")
        )
        # The client workbook also contains source and operational tabs.  Only
        # the prepared Avito-template tabs are a part of this monitor.
        invalid_client_sources = [source.name for source in client_sources if "(авито)" not in source.name.lower()]
        if not client_spreadsheet_id and invalid_client_sources:
            raise MonitorError(
                "Each client source must be an Avito template tab marked '(авито)': %s"
                % ", ".join(invalid_client_sources)
            )
        client_spreadsheet_ids = tuple(dict.fromkeys(source.spreadsheet_id for source in client_sources))
        autoload_spreadsheet_ids = tuple(dict.fromkeys(source.spreadsheet_id for source in autoload_sources))
        monitor_enabled = raw.get("monitor_enabled", True)
        if not isinstance(monitor_enabled, bool):
            raise MonitorError("config.monitor_enabled must be a boolean")

        return cls(
            project_name=str(raw.get("project_name") or "Авито"),
            client_sources=client_sources,
            client_spreadsheet_ids=client_spreadsheet_ids,
            autoload_sources=autoload_sources,
            autoload_spreadsheet_ids=autoload_spreadsheet_ids,
            telegram_token=required("TELEGRAM_BOT_TOKEN"),
            telegram_chat_id=required("TELEGRAM_CHAT_ID"),
            avito_client_id=required("AVITO_CLIENT_ID"),
            avito_client_secret=required("AVITO_CLIENT_SECRET"),
            state_path=Path(os.getenv("STATE_PATH", "data/state.json")),
            check_interval_minutes=positive_int("CHECK_INTERVAL_MINUTES", 60),
            mismatch_grace=timedelta(hours=positive_int("MISMATCH_GRACE_HOURS", 5)),
            notification_repeat=timedelta(hours=positive_int("NOTIFICATION_REPEAT_HOURS", 5)),
            max_avito_pages=positive_int("MAX_AVITO_PAGES", 100),
            dry_run=os.getenv("DRY_RUN", "false").lower() == "true",
            monitor_enabled=monitor_enabled,
        )


def positive_int(name: str, default: int) -> int:
    value = os.getenv(name)
    if value is None:
        return default
    try:
        parsed = int(value)
    except ValueError as error:
        raise MonitorError("%s must be an integer" % name) from error
    if parsed <= 0:
        raise MonitorError("%s must be greater than zero" % name)
    return parsed


@dataclass(frozen=True)
class Product:
    key: str
    source_name: str
    row: int
    parameters: Dict[str, str]
    price: Optional[int]
    missing_price_reason: str = ""

    @property
    def title(self) -> str:
        return self.parameters.get("title", "") or self.parameters.get("_display", "")


@dataclass(frozen=True)
class AutoloadRow:
    source_name: str
    row: int
    parameters: Dict[str, str]
    price: Optional[int]
    ad_id: Optional[str]
    url: str
    references_agree: bool = False

    @property
    def title(self) -> str:
        return self.parameters.get("title", "")


@dataclass(frozen=True)
class AvitoItem:
    item_id: str
    title: str
    price: int
    status: str
    url: str


@dataclass(frozen=True)
class Issue:
    key: str
    product: Product
    autoload: Optional[AutoloadRow]
    avito: Optional[AvitoItem]
    reasons: Tuple[str, ...]
    match_note: str = ""
    match_category: str = "price_mismatch"
    xml_price: Optional[int] = None

    def message(self, elapsed: timedelta) -> str:
        expected = format_price(self.product.price) if self.product.price is not None else "нет текущей цены"
        autoload_price = format_price(self.autoload.price if self.autoload else None)
        avito_price = format_price(self.avito.price if self.avito else None)
        title = self.product.title or format_parameters(self.product.parameters)
        lines = [
            "⚠️ Расхождение цен Авито",
            "Проект: %s" % self.product.source_name,
            "Товар: %s" % title,
            "Клиентская таблица: %s" % expected,
            "Автозагрузка: %s" % autoload_price,
            "Авито: %s" % avito_price,
            "Проблема: %s" % "; ".join(self.reasons),
            "Сохраняется: %s" % format_duration(elapsed),
            "Источник: %s, строка %s" % (self.product.source_name, self.product.row),
        ]
        if self.autoload:
            lines.append("Автозагрузка: %s, строка %s" % (self.autoload.source_name, self.autoload.row))
            if self.autoload.url:
                lines.append("Объявление: %s" % self.autoload.url)
        elif self.avito:
            lines.append("Объявление: %s" % self.avito.url)
        return "\n".join(lines)


@dataclass(frozen=True)
class RunSummary:
    client_products: int
    autoload_rows: int
    active_avito_items: int
    issues: int
    alerts_sent: int
    resolved_sent: int


class RequestError(MonitorError):
    """Only allowlisted status data may reach logs, never the URL or response."""

    def __init__(self, status=0, retry_after=0, kind=""):
        self.status = status
        self.retry_after = retry_after
        self.kind = kind
        message = "HTTP %s" % status if status else "Network error"
        if retry_after:
            message += " Retry-After: %s" % retry_after
        super().__init__(message)


def request_bytes(request, timeout, opener):
    try:
        with opener(request, timeout=timeout) as response:
            return response.read()
    except HTTPError as error:
        retry = (error.headers or {}).get("Retry-After", "")
        retry = int(retry) if str(retry).isdigit() else 0
        kind = ""
        if request.host == "api.telegram.org":
            try:
                payload = json.loads(error.read(4096))
                retry = int(payload.get("parameters", {}).get("retry_after", retry))
                description = str(payload.get("description", "")).lower()
                for code, pattern in (
                    ("unchanged", "message is not modified"),
                    ("gone", "message to edit not found"),
                    ("gone", "message to delete not found"),
                    ("uneditable", "message can't be edited"),
                    ("expired", "message can't be deleted"),
                ):
                    if pattern in description:
                        kind = code
                        break
            except (ValueError, KeyError, TypeError, AttributeError, OSError, HTTPException, OverflowError):
                pass
        raise RequestError(error.code, retry, kind) from None
    except (OSError, HTTPException, ValueError):
        raise RequestError() from None


def http_text(url: str, method: str = "GET", data: Optional[bytes] = None, headers: Optional[Dict[str, str]] = None) -> str:
    try:
        request = Request(url, data=data, headers=headers or {}, method=method)
        return request_bytes(request, 30, urlopen).decode("utf-8")
    except ValueError:
        raise MonitorError("Invalid request or response") from None


def http_bytes(url: str) -> bytes:
    request = Request(url, headers={"User-Agent": "avito-price-monitor/1.0"})
    return request_bytes(request, 60, urlopen)


def fetch_sheet(source: SheetSource) -> List[List[str]]:
    url = GOOGLE_EXPORT.format(sheet_id=source.spreadsheet_id, gid=source.gid)
    text = http_text(url)
    return [list(row) for row in csv.reader(io.StringIO(text))]


def xlsx_column_index(reference: str) -> int:
    letters = "".join(character for character in reference if character.isalpha())
    result = 0
    for character in letters:
        result = result * 26 + ord(character.upper()) - ord("A") + 1
    return result - 1


def xlsx_text(element: object) -> str:
    if element is None:
        return ""
    return "".join(
        getattr(node, "text", "") or ""
        for node in element.iter()
        if getattr(node, "tag", "").endswith("}t")
    )


def parse_xlsx_workbook(payload: bytes) -> List[Tuple[str, List[List[str]]]]:
    """Read a Google Sheets XLSX export without an extra runtime dependency."""
    import xml.etree.ElementTree as ET

    namespaces = {"x": XLSX_MAIN_NS, "r": XLSX_REL_NS, "pr": XLSX_PACKAGE_REL_NS}
    try:
        archive = zipfile.ZipFile(io.BytesIO(payload))
        shared: List[str] = []
        if "xl/sharedStrings.xml" in archive.namelist():
            shared_root = ET.fromstring(archive.read("xl/sharedStrings.xml"))
            shared = [xlsx_text(item) for item in shared_root.findall("x:si", namespaces)]
        workbook = ET.fromstring(archive.read("xl/workbook.xml"))
        relationships = ET.fromstring(archive.read("xl/_rels/workbook.xml.rels"))
    except (KeyError, zipfile.BadZipFile, ET.ParseError) as error:
        raise MonitorError("Could not read Google Sheets workbook export") from error

    targets = {
        relation.attrib.get("Id", ""): relation.attrib.get("Target", "")
        for relation in relationships.findall("pr:Relationship", namespaces)
    }
    result: List[Tuple[str, List[List[str]]]] = []
    for sheet in workbook.findall("x:sheets/x:sheet", namespaces):
        name = sheet.attrib.get("name", "")
        relationship_id = sheet.attrib.get("{%s}id" % XLSX_REL_NS, "")
        target = targets.get(relationship_id, "")
        if not name or not target:
            continue
        try:
            root = ET.fromstring(archive.read("xl/" + target.lstrip("/")))
        except (KeyError, ET.ParseError) as error:
            raise MonitorError("Could not read worksheet '%s'" % name) from error
        target_path = target.lstrip("/")
        directory, filename = target_path.rsplit("/", 1)
        relation_path = "xl/%s/_rels/%s.rels" % (directory, filename)
        hyperlink_targets: Dict[str, str] = {}
        if relation_path in archive.namelist():
            relation_root = ET.fromstring(archive.read(relation_path))
            hyperlink_targets = {
                relation.attrib.get("Id", ""): relation.attrib.get("Target", "")
                for relation in relation_root.findall("pr:Relationship", namespaces)
            }
        hyperlinks = {
            hyperlink.attrib.get("ref", ""): (
                hyperlink.attrib.get("location", "")
                or hyperlink_targets.get(hyperlink.attrib.get("{%s}id" % XLSX_REL_NS, ""), "")
            )
            for hyperlink in root.findall("x:hyperlinks/x:hyperlink", namespaces)
        }
        values_by_row: Dict[int, Dict[int, str]] = {}
        link_columns = set()
        for row in root.findall("x:sheetData/x:row", namespaces):
            row_number = int(row.attrib.get("r", "0") or 0)
            if not row_number:
                continue
            values = values_by_row.setdefault(row_number - 1, {})
            for node in row.findall("x:c", namespaces):
                column = xlsx_column_index(node.attrib.get("r", ""))
                kind = node.attrib.get("t", "")
                raw = node.findtext("x:v", default="", namespaces=namespaces)
                if kind == "s" and raw.isdigit() and int(raw) < len(shared):
                    values[column] = shared[int(raw)]
                elif kind == "inlineStr":
                    values[column] = xlsx_text(node.find("x:is", namespaces))
                else:
                    # SpreadsheetApp converts numeric 400.0 to "400". Preserve
                    # literal text, but give XLSX numeric cells the same form.
                    if kind in {"", "n"} and re.fullmatch(r"[+-]?\d+\.0+", raw):
                        values[column] = raw[:raw.index(".")]
                    else:
                        values[column] = raw
                # Documentation hyperlinks on Id, Model, Price etc. must
                # not replace the displayed header or a product value.
                if row_number <= 15 and listing_link_header(values[column]):
                    link_columns.add(column)
                    continue
                hyperlink = hyperlinks.get(node.attrib.get("r", ""), "")
                if column in link_columns and hyperlink.startswith(("https://", "http://")):
                    values[column] = hyperlink
        output: List[List[str]] = []
        for row_number in range(max(values_by_row, default=-1) + 1):
            values = values_by_row.get(row_number, {})
            output.append([values.get(index, "") for index in range(max(values, default=-1) + 1)])
        result.append((name, output))
    return result


def normalized(value: object) -> str:
    text = unicodedata.normalize("NFKC", str(value or "")).casefold().replace("ё", "е")
    return re.sub(r"[^a-zа-я0-9+]", "", text)


def header_name(value: object) -> str:
    """The exact ``normalizeParamName`` contract of updatePricesFromPriceToAvito.

    Do not add heuristic header detection here.  The price-to-Avito Apps Script
    is the source of truth for which columns constitute one SKU.
    """
    value = re.sub(r"[^a-zа-я0-9]", "", str(value or "").lower()).replace("ё", "е")
    aliases = {
        "model": "model", "модель": "model",
        "memorysize": "memorysize", "встроеннаяпамять": "memorysize",
        "color": "color", "colour": "color", "цвет": "color",
        "ramsize": "ramsize", "оперативнаяпамять": "ramsize", "озу": "ramsize",
        "simconfig": "simconfig", "simкарты": "simconfig", "sim": "simconfig",
        "imei": "imei", "imeiтелефона": "imei",
        "devicehistory": "devicehistory", "историясмартфона": "devicehistory",
        "set": "set", "комплект": "set",
        "boxsealed": "boxsealed", "состояниекоробкителефона": "boxsealed",
        "akb": "akb", "акб": "akb", "состояниеаккумулятораiphone": "akb", "состояниеаккумулятора": "akb", "batteryhealth": "akb",
        "title": "title", "название": "title", "name": "title",
    }
    return aliases.get(value, value)


def is_price_header(value: object) -> bool:
    # Google exports either the machine header or the combined bilingual one.
    return header_name(value) in {"price", "ценаprice", "priceцена", "ценаобъявленияprice"}


def parse_price(value: object) -> Optional[int]:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        candidate = float(value)
    else:
        text = unicodedata.normalize("NFKC", str(value)).strip()
        match = re.fullmatch(
            r"(\d+(?:[ \t]+\d{3})*(?:[.,]\d+)?)(?:\s*(?:₽|руб\.?|рублей|р\.?|RUB))?",
            text, re.IGNORECASE,
        )
        if not match:
            return None
        candidate = float(re.sub(r"\s+", "", match[1]).replace(",", "."))
    if not math.isfinite(candidate):
        return None
    result = round(candidate)
    return result if 0 < result < 100_000_000 else None


def find_header_row(rows: Sequence[Sequence[str]]) -> Optional[int]:
    technical = {"model", "memorysize", "color", "simconfig", "ramsize", "imei", "devicehistory", "set", "boxsealed", "akb"}
    for index, row in enumerate(rows[:15]):
        if any(is_price_header(cell) for cell in row) and sum(header_name(cell) in technical for cell in row) >= 3:
            return index
    for index, row in enumerate(rows[:15]):
        if any(is_price_header(cell) for cell in row):
            return index
    return None


def cell(row: Sequence[str], index: int) -> str:
    if index >= len(row) or row[index] is None:
        return ""
    value = row[index]
    # SpreadsheetApp.getValues().toString() emits an integer as "400", not
    # Python's "400.0".  Keeping that display form is required for an exact
    # reproduction of the Apps Script comparison.
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value).strip()


def product_key(source: str, row: int, parameters: Dict[str, str]) -> str:
    payload = json.dumps([source, row, sorted(parameters.items())], ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:24]


def extract_products(source: SheetSource, rows: Sequence[Sequence[str]], include_unpriced: bool = False) -> List[Product]:
    if source.kind == "phone_cash":
        return extract_phone_cash_products(source, rows, include_unpriced=include_unpriced)
    if source.kind != "strict_price":
        raise MonitorError("Unsupported client sheet kind %s for %s" % (source.kind, source.name))
    header_row = find_header_row(rows)
    if header_row is None:
        raise MonitorError("No Price header found in client sheet: %s" % source.name)
    headers = rows[header_row]
    price_columns = [index for index, value in enumerate(headers) if is_price_header(value)]
    products: List[Product] = []
    for position, price_column in enumerate(price_columns):
        start = price_columns[position - 1] + 1 if position else 0
        fields = [
            (index, name)
            for index in range(start, price_column)
            if cell(headers, index)
            for name in (header_name(headers[index]),)
            if name not in CLIENT_METADATA_FIELDS
        ]
        for row_number, row in enumerate(rows[header_row + 1 :], start=header_row + 2):
            price = parse_price(cell(row, price_column))
            if price is None and not include_unpriced:
                continue
            parameters = {name: cell(row, index) for index, name in fields}
            if not any(parameters.values()):
                continue
            reason = ""
            if price is None and header_name(cell(headers, price_column + 1)) in CLIENT_METADATA_FIELDS:
                reason = " ".join(cell(row, price_column + 1).split())[:120]
                if "://" in reason:
                    reason = ""
            products.append(Product(product_key(source.name, row_number, parameters), source.name,
                                    row_number, parameters, price, reason))
    return products


def fetch_script_price_products(spreadsheet_id: str, include_unpriced: bool = False, shifted=None) -> List[Product]:
    """Read the same price-bearing tabs and tab order as getProductsFromPrice.

    The source script scans every tab when its optional sheet name is blank.
    A retained autoload price may therefore have come from a tab without an
    '(авито)' suffix; filtering those tabs would invent a missing client row.
    """
    payload = http_bytes(GOOGLE_XLSX_EXPORT.format(sheet_id=spreadsheet_id))
    products: List[Product] = []
    for name, rows in parse_xlsx_workbook(payload):
        if find_header_row(rows) is None:
            continue
        found = extract_products(SheetSource(name, spreadsheet_id, name), rows, include_unpriced=include_unpriced)
        if shifted is not None and not found:
            from .price_evidence import shifted_notebooks
            for key, records in shifted_notebooks(name, rows).items():
                shifted.setdefault(key, []).extend(records)
        products.extend(found)
    return products


def named_tab_source(source: SheetSource) -> bool:
    """A registry project can opt into an explicitly named legacy tab."""
    return source.gid.startswith("tab:")


def fetch_named_client_products(sources: Sequence[SheetSource], include_unpriced: bool = False) -> List[Product]:
    by_workbook: Dict[str, List[SheetSource]] = {}
    for source in sources:
        by_workbook.setdefault(source.spreadsheet_id, []).append(source)
    products: List[Product] = []
    for spreadsheet_id, workbook_sources in by_workbook.items():
        tabs = {name.casefold(): values for name, values in parse_xlsx_workbook(http_bytes(GOOGLE_XLSX_EXPORT.format(sheet_id=spreadsheet_id)))}
        for source in workbook_sources:
            tab_name = source.gid[4:]
            values = tabs.get(tab_name.casefold())
            if values is None:
                raise MonitorError("Configured client tab was not found: %s" % tab_name)
            products.extend(extract_products(source, values, include_unpriced=include_unpriced))
    return products


def is_avito_sheet_name(name: str) -> bool:
    value = name.lower()
    return "avito" in value or "авито" in value


def fetch_avito_autoload_rows(spreadsheet_id: str) -> List[AutoloadRow]:
    """Return every autoload row from tabs explicitly marked Avito/Авито."""
    payload = http_bytes(GOOGLE_XLSX_EXPORT.format(sheet_id=spreadsheet_id))
    rows: List[AutoloadRow] = []
    for name, values in parse_xlsx_workbook(payload):
        if not is_avito_sheet_name(name):
            continue
        rows.extend(extract_autoload_rows(SheetSource(name, spreadsheet_id, name), values))
    return rows


def fetch_named_autoload_rows(sources: Sequence[SheetSource]) -> List[AutoloadRow]:
    by_workbook: Dict[str, List[SheetSource]] = {}
    for source in sources:
        by_workbook.setdefault(source.spreadsheet_id, []).append(source)
    rows: List[AutoloadRow] = []
    for spreadsheet_id, workbook_sources in by_workbook.items():
        tabs = {name.casefold(): values for name, values in parse_xlsx_workbook(http_bytes(GOOGLE_XLSX_EXPORT.format(sheet_id=spreadsheet_id)))}
        for source in workbook_sources:
            tab_name = source.gid[4:]
            values = tabs.get(tab_name.casefold())
            if values is None:
                raise MonitorError("Configured autoload tab was not found: %s" % tab_name)
            rows.extend(extract_autoload_rows(source, values))
    return rows


COLOR_ALIASES = {
    "black": "черный",
    "white": "белый",
    "pink": "розовый",
    "green": "зеленый",
    "yellow": "желтый",
    "red": "красный",
    "gray": "серый",
    "grey": "серый",
    "violet": "фиолетовый",
    "purple": "фиолетовый",
    "teal": "голубой",
    "ultramarine": "голубой",
    "midnight": "черный",
    "starlight": "белый",
    "dtitanium": "золотистый",
    "ntitanium": "серый",
}


MATCH_FIELDS = ("model", "memorysize", "ramsize", "color", "simconfig", "akb")
FIELD_LABELS = {
    "model": "Модель",
    "memorysize": "Память",
    "ramsize": "RAM",
    "color": "Цвет",
    "simconfig": "SIM",
    "akb": "АКБ",
    "title": "Название",
}
UNKNOWN_VALUES = {"", "незнаю", "unknown", "na", "n/a"}
# This column explains why a price is blank in the client template. It is
# operational metadata, not a product parameter exported to Avito.
CLIENT_METADATA_FIELDS = {
    "причинабезцены", "причинаотсутствияцены",
    "reasonwithoutprice", "missingpricereason",
}


def is_unknown(value: object) -> bool:
    return normalized(value) in UNKNOWN_VALUES


def canonical_memory(value: object) -> str:
    """Normalise only an unambiguous storage capacity; keep arbitrary text strict."""
    text = str(value or "").strip()
    match = re.fullmatch(r"(\d+(?:[.,]\d+)?)\s*(гб|gb|тб|tb)", text, re.IGNORECASE)
    if not match:
        return normalized(text)
    amount = float(match.group(1).replace(",", "."))
    if match.group(2).casefold() in {"тб", "tb"}:
        amount *= 1024
    return "%sgb" % (int(amount) if amount.is_integer() else amount)


def canonical_sim(value: object) -> str:
    text = normalized(value)
    if text in UNKNOWN_VALUES:
        return ""
    if text in {"2sim", "dualsim", "двесим"}:
        return "2sim"
    if text in {"simesim", "simплюсesim"}:
        return "sim+esim"
    if text in {"esim", "толькоesim"}:
        return "esim"
    return text


def canonical_model(value: object, vendor: object = "") -> str:
    model = normalized(value)
    brand = normalized(vendor)
    if brand and model.startswith(brand) and len(model) > len(brand):
        model = model[len(brand):]
    # These are established model aliases, not a fuzzy title comparison.
    return {"galaxys26+": "galaxys26plus", "iphoneair": "iphone17air"}.get(model, model)


def canonical_color(value: object, model: object = "") -> str:
    """Translate only known spelling/language aliases; never merge distinct finishes."""
    return phone_color(str(value or ""), str(model or ""))


def canonical_title(value: object) -> str:
    """Remove trailing sale terms, preserving model markers such as S25+."""
    title = str(value or "").strip()
    title = re.sub(r"(?:\s+(?:гарантия|рассрочка))+\s*$", "", title, flags=re.IGNORECASE)
    title = re.sub(r"\s+\+\s+", " ", title)
    title = re.sub(r"(?<![\d.,])\d+\s*(гб|gb|тб|tb)\b",
                   lambda match: canonical_memory(match.group()), title, flags=re.IGNORECASE)
    return normalized(title)


def canonical_parameter(name: str, value: object, model: object = "", vendor: object = "") -> str:
    if name == "model":
        return canonical_model(value, vendor)
    if name in {"memorysize", "ramsize"}:
        return canonical_memory(value)
    if name == "simconfig":
        return canonical_sim(value)
    if name == "color":
        return canonical_color(value, model)
    if name == "title":
        return canonical_title(value)
    return normalized(value)


def describe_difference(name: str, client_value: str, autoload_value: str) -> str:
    label = FIELD_LABELS.get(name, name)
    if not autoload_value:
        return "%s: у клиента «%s», в автозагрузке пусто" % (label, client_value)
    return "%s: «%s» ↔ «%s»" % (label, client_value, autoload_value)


MATCH_CATEGORY_LABELS = {
    "different_sim": "Товар найден, отличается SIM",
    "different_key_parameter": "Товар найден, отличается ключевой параметр",
    "ambiguous_match": "Неоднозначное сопоставление",
    "algorithm_error": "Не воспроизведено правилами автозагрузки",
}


def classify_unmatched_client_row(row: AutoloadRow, products: Sequence[Product]) -> Tuple[str, str]:
    """Diagnose a miss using the same raw fields and strict equality as source.

    This never creates a substitute SKU.  A miss is a failure to reproduce the
    autoload matcher, not evidence that the client product is absent.
    """
    fields_without_sim = ("vendor", "model", "memorysize", "ramsize", "color")
    nearby = [p for p in products if all(
        name in p.parameters and name in row.parameters and strict_equal(p.parameters[name], row.parameters[name])
        for name in fields_without_sim
    )]
    if len(nearby) > 1:
        locations = ", ".join("%s:%s" % (p.source_name, p.row) for p in nearby[:3])
        return "ambiguous_match", "Неоднозначное сопоставление: найдено %s кандидата (%s)." % (len(nearby), locations)
    if len(nearby) == 1:
        candidate = nearby[0]
        client_sim = candidate.parameters.get("simconfig", "")
        row_sim = row.parameters.get("simconfig", "")
        location = "лист «%s», строка %s" % (candidate.source_name, candidate.row)
        if not strict_equal(client_sim, row_sim):
            return "different_sim", "Товар найден: %s. Отличается SIM: «%s» ↔ «%s»." % (location, client_sim or "пусто", row_sim or "пусто")
        return "algorithm_error", "Найден кандидат %s со всеми ключевыми параметрами; требуется проверка алгоритма." % location
    return "algorithm_error", "Строка не воспроизведена правилами автозагрузки; это не означает отсутствия товара у клиента."


def unmatched_client_note(row: AutoloadRow, products: Sequence[Product]) -> str:
    """Explain a failed strict match without selecting or changing a client row.

    The result is deliberately diagnostic: even one semantically identical row
    remains an unconfirmed candidate until the strict matcher agrees.
    """
    row_model = row.parameters.get("model", "")
    if row_model:
        candidates = [
            product for product in products
            if product.parameters.get("model")
            and canonical_model(product.parameters["model"], product.parameters.get("vendor", ""))
            == canonical_model(row_model, row.parameters.get("vendor", ""))
        ]
    else:
        row_title = row.parameters.get("title", "")
        candidates = [
            product for product in products
            if row_title and product.parameters.get("title")
            and normalized(product.parameters["title"]) == normalized(row_title)
        ]
    if not candidates:
        subject = "модель «%s»" % row_model if row_model else "название «%s»" % row.parameters.get("title", "")
        return "Не удалось подтвердить клиентскую строку по текущим данным: %s." % subject

    ranked = []
    for product in candidates:
        differences = []
        raw_only = []
        for name, client_value in product.parameters.items():
            if name.startswith("_") or not client_value:
                continue
            autoload_value = row.parameters.get(name, "")
            if strict_equal(client_value, autoload_value):
                continue
            if canonical_parameter(name, client_value, product.parameters.get("model", ""), product.parameters.get("vendor", "")) == canonical_parameter(
                name, autoload_value, row.parameters.get("model", ""), row.parameters.get("vendor", "")
            ):
                raw_only.append(name)
            else:
                differences.append(describe_difference(name, client_value, autoload_value))
        ranked.append((len(differences), len(raw_only), product, differences, raw_only))

    ranked.sort(key=lambda item: (item[0], item[1], item[2].source_name, item[2].row))
    best_difference_count, _, best, differences, raw_only = ranked[0]
    equally_close = [item for item in ranked if item[:2] == ranked[0][:2]]
    location = "лист «%s», строка %s" % (best.source_name, best.row)
    if len(equally_close) > 1:
        locations = ", ".join("%s:%s" % (item[2].source_name, item[2].row) for item in equally_close[:3])
        return "Найдено %s одинаково близких кандидата (%s); автоматически не выбрано." % (len(equally_close), locations)
    if best_difference_count:
        return "Возможный кандидат: %s. Отличается: %s. Автоматически не сопоставлено." % (
            location, "; ".join(differences[:3])
        )
    if raw_only:
        labels = ", ".join(FIELD_LABELS.get(name, name) for name in raw_only[:3])
        return "Возможный кандидат: %s. SKU совпадает после нормализации (%s); автоматически не сопоставлено." % (
            location, labels
        )
    return "Возможный кандидат: %s; автоматически не сопоставлено." % location


def phone_color(raw: str, model: str) -> str:
    raw = normalized(raw)
    if raw == "blue":
        # The Avito templates call blue of ordinary iPhones "голубой" and
        # blue of Pro models "синий".
        generation = re.search(r"iphone(\d+)", normalized(model))
        legacy_blue = generation is not None and int(generation.group(1)) <= 13
        return "синий" if "pro" in normalized(model) or legacy_blue else "голубой"
    return COLOR_ALIASES.get(raw, raw)


def parse_phone_title(title: str) -> Optional[Dict[str, str]]:
    """Turn LimeStore's compact title into the fields of an Avito phone row."""
    value = re.sub(r"\s+", " ", title).strip()
    if not value:
        return None
    tokens = value.split(" ")
    color = tokens[-1]
    without_color = " ".join(tokens[:-1])
    memory_match = re.search(r"(?:/|\s)(\d{2,4})\s*(gb|гб|tb|тб)?$", without_color, re.IGNORECASE)
    if not memory_match:
        return None
    amount, unit = memory_match.group(1), (memory_match.group(2) or "gb").casefold()
    memory = str(int(amount) * 1024) + " гб" if unit in {"tb", "тб"} else str(int(amount)) + " гб"
    model = without_color[: memory_match.start()].rstrip(" /,-")
    if not model:
        return None
    if normalized(model).startswith("phone"):
        model = "i" + model
    if re.match(r"^\d", model):
        model = "iPhone " + model
    return {"model": model, "memorysize": memory, "color": phone_color(color, model)}


def find_column(headers: Sequence[str], requested: str) -> Optional[int]:
    wanted = normalized(requested)
    return next((index for index, header in enumerate(headers) if normalized(header) == wanted), None)


def extract_phone_cash_products(source: SheetSource, rows: Sequence[Sequence[str]], include_unpriced: bool = False) -> List[Product]:
    if not rows:
        return []
    headers = rows[0]
    title_column = find_column(headers, source.title_column or "НОВЫЙ")
    price_column = find_column(headers, source.price_column or "Lime Store Наличка")
    if title_column is None or price_column is None:
        raise MonitorError("Cash layout columns are missing in client sheet: %s" % source.name)
    products: List[Product] = []
    for row_number, row in enumerate(rows[1:], start=2):
        title = cell(row, title_column)
        price = parse_price(cell(row, price_column))
        parameters = parse_phone_title(title)
        if parameters is None or (price is None and not include_unpriced):
            continue
        # Store the compact client title only for readable notifications.  It
        # must not participate in the strict match against Avito's own title.
        parameters["_display"] = title
        products.append(Product(product_key(source.name, row_number, parameters), source.name, row_number, parameters, price))
    return products


def listing_link_header(value):
    name = normalized(value)
    return "ссылка" in name and ("объявлен" in name or "обьявлен" in name)


def listing_number(item):
    # Numeric identifiers in XLSX can be in scientific notation.
    from decimal import Decimal, InvalidOperation
    try:
        number = Decimal(item)
        if number.is_finite() and number == number.to_integral_value() and 10000 <= number < 10 ** 20:
            return str(int(number))
    except (InvalidOperation, ValueError, OverflowError):
        pass
    return None


def listing_columns(headers):
    numbers = {"номеробъявления", "номеробьявления", "объявлениеid", "обьявлениеid", "avitoid"}
    return [(index, listing_link_header(value)) for index, value in enumerate(headers)
            if normalized(value) in numbers or listing_link_header(value)]


def listing_references(columns, row):
    number = linked = None
    url = ""
    for index, link in columns:
        value = cell(row, index)
        if not value:
            continue
        if link:
            match = re.search(r"(?:_|/)(\d{5,})(?:[/?#]|$)", value)
            if match:
                linked, url = match.group(1), value
        else:
            number = listing_number(value) or number
    return linked or number, url, bool(linked and linked == number)


def extract_ad_id(headers: Sequence[str], row: Sequence[str]) -> Tuple[Optional[str], str]:
    return listing_references(listing_columns(headers), row)[:2]


def extract_autoload_rows(source: SheetSource, rows: Sequence[Sequence[str]]) -> List[AutoloadRow]:
    header_row = find_header_row(rows)
    if header_row is None:
        logging.warning("Skipping autoload sheet without Price header: %s", source.name)
        return []
    headers = rows[header_row]
    price_column = next((index for index, value in enumerate(headers) if is_price_header(value)), None)
    if price_column is None:
        return []
    fields = [
        (index, name)
        for index, value in enumerate(headers)
        if index != price_column and cell(headers, index)
        for name in (header_name(value),)
        if name not in CLIENT_METADATA_FIELDS
    ]
    result: List[AutoloadRow] = []
    friendly = rows[header_row - 1] if header_row else []
    technical_columns = listing_columns(headers)
    friendly_columns = listing_columns(friendly)
    for row_number, row in enumerate(rows[header_row + 1 :], start=header_row + 2):
        parameters = {name: cell(row, index) for index, name in fields}
        if not any(parameters.values()):
            continue
        ad_id, url, agreed = listing_references(technical_columns, row)
        # Avito exports have a technical header row (Price, avitoid, …) below
        # a friendly Russian row containing "Ссылка на объявление".  Keep the
        # technical row for matching, but use the friendly row to recover the
        # clickable listing link from an XLSX export.
        if not ad_id and friendly:
            ad_id, url, agreed = listing_references(friendly_columns, row)
        result.append(AutoloadRow(source.name, row_number, parameters, parse_price(cell(row, price_column)),
                                  ad_id, url, agreed))
    return result


def strict_equal(left: str, right: str) -> bool:
    """Exact equivalent of the Apps Script's compareStrictValues."""
    def script_value(value: object) -> str:
        # normalizeValue in the existing price-to-Avito script does not use
        # Unicode compatibility folding or replace ё before its character
        # filter. Keep this comparison separate from diagnostic normalization.
        return re.sub(r"[^a-zа-я0-9+]", "", str(value or "").lower().strip())

    return script_value(left) == script_value(right)


def product_matches(product: Product, row: AutoloadRow) -> bool:
    """Apply the two checks in updatePricesFromPriceToAvito."""
    for name, value in product.parameters.items():
        if name.startswith("_") or name in CLIENT_METADATA_FIELDS:
            continue
        # The source script checks every price-table parameter, including an
        # empty one: a missing autoload column is not the same as an empty cell.
        if name not in row.parameters:
            return False
        if not strict_equal(value, row.parameters[name]):
            return False
    # Its second pass treats only a non-empty AKB from the Avito row as extra
    # critical data that must also be present in the price table.
    for name, value in row.parameters.items():
        if name == "akb" and value and (not product.parameters.get(name) or not strict_equal(product.parameters[name], value)):
            return False
    return True


def semantic_product_matches(product: Product, row: AutoloadRow, allow_unknown_sim: bool = False) -> bool:
    """Match equivalent SKU values when the source script's text differs.

    Every client field must still be present, and a non-empty Avito AKB must
    agree.  A brand prefix in Model is ignored only if Vendor agrees on both
    sides.  This is used only after the source script's exact match fails.
    """
    vendor = product.parameters.get("vendor", "")
    row_vendor = row.parameters.get("vendor", "")
    same_vendor = bool(vendor and row_vendor and normalized(vendor) == normalized(row_vendor))
    if not product.parameters.get("model") or not row.parameters.get("model"):
        # Title/Price layouts (consoles, watches, accessories) have no Model
        # column.  Both sides must then supply a title to compare.
        if not product.parameters.get("title") or not row.parameters.get("title"):
            return False
    for name, value in product.parameters.items():
        if name.startswith("_") or name in CLIENT_METADATA_FIELDS:
            continue
        if name not in row.parameters:
            return False
        if name == "simconfig" and allow_unknown_sim and (is_unknown(value) or is_unknown(row.parameters[name])):
            continue
        if name == "model" and not same_vendor:
            left = canonical_model(value)
            right = canonical_model(row.parameters[name])
        else:
            brand = vendor if same_vendor else ""
            left = canonical_parameter(name, value, product.parameters.get("model", ""), brand)
            right = canonical_parameter(name, row.parameters[name], row.parameters.get("model", ""), brand)
        if left != right:
            return False
    akb = row.parameters.get("akb", "")
    if akb and (not product.parameters.get("akb") or canonical_parameter("akb", product.parameters["akb"]) != canonical_parameter("akb", akb)):
        return False
    return True


def matching_client_products(row: AutoloadRow, products: Sequence[Product]) -> List[Product]:
    """Prefer the source script, then equivalent values, then unknown SIM."""
    def one_price_for_same_sku(candidates: List[Product]) -> List[Product]:
        if len(candidates) <= 1:
            return candidates
        first = candidates[0]
        def signature(product: Product) -> Tuple[Tuple[str, str], ...]:
            return tuple(sorted(
                (name, canonical_parameter(name, value, product.parameters.get("model", ""), product.parameters.get("vendor", "")))
                for name, value in product.parameters.items()
                if not name.startswith("_") and name not in CLIENT_METADATA_FIELDS
            ))
        first_signature = signature(first)
        if all(candidate.price == first.price and signature(candidate) == first_signature for candidate in candidates[1:]):
            return [first]
        return []

    exact = [product for product in products if product_matches(product, row)]
    if exact:
        priced_exact = [product for product in exact if product.price is not None]
        return priced_exact or exact
    equivalent = [product for product in products if semantic_product_matches(product, row)]
    if equivalent:
        return one_price_for_same_sku(equivalent)
    unknown_sim = [product for product in products if semantic_product_matches(product, row, allow_unknown_sim=True)]
    if is_unknown(row.parameters.get("simconfig", "")) and len(unknown_sim) > 1:
        # The owner uses the lowest current price when the autoload SIM is
        # unknown. Apply that policy only when every other client SKU field is
        # identical; a different capacity/color/model must never join the set.
        def without_sim(product: Product) -> Tuple[Tuple[str, str], ...]:
            return tuple(sorted(
                (name, canonical_parameter(name, value, product.parameters.get("model", ""), product.parameters.get("vendor", "")))
                for name, value in product.parameters.items()
                if name != "simconfig" and not name.startswith("_") and name not in CLIENT_METADATA_FIELDS
            ))
        if len({without_sim(product) for product in unknown_sim}) == 1:
            priced = [product for product in unknown_sim if product.price is not None]
            by_sim = defaultdict(set)
            for product in priced:
                by_sim[canonical_sim(product.parameters.get("simconfig"))].add(product.price)
            if any(len(prices) > 1 for prices in by_sim.values()):
                return []
            if priced:
                return [min(priced, key=lambda product: product.price)]
    return one_price_for_same_sku(unknown_sim)


def is_used_item(row: AutoloadRow) -> bool:
    """Return False for manually published second-hand listings.

    The autoload uses these condition values for second-hand devices.  A blank
    condition is retained: some supported categories do not expose this field.
    """
    condition = row.parameters.get("condition", "") or row.parameters.get("состояние", "")
    return normalized(condition) not in {"удовлетворительное", "хорошее", "отличное"}


def get_avito_token(config: Config) -> str:
    data = urlencode({"grant_type": "client_credentials", "client_id": config.avito_client_id, "client_secret": config.avito_client_secret}).encode()
    payload = json.loads(http_text(AVITO_API + "/token", method="POST", data=data, headers={"Content-Type": "application/x-www-form-urlencoded"}))
    token = payload.get("access_token")
    if not token:
        raise MonitorError("Avito token response did not contain access_token")
    return str(token)


def avito_json(url: str, headers: Dict[str, str]) -> Dict[str, object]:
    """Fetch an Avito response without turning a temporary rate limit into an alert storm."""
    last_error: Optional[MonitorError] = None
    for attempt in range(5):
        try:
            payload = json.loads(http_text(url, headers=headers))
            if not isinstance(payload, dict):
                raise MonitorError("Unexpected Avito response")
            return payload
        except (json.JSONDecodeError, MonitorError) as error:
            last_error = error if isinstance(error, MonitorError) else MonitorError("Invalid JSON from Avito")
            # The public API returns 429 occasionally when pages are requested
            # too quickly.  Wait and retry rather than reporting every listing
            # as absent.
            if "HTTP 429" in str(last_error) and attempt < 4:
                retry_after = re.search(r"retry[- ]after\s*:\s*(\d+)", str(last_error), re.IGNORECASE)
                # A minute-long account window cannot reset during the previous
                # 1/2/4/8-second retry sequence; use the server hint when present.
                delay = int(retry_after.group(1)) if retry_after else 60
                time.sleep(min(max(delay, 1), 120))
            elif "Network error" in str(last_error) and attempt < 2:
                time.sleep(2 ** attempt)
            else:
                raise last_error
    raise last_error or MonitorError("Avito request failed")


class ActiveItems(dict):
    incomplete = 0


def fetch_active_avito_items(config: Config, headers=None) -> Dict[str, AvitoItem]:
    headers = headers or {"Authorization": "Bearer " + get_avito_token(config)}
    result = ActiveItems()
    incomplete_items = 0
    for page in range(1, config.max_avito_pages + 1):
        if page > 1:
            # Keep the regular hourly scan well under the listing endpoint's
            # burst limit.
            time.sleep(1)
        payload = avito_json(AVITO_API + "/core/v1/items?status=active&per_page=100&page=" + str(page), headers)
        resources = payload.get("resources")
        if not isinstance(resources, list) or not isinstance(payload.get("meta"), dict):
            raise MonitorError("Unexpected Avito item list response")
        for item in resources:
            if not isinstance(item, dict):
                incomplete_items += 1
                continue
            try:
                price = parse_price(item["price"])
                number = str(item["id"])
                if not number.isdecimal() or int(number) < 1 or price is None or not item.get("status"):
                    raise ValueError
                parsed = AvitoItem(number, str(item.get("title", "")), price, item["status"], str(item.get("url", "")))
            except (KeyError, TypeError, ValueError):
                # Avito occasionally returns a partial resource without a
                # price.  It cannot be compared reliably, so ignore only that
                # resource instead of aborting monitoring for the whole city.
                incomplete_items += 1
                logging.warning("Skipping incomplete Avito resource")
                continue
            if parsed.status == "active":
                if parsed.item_id in result:
                    raise MonitorError("Avito listing changed during pagination")
                result[parsed.item_id] = parsed
        size = int(payload["meta"].get("per_page", 0))
        if not 0 < size <= 100 or int(payload["meta"].get("page", page)) != page:
            raise MonitorError("Invalid pagination metadata")
        if len(resources) < size:
            result.incomplete = incomplete_items
            if incomplete_items:
                logging.warning("Skipped %s incomplete Avito resources", incomplete_items)
            return result
    raise MonitorError("Avito pagination exceeded MAX_AVITO_PAGES; no notifications sent")


def now_utc() -> datetime:
    return datetime.now(UTC)


def parse_timestamp(value: str) -> datetime:
    return datetime.fromisoformat(value).astimezone(UTC)


def load_state(path: Path) -> Dict[str, Dict[str, str]]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except json.JSONDecodeError as error:
        raise MonitorError("State file is invalid JSON: %s" % error) from error
    return data if isinstance(data, dict) else {}


def save_state(path: Path, state: Dict[str, Dict[str, str]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=str(path.parent), delete=False) as handle:
        json.dump(state, handle, ensure_ascii=False, indent=2, sort_keys=True)
        handle.write("\n")
        handle.flush()
        os.fsync(handle.fileno())
        temporary = Path(handle.name)
    temporary.replace(path)


def format_price(value: Optional[int]) -> str:
    return ("{:,}".format(value).replace(",", " ") + " ₽") if value is not None else "цена не указана"


def format_duration(value: timedelta) -> str:
    hours = int(value.total_seconds() // 3600)
    minutes = int((value.total_seconds() % 3600) // 60)
    return "%s ч %s мин" % (hours, minutes)


def format_parameters(values: Dict[str, str]) -> str:
    return ", ".join("%s: %s" % pair for pair in values.items() if pair[1])


_telegram_lock = threading.Lock()
_telegram_next = 0.0


def telegram_request(config: Config, method: str, payload: Dict[str, str]) -> object:
    """Rate-limit writes across projects. Retries of rejected calls are safe."""
    if config.dry_run:
        raise MonitorError("Telegram is disabled in dry-run mode")
    global _telegram_next
    paced = method in ("sendMessage", "editMessageText", "deleteMessage")
    for attempt in range(3):
        if paced:
            with _telegram_lock:
                wait = _telegram_next - time.monotonic()
                if wait > 0:
                    time.sleep(wait)
                _telegram_next = time.monotonic() + 3.2
        try:
            raw = http_text(
                "https://api.telegram.org/bot%s/%s" % (config.telegram_token, method),
                method="POST", data=urlencode(payload).encode(),
                headers={"Content-Type": "application/x-www-form-urlencoded"},
            )
            response = json.loads(raw)
            if not isinstance(response, dict) or not response.get("ok"):
                raise MonitorError("Telegram rejected " + method)
            return response.get("result")
        except RequestError as error:
            if method == "editMessageText" and error.kind == "unchanged":
                return True
            if method == "deleteMessage" and error.kind == "gone":
                return True
            if error.status == 429:
                delay = max(error.retry_after, 1) if error.retry_after else 60
                if attempt < 2 and delay <= 120:
                    time.sleep(delay)
                    continue
            elif (error.status == 0 or error.status >= 500) and method in (
                    "editMessageText", "deleteMessage", "getUpdates") and attempt < 2:
                time.sleep(2 ** attempt)
                continue
            raise
        except (ValueError, MonitorError):
            raise MonitorError("Telegram request failed: " + method) from None


def send_telegram(config: Config, text: str) -> Optional[int]:
    if config.dry_run:
        logging.info("DRY RUN Telegram notification suppressed")
        return None
    # Use the project-specific state-file name as a stable project identity.
    # Fail closed if a project has no topic rather than posting to General.
    mapping_path = config.state_path.parent / "telegram-topics.json"
    try:
        mapping = json.loads(mapping_path.read_text(encoding="utf-8"))
        topic_id = mapping.get(config.state_path.name)
    except (OSError, json.JSONDecodeError, AttributeError) as error:
        raise MonitorError("Telegram project topic mapping is unavailable") from error
    if not isinstance(topic_id, int) or isinstance(topic_id, bool) or topic_id <= 0:
        raise MonitorError("Telegram topic is not configured for %s" % config.project_name)
    result = telegram_request(config, "sendMessage", {
        "chat_id": config.telegram_chat_id,
        "message_thread_id": str(topic_id),
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": "true",
    })
    if not isinstance(result, dict) or not isinstance(result.get("message_id"), int):
        raise MonitorError("Telegram did not return a message ID")
    return result["message_id"]


def delete_telegram(config: Config, message_id: int) -> None:
    if config.dry_run:
        logging.info("DRY RUN Telegram message deletion %s", message_id)
        return
    telegram_request(config, "deleteMessage", {
        "chat_id": config.telegram_chat_id,
        "message_id": str(message_id),
    })


def edit_telegram(config: Config, message_id: int, text: str) -> None:
    if config.dry_run:
        logging.info("DRY RUN Telegram edit suppressed")
        return
    telegram_request(config, "editMessageText", {
        "chat_id": config.telegram_chat_id,
        "message_id": str(message_id),
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": "true",
    })


def issue_title(issue: Issue) -> str:
    """Prefer the listing's structured configuration over a shortened ad title."""
    row = issue.autoload.parameters if issue.autoload else {}

    def field(name: str) -> str:
        return (row.get(name, "").strip() or issue.product.parameters.get(name, "").strip())

    model = field("model")
    if issue.autoload:
        from .variants import network_model
        model = network_model(issue.autoload) or model
    vendor = field("vendor")
    details = [field(name) for name in ("simconfig", "color", "memorysize", "ramsize")]
    if details[0] and is_unknown(details[0]):
        details[0] = "SIM не указана"
    title = issue.product.title or row.get("title", "") or (issue.avito.title if issue.avito else "")
    if issue.match_category == "notebook_title":
        title = row.get("title", "") or title
    elif model and not is_unknown(model) and (any(details) or not title):
        if normalized(model).startswith(normalized(vendor)):
            vendor = ""
        title = " ".join(part for part in [vendor, model, *details] if part)
    # Some source Title cells contain the whole ad text after the product name.
    # The first non-empty line is the concise listing title.
    title = next((line.strip() for line in html.unescape(title).splitlines() if line.strip()), "Товар")
    if len(title) > 300:
        title = title[:299].rstrip() + "…"
    return title


def issue_example(issue: Issue) -> str:
    lines = ["<b>%s</b>" % html.escape(issue_title(issue))]
    row = issue.autoload
    identity = row.parameters.get("id", "") if row else ""
    if issue.avito and identity:
        lines.append("№%s · Id %s · стр. %s" % (
            html.escape(issue.avito.item_id), html.escape(identity[:90]), row.row))
    client = format_price(issue.product.price)
    if issue.product.source_name in {"Автозагрузка", "Авито"}:
        client = "не проверена"
    if issue.match_category == "ambiguous_price":
        client = "разные цены в прайсе"
    labels = {"unknown_sim": "проверить SIM", "equivalent": "эквивалент",
              "notebook_title": "память из названия", "network_title": "сеть из названия",
              "battery_match": "б/у, АКБ совпадает", "galaxy_title": "модель из названия",
              "galaxy_unknown_sim": "модель из названия, проверить SIM"}
    note = labels.get(issue.match_category, "")
    if identity and issue.match_category not in ("unmatched", "ambiguous_price"):
        note = " · ".join(filter(None, [note, "%s %s" % (issue.product.source_name[:45], issue.product.row)]))
    lines.append("👤 Клиент: <b>%s</b>%s" % (html.escape(client), " · " + html.escape(note) if note else ""))
    lines.append("📥 Автозагрузка: <b>%s</b>" % format_price(row.price if row else None))
    if identity or issue.xml_price is not None:
        lines.append("XML: <b>%s</b>" % (format_price(issue.xml_price) if issue.xml_price is not None else "не проверен"))
    lines.append("📣 Авито: <b>%s</b>" % format_price(issue.avito.price if issue.avito else None))
    return "\n".join(lines)


def position_word(count: int) -> str:
    if count % 10 == 1 and count % 100 != 11:
        return "позиция"
    if count % 10 in {2, 3, 4} and count % 100 not in {12, 13, 14}:
        return "позиции"
    return "позиций"


def issue_digests(
    project_name: str,
    issues: Sequence[Issue],
    grace: timedelta,
    checked_at: datetime,
    limit: int = 3900,
    mentions: str = "",
) -> List[str]:
    """Return the complete project report, split only at Telegram's hard limit."""
    lines = [
        "🏪 <b>%s</b>" % html.escape(project_name),
        "",
        "<b>%s %s</b> %s за %s." % (
            len(issues), position_word(len(issues)),
            "не синхронизировалась" if len(issues) % 10 == 1 and len(issues) % 100 != 11 else "не синхронизировались",
            format_duration(grace),
        ),
    ]
    if any(issue.autoload and issue.autoload.parameters.get("id") for issue in issues):
        lines[2] = "Расхождений: <b>%d</b> · порог %s · %s МСК" % (
            len(issues), format_duration(grace),
            checked_at.astimezone(timezone(timedelta(hours=3))).strftime("%d.%m %H:%M"))
    if mentions:
        lines.append(mentions[:500])
    heading = "\n".join(lines)
    continuation = "🏪 <b>%s</b> (продолжение)" % html.escape(project_name)
    batches: List[str] = []
    current = heading
    for issue in issues:
        item = issue_example(issue)
        if len(current) + len(item) + 2 > limit and current != heading:
            batches.append(current)
            current = continuation + "\n\n" + item
        else:
            current += "\n\n" + item
    batches.append(current)
    return batches


def issue_signature(issues: Sequence[Issue]) -> str:
    """A stable report identity which intentionally excludes the check time."""
    items = []
    for issue in issues:
        items.append((
            issue.key,
            issue_title(issue),
            issue.product.price,
            issue.autoload.price if issue.autoload else None,
            issue.avito.price if issue.avito else None,
            issue.reasons,
            issue.match_note,
            issue.match_category,
            issue.xml_price,
            issue.autoload.parameters.get("id", "") if issue.autoload else "",
            (issue.product.source_name, issue.product.row, issue.autoload.row) if issue.autoload else (),
        ))
    encoded = json.dumps(sorted(items), ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def morning_report_due(meta: Dict[str, str], current: datetime) -> bool:
    """One fresh report per Moscow calendar day, after 09:00."""
    local = current.astimezone(timezone(timedelta(hours=3)))
    if local.hour < 9:
        return False
    previous = str(meta.get("last_digest_at", ""))
    return not previous or parse_timestamp(previous).astimezone(timezone(timedelta(hours=3))).date() < local.date()


def report_message_ids(meta: Dict[str, str]) -> List[int]:
    """Read both the current list format and the former single-card format."""
    raw_ids = meta.get("report_message_ids")
    values = raw_ids if isinstance(raw_ids, list) else [meta.get("report_message_id", "")]
    result: List[int] = []
    for value in values:
        try:
            message_id = int(str(value))
        except (TypeError, ValueError):
            continue
        if message_id > 0:
            result.append(message_id)
    return result


def cached_report_messages(meta: Dict[str, str]) -> List[str]:
    values = meta.get("report_messages")
    if not isinstance(values, list) or not values or not all(isinstance(value, str) and value for value in values):
        return []
    return values


def replay_saved_report(config: Config) -> int:
    """Repost the last checked report without reading Sheets or Avito."""
    from .delivery import enqueue, flush
    if config.dry_run:
        return 0
    lock_path = config.state_path.with_suffix(config.state_path.suffix + ".lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        try:
            state = load_state(config.state_path)
            meta = state.get("__monitor__", {})
            if not isinstance(meta, dict):
                raise MonitorError("No saved report for %s" % config.project_name)
            if meta.get("outbox"):
                return flush(config, state)
            if meta.get("report_format_version") != "3" and meta.get("report_signature") != "ok":
                raise MonitorError("Wait for a verified report")
            if meta.get("report_signature") == "ok":
                return 0
            messages = cached_report_messages(meta)
            checked_at = str(meta.get("last_checked_at", ""))
            if not messages or not checked_at:
                raise MonitorError("No saved report for %s" % config.project_name)
            if now_utc() - parse_timestamp(checked_at) > timedelta(minutes=config.check_interval_minutes * 3):
                raise MonitorError("Saved report is too old for %s" % config.project_name)
            enqueue(meta, messages, meta.get("report_signature", ""), [], True, parse_timestamp(checked_at))
            save_state(config.state_path, state)
            return flush(config, state)
        finally:
            fcntl.flock(lock.fileno(), fcntl.LOCK_UN)


def replace_telegram_report(
    config: Config,
    previous_ids: Sequence[int],
    messages: Sequence[str],
    previous_messages: Sequence[str] = (),
) -> Tuple[List[int], int]:
    """Edit existing cards where possible; add or remove cards as count changes."""
    active_ids: List[int] = []
    created_ids: List[int] = []
    edited: List[Tuple[int, str]] = []
    obsolete_ids: List[int] = []
    try:
        for index, body in enumerate(messages):
            old_id = previous_ids[index] if index < len(previous_ids) else None
            old_body = previous_messages[index] if index < len(previous_messages) else None
            if old_id is not None and old_body is not None:
                if body == old_body:
                    active_ids.append(old_id)
                    continue
                try:
                    edit_telegram(config, old_id, body)
                except RequestError as error:
                    if error.kind not in {"gone", "uneditable"}:
                        raise
                    obsolete_ids.append(old_id)
                else:
                    active_ids.append(old_id)
                    edited.append((old_id, old_body))
                    continue
            elif old_id is not None:
                # Explicit replay sends new posts, including after a topic was
                # manually cleared, and retires the old message IDs.
                obsolete_ids.append(old_id)
            message_id = send_telegram(config, body)
            if message_id is not None:
                active_ids.append(message_id)
                created_ids.append(message_id)
    except MonitorError:
        for message_id, old_body in reversed(edited):
            try:
                edit_telegram(config, message_id, old_body)
            except MonitorError as error:
                logging.warning("Could not restore prior Telegram card %s: %s", message_id, error)
        for message_id in created_ids:
            try:
                delete_telegram(config, message_id)
            except MonitorError as error:
                logging.warning("Could not remove partial Telegram card %s: %s", message_id, error)
        raise
    for previous_id in [*obsolete_ids, *previous_ids[len(messages):]]:
        try:
            delete_telegram(config, previous_id)
        except MonitorError as error:
            logging.info("Could not remove previous Telegram report card %s: %s", previous_id, error)
    return active_ids, len(created_ids) + len(edited)


def product_index(products):
    """Filter impossible comparisons only. Preserve workbook order and ties."""
    lookup = defaultdict(set)
    unindexed = set()

    def keys(fields):
        model = fields.get("model", "")
        title = fields.get("title", "")
        for name, value in (("model", model), ("title", title)):
            if name in fields:
                yield name, re.sub(r"[^a-zа-я0-9+]", "", value.lower().strip())
        if model:
            yield "canonical", canonical_model(model)
            yield "canonical", canonical_model(model, fields.get("vendor", ""))
        if title:
            yield "description", canonical_title(title)

    for index, product in enumerate(products):
        if not product.parameters.get("model") and not product.parameters.get("title"):
            unindexed.add(index)
        for key in keys(product.parameters):
            lookup[key].add(index)

    def candidates(row):
        indices = unindexed.copy()
        for key in keys(row.parameters):
            indices.update(lookup.get(key, ()))
        return [products[i] for i in sorted(indices)]
    return candidates


class Monitor:
    def __init__(self, config: Config):
        self.config = config
        self.verification = None
        self.started_at = None
        self.shifted = {}

    def run_once(self, force_notify: bool = False) -> RunSummary:
        self.started_at = now_utc()
        self.shifted.clear()
        named_client_sources = [source for source in self.config.client_sources if named_tab_source(source)]
        if named_client_sources:
            client = fetch_named_client_products(named_client_sources, include_unpriced=True)
        else:
            client = []
            for spreadsheet_id in self.config.client_spreadsheet_ids:
                client.extend(fetch_script_price_products(spreadsheet_id, include_unpriced=True, shifted=self.shifted))
        named_autoload_sources = [source for source in self.config.autoload_sources if named_tab_source(source)]
        if named_autoload_sources:
            autoload = fetch_named_autoload_rows(named_autoload_sources)
        else:
            autoload = []
            for spreadsheet_id in self.config.autoload_spreadsheet_ids:
                autoload.extend(fetch_avito_autoload_rows(spreadsheet_id))
        from .bindings import read_listings
        if not client or not autoload:
            raise MonitorError("Empty client or autoload workbook")
        active, self.verification = read_listings(self.config, autoload)
        issues = self._find_issues(client, self.verification.rows, active, source_rows=autoload)
        stats = self.verification.stats
        logging.info("Price coverage: project=%s xml=%s last_import=%s counts=%s",
                     self.config.project_name, self.verification.xml_status,
                     self.verification.last_import or "unknown", dict(stats))
        if issues:
            observations = [[i.avito.item_id, i.product.price, i.autoload.price, i.avito.price,
                             i.xml_price, i.match_category, i.product.row, i.autoload.row] for i in issues]
            logging.info("Issue observations: project=%s prices=%s", self.config.project_name,
                         json.dumps(observations, ensure_ascii=False, separators=(",", ":")))
        alerts, resolved = self._notify(issues, force_notify=force_notify)
        return RunSummary(sum(product.price is not None for product in client), len(autoload),
                          len(active), len(issues), alerts, resolved)

    def _find_issues(self, products: Sequence[Product], rows: Sequence[AutoloadRow],
                     active: Dict[str, AvitoItem], source_rows=None) -> List[Issue]:
        from .price_evidence import Evidence, specs
        from .variants import battery_matched_phone, network_model
        by_number = defaultdict(list)
        for row in rows:
            if row.ad_id in active and is_used_item(row):
                by_number[row.ad_id].append(row)
        review = self.verification
        missing = [active[n] for n in sorted(active) if len(by_number.get(n, [])) != 1]
        if missing and not review:
            logging.warning("Skipped %d unverified listings: listings=%s", len(missing),
                            json.dumps([(i.item_id, i.title, i.price) for i in missing[:5]],
                                       ensure_ascii=False, separators=(",", ":")))
        issues = []
        candidates = product_index(products)
        evidence = Evidence(rows if source_rows is None else source_rows, products, candidates, self.shifted)
        if review:
            for number, old in review.retained.items():
                matches = matching_client_products(old, candidates(old))
                prices = {p.price for p in matches}
                quote = next(iter(prices)) if len(prices) == 1 else None
                review.observations[number].update(
                    sheet=old.source_name, row=old.row, retained_price=old.price,
                    differs=old.price != active[number].price, client_candidate=quote,
                )
                review.stats["retained_difference"] += int(old.price != active[number].price)
        unmatched = 0
        unpriced = []
        for number, item in active.items():
            group = by_number.get(number, [])
            if len(group) != 1:
                if review and len(group) > 1:
                    review.hold(number, "duplicate_number")
                continue
            row = group[0]
            nearby = candidates(row)
            matches = matching_client_products(row, nearby)
            derived = ""
            model = network_model(row)
            if model:
                variant = replace(row, parameters=dict(row.parameters, model=model))
                specific = [p for p in candidates(variant)
                            if canonical_model(p.parameters.get("model")) == canonical_model(model)]
                if specific:
                    matches = [p for p in specific if semantic_product_matches(p, variant)]
                    derived = "network_title"
            if not matches and row.title.lower().startswith("macbook "):
                matches = evidence.notebook_matches(row, nearby)
                derived = "notebook_title"
            elif not matches and not model and normalized(row.parameters.get("vendor")) == "samsung":
                matches = evidence.galaxy_matches(row)
                derived = "galaxy_unknown_sim" if is_unknown(row.parameters.get("simconfig")) else "galaxy_title"
            if not matches and not model and row.parameters.get("akb"):
                matches = battery_matched_phone(row, nearby)
                derived = "battery_match"
            xml = review.prices.get(number) if review else None
            if matches:
                product = matches[0]
                if len({p.price for p in matches}) > 1:
                    category = "ambiguous_price"
                    product = replace(product, price=None)
                elif derived:
                    category = derived
                elif product_matches(product, row):
                    category = "exact"
                elif semantic_product_matches(product, row):
                    category = "equivalent"
                else:
                    category = "unknown_sim"
            else:
                unmatched += 1
                category = "unmatched"
                product = Product("autoload:" + number, "Автозагрузка", row.row,
                                  {"title": row.title or item.title}, None)

            if matches and product.price is None:
                unpriced.append("%s:%s" % (product.source_name, product.row))
            if review:
                review.stats[category] += 1
                if derived and category == derived and product.price is not None:
                    review.variant_matches[number] = {
                        "method": derived, "id": row.parameters.get("id"), "row": row.row,
                        "client": [product.source_name, product.row, product.price],
                        "prices": [row.price, xml, item.price],
                    }
                if product.price is None:
                    review.stats["no_client_price"] += 1
                    review.missing_client.add(number)
                    reason = category if category in {"ambiguous_price", "unmatched"} else "empty_price"
                    if reason == "empty_price":
                        review.stats[reason] += 1
                    review.client_gaps[number] = {
                        "reason": reason, "sheet": row.source_name, "row": row.row,
                        "id": row.parameters.get("id"), "title": item.title[:200],
                        "feed_title": row.title[:200], "feed_price": row.price,
                        "specs": specs(row.parameters),
                        "client_rows": [[p.source_name, p.row] for p in matches],
                        "source_reasons": sorted({p.missing_price_reason for p in matches if p.missing_price_reason}),
                    }
                    if reason in ("unmatched", "ambiguous_price"):
                        details = (evidence.missing(row, nearby) if reason == "unmatched"
                                   else evidence.conflict(row, matches))
                        review.client_gaps[number].update(details)
                        review.stats[details["detail"]] += 1
                        amount = evidence.reference_price(row, details)
                        if amount is not None and row.price is not None:
                            review.client_gaps[number]["reference_delta"] = amount - row.price
                            review.stats["reference_checked"] += 1
                            review.stats["reference_difference"] += int(amount != row.price)
                if xml != item.price and xml is not None:
                    review.stats["xml_gap"] += 1
            reasons = []
            if product.price is not None and row.price is not None and row.price != product.price:
                reasons.append("клиент и таблица отличаются" if review else
                               "цена не дошла из клиентской таблицы в автозагрузку")
            if xml is not None:
                if row.price is not None and row.price != xml:
                    reasons.append("таблица и XML отличаются")
                if xml != item.price:
                    reasons.append("XML и Авито отличаются")
            elif row.price is not None and row.price != item.price:
                reasons.append("таблица и Авито отличаются" if review else
                               "цена не дошла из автозагрузки в Авито")
            if reasons:
                issues.append(Issue("avito:" + number, product, row, item, tuple(reasons),
                                    match_category=category, xml_price=xml))
        if unmatched:
            logging.warning("%d listings without a confident client match", unmatched)
        if unpriced:
            logging.info("Found %d listings with a client row but no client price: %s", len(unpriced),
                         ", ".join(unpriced[:3]))
        return issues

    def _notify(self, issues: Sequence[Issue], force_notify: bool = False) -> Tuple[int, int]:
        if self.config.dry_run:
            return 0, 0
        # A scheduled check and a manually requested report can finish at the
        # same time.  Serialise only the state/update phase so they cannot
        # both read the same prior report and send duplicates.
        lock_path = self.config.state_path.with_suffix(self.config.state_path.suffix + ".lock")
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        with lock_path.open("a+") as lock:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            try:
                return self._notify_locked(issues, force_notify=force_notify)
            finally:
                fcntl.flock(lock.fileno(), fcntl.LOCK_UN)

    def _notify_locked(self, issues: Sequence[Issue], force_notify: bool = False) -> Tuple[int, int]:
        from .delivery import enqueue, flush

        state = load_state(self.config.state_path)
        current = now_utc()
        meta = state.setdefault("__monitor__", {})
        if not isinstance(meta, dict):
            raise MonitorError("Invalid project metadata")
        review = self.verification
        current_keys = {i.key for i in issues}
        health = []
        if review:
            previous_count = meta.get("coverage", {}).get("active")
            # Persist the peak during an incident, so the warning is not
            # forgotten on the very next successful scan with the same drop.
            baseline = meta.get("before_drop", previous_count)
            count = len(review.active)
            if baseline and baseline - count >= 10 and count <= baseline * 0.7:
                meta["before_drop"] = baseline
                health.append("Активных объявлений стало %d из %d. Проверьте охват." % (count, baseline))
            else:
                meta.pop("before_drop", None)
            meta["coverage"] = dict(review.stats)
            meta["unverified_numbers"] = review.gaps
            previous = meta.get("unverified_details", {}) if meta.get("account") == review.account else {}
            meta["account"] = review.account
            meta["unverified_details"] = review.track(previous, current.isoformat())
            meta["recovered_numbers"] = review.recovered
            meta["variant_matches"] = review.variant_matches
            meta["missing_client_details"] = review.client_gaps
            meta["missing_client_numbers"] = sorted(review.missing_client)
            meta["xml_status"] = review.xml_status
            meta["last_import"] = review.last_import
            if count and not review.rows and review.stats["second_hand"] < count:
                health.append("Не удалось подтвердить связь активных объявлений с таблицей.")
            if review.stats["xml_gap"] and review.last_import:
                try:
                    imported = parse_timestamp(review.last_import.replace("Z", "+00:00"))
                    if current - imported >= self.config.mismatch_grace:
                        health.append("Последний завершённый импорт %s МСК." % imported.astimezone(
                            timezone(timedelta(hours=3))).strftime("%d.%m %H:%M"))
                except ValueError:
                    logging.warning("Invalid import timestamp: %s", self.config.project_name)
        meta["last_checked_at"] = current.isoformat()
        meta["last_started_at"] = (self.started_at or current).isoformat()
        due = []
        for issue in issues:
            number = issue.avito.item_id if issue.avito else ""
            entry = state.get(issue.key)
            if not entry and number:
                legacy = [k for k in state if k not in ("__monitor__", issue.key)
                          and (k.endswith(":" + number) or k == "autoload:%s:avito-price" % number)]
                if legacy:
                    entries = [state.pop(k) for k in legacy]
                    entry = {"first_seen": min(v["first_seen"] for v in entries),
                             "notified": "true" if any(v.get("notified") == "true" for v in entries) else "false"}
            identity = ""
            if issue.autoload and issue.autoload.parameters.get("id"):
                p = issue.autoload.parameters
                identity = json.dumps([
                    review.account if review else "", p["id"],
                    [normalized(p.get(k, "")) for k in ("vendor", "model", "memorysize", "color", "simconfig", "ramsize")],
                    normalized(p.get("title", "")) if (not p.get("model") or issue.match_category in
                                                     {"network_title", "notebook_title"}) else "",
                ], ensure_ascii=False)
            migrated_conflict = review and number in review.corrected and entry and not entry.get("identity")
            if not entry or migrated_conflict or (identity and entry.get("identity") not in (None, identity)):
                entry = {"first_seen": current.isoformat(), "notified": "false"}
            if identity:
                entry["identity"] = identity
            if entry.get("paused_at"):
                pause = current - parse_timestamp(entry.pop("paused_at"))
                entry["first_seen"] = (parse_timestamp(entry["first_seen"]) + pause).isoformat()
            entry.pop("absent", None)
            entry["client_gap"] = bool(issue.autoload and issue.product.price is not None
                                       and issue.product.price != issue.autoload.price)
            entry["xml_gap"] = bool(issue.autoload and issue.avito and issue.xml_price is not None
                                    and (issue.xml_price != issue.avito.price or issue.xml_price != issue.autoload.price))
            state[issue.key] = entry
            elapsed = current - parse_timestamp(entry["first_seen"])
            if force_notify or entry.get("notified") == "true" or elapsed >= self.config.mismatch_grace:
                due.append(issue)

        resolved = 0
        held = []
        for key in list(state):
            if key == "__monitor__" or key in current_keys:
                continue
            entry = state[key]
            if review:
                number = key.rsplit(":", 1)[-1]
                absent = number not in review.active
                incomplete = review.stats["incomplete"] or not review.active or meta.get("before_drop")
                if absent and not incomplete:
                    entry["absent"] = entry.get("absent", 0) + 1
                else:
                    entry.pop("absent", None)
                if (number in review.uncertain
                        or (number in review.missing_client and entry.get("client_gap", True))
                        or (number in review.active and entry.get("xml_gap") and number not in review.prices)
                        or (absent and (incomplete or entry["absent"] < 2))):
                    entry.setdefault("paused_at", current.isoformat())
                    if entry.get("notified") == "true":
                        held.append(number)
                    continue
            if entry.get("notified") == "true" and (not review or number in review.active):
                resolved += 1
            del state[key]

        if held:
            health.append("Не удалось перепроверить %d прежних позиций. Примеры №%s." % (
                len(held), ", №".join(sorted(held)[:5])))
        mentions = " ".join(dict.fromkeys(
            tag for tag in os.getenv("ALERT_MENTIONS", "").split()
            if re.fullmatch(r"@[A-Za-z0-9_]{5,32}", tag)
        ))
        signature = issue_signature(due) + "|" + mentions if due else "ok"
        if health:
            signature += "|" + "|".join(health)
        last = meta.get("last_digest_at")
        manual = force_notify and (not last or current - parse_timestamp(last) >= timedelta(minutes=5))
        pending = meta.get("outbox")
        if due or health:
            fresh = manual or (morning_report_due(meta, current) and not pending)
            if (pending or fresh or signature != meta.get("report_signature")
                    or meta.get("report_format_version") != "3" or not report_message_ids(meta)):
                messages = issue_digests(self.config.project_name, due, self.config.mismatch_grace, current,
                                         mentions=mentions) if due else []
                if health:
                    warning = "🏪 <b>%s</b>\n⚠️ %s" % (
                        html.escape(self.config.project_name), "\n".join(map(html.escape, health)))
                    if messages and len(messages[0]) + len(warning) + 2 < 3900:
                        messages[0] += "\n\n" + warning
                    else:
                        messages.append(warning)
                enqueue(meta, messages, signature, [i.key for i in due], fresh, current)
        elif pending or report_message_ids(meta):
            enqueue(meta, [], "ok", [], False, current)
        else:
            meta["report_signature"] = "ok"
            for field in ("report_messages", "last_digest_at", "report_message_ids", "report_message_id"):
                meta.pop(field, None)
        # Commit observations and pending intent before the first network write.
        save_state(self.config.state_path, state)
        return flush(self.config, state), resolved
