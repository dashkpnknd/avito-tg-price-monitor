"""Conservative comparisons for fields that move between title and columns."""
import re
from dataclasses import replace

from .monitor import canonical_memory, normalized, semantic_product_matches


def network(title):
    markers = set(re.findall(r"(?<!\w)([45]G|LTE)(?!\w)", title.upper()))
    if markers == {"LTE"}:
        return "4G"
    return next(iter(markers)) if len(markers) == 1 else ""


def network_model(row):
    """Only take a network suffix immediately following the structured model."""
    f = row.parameters
    model = f.get("model", "")
    if not model or network(model) or not f.get("memorysize") or not network(row.title):
        return None
    prefix = row.title.split(",")[0].strip()
    match = re.fullmatch(r"(.+?)\s+(4G|5G|LTE)", prefix, re.I)
    if not match or normalized(match[1]) not in {
        normalized(model), normalized(f.get("vendor", "") + model)
    }:
        return None
    return model + " " + match[2]


def notebook_pair(row):
    pair = re.search(r" (?P<ram>\d+)/(?P<space>\d+)(?P<unit>Gb|Tb|ГБ|ТБ)? ", row.title, re.I)
    if pair and row.title.lower().startswith("macbook "):
        return pair["ram"] + "gb", canonical_memory(pair["space"] + (pair["unit"] or "gb"))
    return None


def notebook_fields(row):
    """Accept an explicit RAM/SSD pair only on a structured MacBook record."""
    f = row.parameters
    if normalized(f.get("category")) != "ноутбуки" or normalized(f.get("vendor")) != "apple":
        return None
    model = re.fullmatch(r"(MacBook (?:Air|Pro) \d+) \(20\d\d\)", f.get("model", ""), re.I)
    if not model or not f.get("color"):
        return None
    match = re.fullmatch(re.escape(model[1]) + r" (M\d+(?: Pro| Max)?) (\d+)/(\d+)(Gb|Tb|ГБ|ТБ)? (.+)",
                         row.title, re.I)
    if not match:
        return None
    chip, ram, storage, unit, finish = match.groups()
    for name in ("processor", "processormodel", "cpu"):
        stated = re.search(r"\bM\d+(?: Pro| Max)?\b", f.get(name, ""), re.I)
        if stated and normalized(stated.group()) != normalized(chip):
            return None
    color = {"spacegrey": "серый", "spacegray": "серый", "silver": "серебристый",
             "spaceblack": "чёрный"}.get(normalized(finish))
    if not color or normalized(color) != normalized(f["color"]):
        return None
    if canonical_memory(f.get("ramsize")) not in (ram, ram + "gb"):
        return None
    size = canonical_memory(storage + (unit or "gb"))
    for name in ("memorysize", "ssdsize", "ssdcapacity", "hddsize", "storage", "storagesize"):
        raw = f.get(name, "")
        # A separate HDD column often says that the laptop has no HDD.
        if name == "hddsize" and normalized(raw) in ("нет", "0", "0гб", "безhdd", "отсутствует"):
            continue
        if raw and canonical_memory(raw) not in (size, size[:-2]):
            return None
    return dict(model=normalized(f["model"]), chip=normalized(chip), ramsize=ram + "gb",
                memorysize=size, color=normalized(color))


def mixed_template_matches(product, row):
    """An empty phone-only field may be absent from another category."""
    data = dict(row.parameters)
    for name in ("simconfig", "akb", "devicehistory", "screencondition", "casecondition"):
        if not product.parameters.get(name) and not data.get(name):
            data[name] = ""
    return semantic_product_matches(product, replace(row, parameters=data))


def battery_matched_phone(row, products):
    """Match a used handset only with the same battery and explicit condition."""
    f = row.parameters
    if (normalized(f.get("condition")) != "бу" or not re.fullmatch(r"(?:[1-9]\d?|100)\s*%?", f.get("akb", ""))
            or not f.get("devicehistory") or not f.get("simconfig")):
        return []
    required = ("condition", "model", "memorysize", "ramsize", "color", "simconfig", "akb", "devicehistory")
    matched = [p for p in products if all(p.parameters.get(k) for k in required)
               and mixed_template_matches(p, row)]
    return matched if len(matched) == 1 else []


def notebook_products(row, products, fields):
    """A title may supply missing storage, but never override contradictory fields."""
    expanded = dict(row.parameters, memorysize=fields["memorysize"], ramsize=fields["ramsize"])
    result = []
    for p in products:
        if not all(p.parameters.get(k) for k in ("model", "memorysize", "ramsize", "color", "condition")):
            continue
        if normalized(p.parameters["model"]) != fields["model"]:
            continue
        if mixed_template_matches(p, replace(row, parameters=expanded)):
            result.append(p)
    return result if len(result) == 1 else []
