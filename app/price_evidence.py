"""Index project variants and keep secondary evidence separate from trusted prices."""
import re

from .monitor import canonical_memory, cell, header_name, normalized, parse_price


def notebook_key(title):
    # The unlabelled list omits CPU/GPU core counts. Even a unique result
    # here does not prove that the two configurations are identical.
    text = " ".join(title.casefold().replace("сitrus", "citrus").split())
    text = re.sub(r"\s+\d+c\s+\d+g$", "", text)
    text = re.sub(r"\((20\d\d),\s*(m\d+(?: pro| max)?)\)\s*", r"\2 \1 ", text)
    text = text.replace("13 neo (2026)", "neo 13 2026").replace("neo 13 a18 pro ", "neo 13 ")
    match = re.fullmatch(
        r"macbook ((?:air|pro|neo) \d{2}(?: m\d+(?: pro| max)?)? 20\d\d) "
        r"(\d+)/(\d+)(gb|tb|гб|тб)? ([a-z ]+)", text,
    )
    if not match:
        return None
    model, ram, storage, unit, color = match.groups()
    if color == "space black":
        color = "black"
    return model, ram, canonical_memory(storage + (unit or "gb")), color


def shifted_notebooks(tab, rows):
    """Recognise an empty Title/Price template and a separate unlabelled block."""
    if not rows or [header_name(cell(rows[0], i)) for i in range(2)] != ["title", "price"]:
        return {}
    result = {}
    for number, row in enumerate(rows, 1):
        if (number > 1 and (cell(row, 0) or cell(row, 1))) or cell(row, 2) or any(row[5:]):
            return {}
        title, amount = cell(row, 3), cell(row, 4)
        if not title and not amount:
            continue
        key = notebook_key(title)
        price = parse_price(amount)
        if not key or (amount and price is None):
            return {}
        result.setdefault(key, []).append({"tab": tab, "row": number, "columns": "D/E",
                                          "title": title, "unconfirmed_price": price})
    return result


def client_gap(row, products, shifted):
    candidates = shifted.get(notebook_key(row.title), []) if row.title.lower().startswith("macbook ") else []
    if candidates:
        return {"detail": "unlabelled_columns", "candidates": candidates}
    model = normalized(row.parameters.get("model"))
    same = [p for p in products if model and normalized(p.parameters.get("model")) == model]
    if not same:
        return {"detail": "no_matching_model_or_title"}
    return {"detail": "variant_or_ambiguity", "same_model_count": len(same)}


def _model(value):
    """Candidate discovery only. Do not equate models in the price matcher."""
    return re.sub(r"^(?:samsung(?:galaxy)?|galaxy|google|apple|xiaomi)", "", normalized(value))


def specs(data):
    return {key: data.get(key, "") for key in
            ("model", "memorysize", "ramsize", "color", "simconfig", "condition", "devicehistory", "akb",
             "screencondition", "casecondition", "vendor", "category", "ssdsize", "ssdcapacity",
             "hddsize", "storage", "storagesize", "processor", "processormodel", "cpu")}


class Evidence:
    def __init__(self, rows, products, lookup, shifted):
        from collections import defaultdict
        from .variants import notebook_fields

        self.shifted = shifted
        self.lookup = lookup
        self.by_line = defaultdict(list)
        self.by_model = defaultdict(list)
        self.titles = []
        self.notebooks = defaultdict(set)
        self.shifted_titles = defaultdict(set)
        self.blocks = {}
        for row in rows:
            self.by_line[row.source_name, row.row].append(row)
            if shifted and row.title.lower().startswith("macbook "):
                self.shifted_titles[notebook_key(row.title)].add(normalized(row.title))
            fields = notebook_fields(row)
            if fields:
                self.notebooks[self._notebook_key(fields)].add(fields["chip"])
        for p in products:
            if p.parameters.get("model"):
                self.by_model[_model(p.parameters["model"])].append(p)
            if p.title:
                self.titles.append(p)

    @staticmethod
    def _notebook_key(fields):
        return tuple(fields[k] for k in ("model", "ramsize", "memorysize", "color"))

    def notebook_matches(self, row, nearby):
        from .variants import notebook_fields, notebook_products
        fields = notebook_fields(row)
        if not fields or self.notebooks[self._notebook_key(fields)] != {fields["chip"]}:
            return []
        return notebook_products(row, nearby, fields)

    def galaxy_matches(self, row):
        from .variants import galaxy_title_match
        return galaxy_title_match(row, self.by_model.get(_model(row.parameters.get("model")), []))

    def reference_price(self, row, detail):
        if "case_reference" in detail:
            return detail["case_reference"][2]
        if "aligned_row" in detail:
            return detail["aligned_row"][2]
        references = detail.get("candidates", [])
        if len(references) == 1 and len(self.shifted_titles[notebook_key(row.title)]) == 1:
            return references[0]["unconfirmed_price"]
        return None

    def _strict_rows(self, tab, line):
        from .monitor import product_matches
        key = tab, line
        if key not in self.blocks:
            group = self.by_line.get(key, [])
            self.blocks[key] = ([p for p in self.lookup(group[0]) if product_matches(p, group[0])]
                                if len(group) == 1 else [])
        return self.blocks[key]

    def _aligned(self, row, product):
        # Look for a contiguous sequence of exact configurations, bounded on
        # BOTH sides by three unambiguous rows. Prices play no role here.
        for direction in (-1, 1):
            anchors = 0
            for step in range(1, 41):
                delta = direction * step
                options = self._strict_rows(row.source_name, row.row + delta)
                if sum(p.source_name == product.source_name and p.row == product.row + delta
                       for p in options) != 1:
                    return False
                anchors = anchors + 1 if len(options) == 1 else 0
                if anchors >= 3:
                    break
            else:
                return False
        return True

    def conflict(self, row, matches):
        from .variants import network
        # Gaps from inferred fields need their own evidence: do not infer
        # row order if the cell values themselves do not match strictly.
        strict = self._strict_rows(row.source_name, row.row)
        options = [p for p in matches if p in strict and self._aligned(row, p)]
        detail = {
            "detail": "conflicting_prices",
            "options": [[p.source_name, p.row, p.price] for p in matches],
            "network": network(row.title),
        }
        if len(options) == 1:
            p = options[0]
            detail["aligned_row"] = [p.source_name, p.row, p.price]
        return detail

    def missing(self, row, nearby):
        from .variants import missing_case_reference, notebook_pair
        info = client_gap(row, nearby, self.shifted)
        if info.get("candidates"):
            return info
        fields = specs(row.parameters)
        model = _model(fields["model"])
        similar = self.by_model.get(model, [])
        if similar:
            pair = notebook_pair(row)
            if pair:
                # The title still identifies useful candidates even if a
                # conflicting structured field prevented a trusted match.
                fields["ramsize"], fields["memorysize"] = pair
                info["title_pair"] = pair
            sizes = {canonical_memory(p.parameters.get("memorysize")) for p in similar}
            storage = canonical_memory(fields["memorysize"])
            if storage and storage not in sizes and "" not in sizes:
                info.update(detail="storage_missing", available=sorted(sizes))
                return info
            same_size = [p for p in similar if canonical_memory(p.parameters.get("memorysize")) == storage]
            if fields["akb"]:
                same_battery = [p for p in same_size if p.parameters.get("akb") == fields["akb"]]
                if same_battery:
                    same_size = same_battery
            ram = canonical_memory(fields["ramsize"])
            available = {canonical_memory(p.parameters.get("ramsize")) for p in same_size}
            if same_size:
                info["detail"] = "variant_or_ambiguity"
                if ram and available and "" not in available and ram not in available:
                    info.update(detail="ram_missing", available=sorted(available))
                info["nearby_rows"] = self._nearby(fields, same_size)
                if len(same_size) == 1:
                    ref = missing_case_reference(row, same_size)
                    if ref:
                        info.update(detail="missing_case", case_reference=[ref.source_name, ref.row, ref.price])
                if fields["condition"] and all(
                    p.parameters.get("condition") and normalized(p.parameters["condition"]) != normalized(fields["condition"])
                    for p in same_size
                ):
                    info["condition_conflict"] = True
                    info["detail"] = "condition_conflict"
            return info
        # Keep nearby title variants visible without accepting another screen
        # size, revision, kit, or band as a substitute.
        tokens = row.title.split()
        if notebook_pair(row) and model:
            info.update(detail="notebook_model_missing", title_pair=notebook_pair(row))
            return info
        if len(tokens) >= 3:
            prefix = normalized(" ".join(tokens[:3]))
            titles = [p for p in self.titles if prefix and normalized(p.title).startswith(prefix)]
            if not titles and normalized(row.title).startswith("ipad"):
                titles = [p for p in self.titles if "ipad" in normalized(p.title)]
                family = normalized(" ".join(tokens[:2]))
                titles.sort(key=lambda p: family not in normalized(p.title))
            if titles:
                info.update(detail="title_variant", other_titles=[
                    [p.source_name, p.row, p.title[:100]] for p in titles[:6]])
        return info

    @staticmethod
    def _nearby(fields, products):
        from .monitor import canonical_parameter
        options = []
        for p in products:
            diffs = {k: [v, p.parameters.get(k, "")] for k, v in fields.items()
                     if (k in p.parameters or k == "akb" and v)
                     and canonical_parameter(k, v) != canonical_parameter(k, p.parameters.get(k, ""))}
            options.append({"sheet": p.source_name, "row": p.row, "differences": diffs,
                            "price": p.price, "fields": {k: v for k, v in p.parameters.items() if k in fields}})
        return sorted(options, key=lambda x: len(x["differences"]))[:3]
