"""Replay a reduced audit snapshot offline, without configuration or any IO to services."""
import json
import sys
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app import bindings, monitor as m


def check(snapshot):
    active = {n: m.AvitoItem(n, "", price, "active", "") for n, price in snapshot["active"].items()}
    reverse, forward, docs, rows, clients = {}, {}, {}, [], {}
    for record in snapshot["rows"]:
        key, n = record["feed_id"], record["api"]
        reverse.setdefault(n, set()).add(key)
        forward.setdefault(key, set()).add(n)
        sku = dict(zip(("model", "memorysize", "color", "simconfig", "ramsize"), record["sku"]))
        docs.setdefault(key, []).append(dict(sku, price=str(record["xml_price"])))
        rows.append(m.AutoloadRow(record["tab"], record["row"], dict(sku, id=key),
                                  record["feed_price"], record["number"], ""))
        if "телефон" in record["tab"].lower():
            index = record["client_row"]
            # Several horizontal product blocks can share a row number.
            clients[index, tuple(record["sku"])] = m.Product(str(index), "Телефоны", index, sku, record["client_price"])
        if not record["client_price"] == record["feed_price"] == record["xml_price"] == active[n].price:
            raise ValueError("Price mismatch in the baseline")
    service = m.Monitor(None)

    def simulate():
        v = service.verification = bindings.verify(rows, active, reverse, forward, docs)
        phones = [r for r in v.rows if "телефон" in r.source_name.lower()]
        issues = service._find_issues(list(clients.values()), phones, {r.ad_id: active[r.ad_id] for r in phones})
        return v, issues

    verified, issues = simulate()
    if issues or verified.missing_client or len(verified.rows) != len(snapshot["rows"]):
        raise ValueError("Baseline verification failed")
    numbers = {r.ad_id for r in verified.rows}
    if not all(record[0] in numbers for record in snapshot["report"]):
        raise ValueError("A previous false positive was skipped")
    for number, price in snapshot["skipped_at_send"].items():
        if number not in numbers or active[number].price != price:
            raise ValueError("A paired listing was skipped")
    print("active", len(active), "verified", len(numbers), "unverified", len(verified.uncertain),
          "old alerts checked", len(snapshot["report"]), "false positives", len(issues))
    focus = next(iter(snapshot["skipped_at_send"]))
    active[focus] = m.replace(active[focus], price=active[focus].price + 100)
    _, issues = simulate()
    if [x.avito.item_id for x in issues] != [focus]:
        raise ValueError("The controlled price difference was not isolated")
    print("injected changes 1, detected 1")


if __name__ == "__main__":
    with patch("socket.socket", side_effect=AssertionError("network disabled")):
        check(json.loads(Path(sys.argv[1]).read_text(encoding="utf-8")))
