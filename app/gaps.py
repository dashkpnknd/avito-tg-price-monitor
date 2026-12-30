"""Private, read-only view of the last completed project checks."""
import html
import re
from collections import Counter
from datetime import timedelta, timezone

from .monitor import FIELD_LABELS, format_price, load_state, parse_timestamp

LABELS = {
    "empty_price": "В прайсе нет цены",
    "ambiguous_price": "Несколько цен",
    "conflicting_prices": "Несколько цен",
    "no_matching_model_or_title": "Нет точной модели или названия",
    "variant_or_ambiguity": "Не подтверждена комплектация",
    "condition_conflict": "Разное состояние товара",
    "title_variant": "Другая версия или комплектация",
    "storage_missing": "Нет такого объёма памяти",
    "ram_missing": "Нет такого объёма ОЗУ при этой памяти",
    "unlabelled_columns": "Кандидат в D/E без заголовков",
    "notebook_model_missing": "Модель ноутбука с этим годом не найдена в поле Model",
    "missing_case": "В прайсе не указано состояние корпуса",
}
FIELDS = dict(FIELD_LABELS, condition="Состояние", devicehistory="Активация",
              screencondition="Экран", casecondition="Корпус", vendor="Бренд")


def reason(gap):
    key = gap.get("detail", gap.get("reason"))
    return LABELS.get(key, "Нет подтверждённой цены")


def explain(gap):
    """Produce plain text. The caller must escape it for the target surface."""
    lines = [reason(gap)]
    if gap.get("source_reasons"):
        lines.append(", ".join(gap["source_reasons"]))
    if gap.get("options"):
        lines.append(" / ".join("стр. %s — %s" % (j, format_price(price))
                                for _, j, price in gap["options"][:4]))
    elif gap.get("client_rows"):
        lines.append(", ".join("%s, стр. %s" % tuple(r) for r in gap["client_rows"][:3]))
    if gap.get("aligned_row"):
        tab, line, price = gap["aligned_row"]
        lines.append("По соседним строкам возможна стр. %s — %s" % (line, format_price(price)))
    if gap.get("case_reference"):
        tab, line, price = gap["case_reference"]
        lines.append("АКБ и экран совпадают. %s, стр. %s — %s" %
                     (tab, line, format_price(price) if price else "цена не указана"))
    if gap.get("detail") == "notebook_model_missing":
        lines.append("Выгрузка — " + gap["specs"]["model"])
    for candidate in gap.get("candidates", [])[:2]:
        lines.append("%s, стр. %s — %s" % (candidate["tab"], candidate["row"],
                     format_price(candidate["unconfirmed_price"]) if candidate["unconfirmed_price"] else "пусто"))
    if "reference_delta" in gap:
        lines.append("Разница с выгрузкой %+d ₽. Цена не подтверждена." % gap["reference_delta"])
    if gap.get("available"):
        kind = "Объём памяти" if gap["detail"] == "storage_missing" else "ОЗУ"
        lines.append(kind + " в прайсе — " + ", ".join(x.replace("gb", " ГБ") for x in gap["available"][:8]))
    for near in gap.get("nearby_rows", [])[:1]:
        fields = near["differences"]
        if near.get("price") and gap.get("title_pair"):
            lines.append("Для проверки — %s, стр. %s, %s. Цена не подтверждена." %
                         (near["sheet"], near["row"], format_price(near["price"])))
        if fields:
            diffs = ["%s «%s» → «%s»" % (FIELDS.get(k, k), fields[k][0] or "пусто", fields[k][1] or "пусто")
                     for k in sorted(fields, key=lambda k: k != "condition")]
            lines.append("Кандидат %s, стр. %s. %s" % (near["sheet"], near["row"], ", ".join(diffs)))
        elif not gap.get("title_pair"):
            lines.append("Кандидат %s, стр. %s. Недостаточно данных для выбора." %
                         (near["sheet"], near["row"]))
    if gap.get("other_titles"):
        lines.append("В прайсе есть " + " / ".join(dict.fromkeys(r[2] for r in gap["other_titles"][:2])))
    return "\n".join(lines)


def safe(text, limit):
    value = re.sub(r"https?://\S+", "[ссылка]", str(text), flags=re.I)
    return html.escape(value[:limit], quote=False)


def page(configs, action):
    """Fixed callback grammar. A callback can never supply a file path."""
    match = re.fullmatch(r"gaps:(\d{1,4}):(\d{1,5})", action)
    if not match or int(match[1]) >= len(configs):
        buttons = []
        total = 0
        for index, config in enumerate(configs):
            meta = load_state(config.state_path).get("__monitor__", {})
            count = len(meta.get("missing_client_details", {}))
            if count:
                total += count
                buttons.append([{"text": "%s · %d" % (config.project_name[:45], count),
                                 "callback_data": "gaps:%d:0" % index}])
        return ("<b>Без подтверждённой клиентской цены · %d</b>\n"
                "Последние сохранённые проверки по проектам." % total, {"inline_keyboard": buttons})
    index, number = map(int, match.groups())
    config = configs[index]
    meta = load_state(config.state_path).get("__monitor__", {})
    entries = sorted(meta.get("missing_client_details", {}).items(),
                     key=lambda kv: (reason(kv[1]), kv[1]["row"], kv[0]))
    pages = max(1, (len(entries) + 3) // 4)
    number = min(number, pages - 1)
    stamp = meta.get("last_checked_at")
    when = parse_timestamp(stamp).astimezone(timezone(timedelta(hours=3))).strftime("%d.%m %H:%M МСК") if stamp else ""
    lines = ["<b>%s</b> · %s · %d/%d" % (safe(config.project_name, 60), when, number+1, pages)]
    counts = Counter(reason(gap) for _, gap in entries)
    lines.append(" · ".join("%s — %d" % pair for pair in counts.items()))
    for n, gap in entries[number*4:number*4+4]:
        title = gap.get("feed_title") or gap["title"]
        params = gap.get("specs", {})
        if params.get("ramsize") and params.get("memorysize"):
            title += " · ОЗУ " + params["ramsize"] + " · " + params.get("color", "")
        amount = " · " + format_price(gap["feed_price"]) if gap.get("feed_price") else ""
        lines.append("\n<b>№%s · %s</b>\nВыгрузка, стр. %d%s\n%s" % (
            safe(n, 20), safe(title, 95), gap["row"], amount, safe(explain(gap), 360)))
    nav = [{"text": title, "callback_data": "gaps:%d:%d" % (index, destination)}
           for destination, title in ((number - 1, "←"), (number + 1, "→")) if 0 <= destination < pages]
    return "\n".join(lines), {"inline_keyboard": ([nav] if nav else []) + [
        [{"text": "К проектам", "callback_data": "gaps"}]]}
