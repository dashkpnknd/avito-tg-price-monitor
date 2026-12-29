"""Read-only account, feed and listing verification for the price monitor."""
from __future__ import annotations

import ipaddress
import logging
import re
import socket
import time
import xml.etree.ElementTree as ET
from collections import Counter, defaultdict
from dataclasses import dataclass, field, replace
from http.client import HTTPException
from typing import Dict, List, Set
from urllib.parse import urlencode, urlsplit
from urllib.request import build_opener, HTTPRedirectHandler, Request

from .monitor import (
    AVITO_API, AutoloadRow, MonitorError, avito_json, canonical_parameter,
    fetch_active_avito_items, get_avito_token, is_unknown, is_used_item, parse_price,
)


@dataclass
class Verification:
    rows: List[AutoloadRow] = field(default_factory=list)
    prices: Dict[str, int] = field(default_factory=dict)
    stats: Counter = field(default_factory=Counter)
    uncertain: Set[str] = field(default_factory=set)
    active: Set[str] = field(default_factory=set)
    missing_client: Set[str] = field(default_factory=set)
    corrected: Set[str] = field(default_factory=set)
    gaps: Dict[str, List[str]] = field(default_factory=dict)
    account: str = ""
    xml_status: str = "unavailable"
    last_import: str = ""

    def hold(self, number, reason):
        self.uncertain.add(number)
        self.gaps.setdefault(reason, []).append(number)
        self.stats[reason] += 1


def resolve_batch(headers, values, reverse):
    """No implicit first hit. A missing or ambiguous relation is not evidence."""
    values = list(dict.fromkeys(values))
    result = defaultdict(set)
    endpoint = "ad_ids" if reverse else "avito_ids"
    for start in range(0, len(values), 100):
        batch = values[start:start + 100]
        if start:
            time.sleep(1)
        url = AVITO_API + "/autoload/v2/items/" + endpoint + "?" + urlencode({"query": ",".join(batch)})
        items = avito_json(url, headers).get("items")
        if not isinstance(items, list):
            raise MonitorError("Invalid autoload mapping response")
        for item in items:
            if not isinstance(item, dict):
                raise MonitorError("Invalid autoload mapping")
            name = str(item.get("ad_id") or "").strip()
            number = str(item.get("avito_id") or "")
            if not name or not number.isdecimal() or int(number) < 1:
                continue
            key, value = (number, name) if reverse else (name, number)
            if key in batch:
                result[key].add(value)
    return result


def _check_feed_url(url):
    parsed = urlsplit(url)
    if (parsed.scheme not in {"https", "http"} or not parsed.hostname
            or parsed.username or parsed.password or parsed.fragment
            or parsed.port not in (None, 80, 443)):
        raise MonitorError("Unsupported price feed")
    # The URL is provided by the account profile. Never forward API credentials.
    addresses = socket.getaddrinfo(parsed.hostname, parsed.port, type=socket.SOCK_STREAM)
    if not addresses or any(not ipaddress.ip_address(a[4][0]).is_global for a in addresses):
        raise MonitorError("Non-public price feed")


class FeedRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        _check_feed_url(newurl)
        if req.type == "https" and urlsplit(newurl).scheme != "https":
            raise MonitorError("Insecure feed redirect")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def read_xml(body):
    if re.search(br"<!DOCTYPE|<!ENTITY", body, re.I):
        raise MonitorError("Unsupported XML declaration")
    root = ET.fromstring(body)
    if root.tag != "Ads":
        raise MonitorError("Invalid feed root")
    records = defaultdict(list)
    for ad in root.findall("Ad"):
        identity = (ad.findtext("Id") or "").strip()
        if identity:
            records[identity].append({
                k.lower(): (ad.findtext(k) or "").strip()
                for k in ("Price", "Model", "Color", "MemorySize", "SimConfig", "RamSize")
            })
    if not records:
        raise MonitorError("No Id in published feed")
    return records


def published_feed(headers):
    profile = avito_json(AVITO_API + "/autoload/v2/profile", headers)
    feeds = profile.get("feeds_data")
    if profile.get("autoload_enabled") is not True:
        return None, "disabled"
    if not isinstance(feeds, list) or len(feeds) != 1 or not isinstance(feeds[0], dict):
        return None, "ambiguous"
    url = feeds[0].get("feed_url")
    if not isinstance(url, str):
        raise MonitorError("No price feed URL")
    _check_feed_url(url)
    limit = 64 * 1024 * 1024
    request = Request(url, headers={"Cache-Control": "no-cache"})
    with build_opener(FeedRedirect()).open(request, timeout=30) as response:
        payload = response.read(limit + 1)
    if len(payload) > limit:
        raise MonitorError("Price feed too large")
    return read_xml(payload), urlsplit(url).scheme


def compatible(row, xml):
    for name in ("model", "memorysize", "simconfig", "color", "ramsize"):
        left = row.parameters.get(name, "")
        right = xml.get(name, "")
        if not left or not right or is_unknown(left) or is_unknown(right):
            continue
        model, vendor = row.parameters.get("model", ""), row.parameters.get("vendor", "")
        if canonical_parameter(name, left, model, vendor) != canonical_parameter(name, right, model, vendor):
            return False
    return True


def verify(rows, active, reverse, forward, xml=None):
    """Join on account-scoped Id. G/H are diagnostics only, never join keys."""
    out = Verification(active=set(active))
    out.stats["active"] = len(active)
    out.stats["incomplete"] = getattr(active, "incomplete", 0)
    by_id = defaultdict(list)
    references = Counter()
    for row in rows:
        identity = row.parameters.get("id", "").strip()
        if identity:
            by_id[identity].append(row)
        if row.ad_id in active:
            references[row.ad_id] += 1
    out.stats["duplicate_numbers"] = sum(count > 1 for count in references.values())
    for number in active:
        keys = reverse.get(number, set())
        if len(keys) != 1:
            out.hold(number, "ambiguous_api" if keys else "no_api_id")
            continue
        identity = next(iter(keys))
        if forward.get(identity) != {number}:
            out.hold(number, "reverse_conflict")
            continue
        matches = by_id.get(identity, [])
        if len(matches) != 1:
            out.hold(number, "duplicate_id" if matches else "no_row")
            continue
        row = matches[0]
        if not is_used_item(row):
            out.stats["second_hand"] += 1
            continue
        if row.ad_id != number or references[number] > 1:
            out.corrected.add(number)
        if row.ad_id != number:
            out.stats["stale_number" if row.ad_id else "blank_number"] += 1
        if row.parameters.get("avitoid") and row.ad_id != number:
            out.hold(number, "technical_conflict")
            continue
        if xml is not None:
            docs = xml.get(identity, [])
            if len(docs) != 1:
                out.hold(number, "duplicate_xml" if docs else "missing_xml")
                continue
            if not compatible(row, docs[0]):
                out.hold(number, "variant_conflict")
                continue
            price = parse_price(docs[0].get("price"))
            if price is None:
                out.hold(number, "unpriced_xml")
                continue
            out.prices[number] = price
        if row.price is None:
            out.hold(number, "unpriced_row")
            continue
        out.rows.append(replace(row, ad_id=number, url=active[number].url))
    out.stats["verified"] = len(out.rows)
    out.stats["unverified"] = len(out.uncertain)
    return out


def read_listings(config, rows):
    headers = {"Authorization": "Bearer " + get_avito_token(config)}
    account = str(avito_json(AVITO_API + "/core/v1/accounts/self", headers).get("id") or "")
    if not account.isdecimal():
        raise MonitorError("Invalid Avito account")
    active = fetch_active_avito_items(config, headers)
    reverse = resolve_batch(headers, sorted(active), True)
    ids = {next(iter(keys)) for keys in reverse.values() if len(keys) == 1}
    valid = sorted(i for i in ids if "," not in i and len(i) <= 128 and i.isprintable())
    forward = resolve_batch(headers, valid, False)
    try:
        docs, status = published_feed(headers)
    except (OSError, HTTPException, ValueError, ET.ParseError, MonitorError):
        docs, status = None, "unavailable"
    result = verify(rows, active, reverse, forward, docs)
    result.account = account
    result.xml_status = status
    try:
        reports = avito_json(AVITO_API + "/autoload/v2/reports", headers).get("reports") or []
        result.last_import = next((str(r["finished_at"]) for r in reports
                                   if isinstance(r, dict) and r.get("finished_at")), "")
    except MonitorError:
        logging.warning("Import history unavailable for %s", config.project_name)
    return active, result
