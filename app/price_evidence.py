"""Secondary evidence for review only. Never return a Product or a trusted quote."""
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
