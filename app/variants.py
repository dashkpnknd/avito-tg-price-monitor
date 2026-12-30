"""Conservative comparisons for fields that move between title and columns."""
import re
from dataclasses import replace

from .monitor import canonical_memory, is_unknown, normalized, semantic_product_matches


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


def galaxy_title_match(row, products):
    """Require the full branded client model in Title and a unique configuration."""
    f = row.parameters
    title = normalized(row.title)
    if (normalized(f.get("vendor")) != "samsung" or normalized(f.get("category")) != "телефоны"
            or not re.fullmatch(r"samsungs\d{2}(?:ultra|fe|plus|\+)?", title)
            or normalized(f.get("model")) != "galaxy" + title[len("samsung"):]):
        return []
    required = ("memorysize", "ramsize", "color", "condition", "simconfig")
    if normalized(f.get("condition")) == "бу":
        required += ("devicehistory", "casecondition", "screencondition")
    if not all(f.get(k) for k in required):
        return []
    matches = []
    for p in products:
        # Also count competing spellings of the same model. A title must
        # never break a tie between otherwise identical configurations.
        candidate = replace(row, parameters=dict(f, model=p.parameters["model"]))
        if semantic_product_matches(p, candidate, allow_unknown_sim=is_unknown(f["simconfig"])):
            matches.append(p)
    if len(matches) != 1:
        return []
    data = matches[0].parameters
    if (normalized(data["model"]) != title or not all(data.get(k) for k in required)
            or is_unknown(data["simconfig"])):
        return []
    return matches


def missing_case_reference(row, products):
    """A blank case cell never confirms the declared condition of a used phone."""
    f = row.parameters
    if (normalized(f.get("casecondition")) != "бездефектов" or not f.get("screencondition")
            or is_unknown(f.get("simconfig"))):
        return None
    relaxed = replace(row, parameters=dict(f, casecondition=""))
    hits = battery_matched_phone(relaxed, products)
    if hits and hits[0].parameters.get("screencondition") and "casecondition" in hits[0].parameters:
        return hits[0]
    return None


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
