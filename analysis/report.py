"""Self-contained, offline HTML and a matching plain-text summary."""
import re
from collections import Counter
from datetime import date
from html import escape
from pathlib import Path

from constants import AUTHORITY_NAMES
from .classifier import LABELS, QUESTIONS
from .profile_loader import enabled_topics


REASON_NAMES = {
    "unresolved": "Без решения", "direct": "Прямая связь", "reference": "Только реквизиты",
    "scope": "Уточнить", "outside": "Вне профиля",
}
MONTHS = ("января", "февраля", "марта", "апреля", "мая", "июня", "июля",
          "августа", "сентября", "октября", "ноября", "декабря")


def summary(report):
    counts = Counter(d.label for d in report.decisions)
    missing = sum(d.reason_type == "unresolved" for d in report.decisions)
    warning = f" В группе «Нужно проверить» без решения модели — {missing}." if missing else ""
    if report.flagged:
        positions = ", ".join(f"{idx:03d}" for idx in report.flagged)
        warning += f" Проверьте позиции {positions} в группе «Исключённые». Найдены термины связи."
    return (f"Всего актов — {len(report.documents)}. Релевантных — {counts['relevant']}. "
            f"{LABELS['potentially_relevant']} — {counts['potentially_relevant']}. Исключённых — {counts['irrelevant']}.{warning}")


def _period(start, end):
    first, last = date.fromisoformat(start), date.fromisoformat(end)
    right = f"{last.day} {MONTHS[last.month - 1]} {last.year}"
    if first == last:
        return right
    if first.year == last.year and first.month == last.month:
        return f"{first.day}–{right}"
    left = f"{first.day} {MONTHS[first.month - 1]}"
    if first.year != last.year:
        left += f" {first.year}"
    return f"{left} – {right}"


def _date(value):
    try:
        return date.fromisoformat(value[:10]).strftime("%d.%m.%Y")
    except (ValueError, TypeError):
        return ""


def _table(periods, counts):
    def row(title, values):
        cells = "".join(f"<td>{values[key]}</td>" for key in LABELS)
        return f"<tr><td>{title}</td>{cells}<td>{sum(values.values())}</td></tr>"

    body = "".join(row(title, counts[key]) for key, title in periods.items())
    if len(periods) > 1:
        body += row("Итого", counts[""])
    return (
        f"<table><thead><tr><th>Публикация</th><th>{LABELS['relevant']}</th>"
        f"<th>{LABELS['potentially_relevant']}</th><th>Искл.</th><th>Всего</th></tr></thead>"
        f"<tbody>{body}</tbody></table>"
    )


def _select(key, label, options):
    markup = "".join(f'<option value="{escape(code)}">{escape(name)}</option>'
                     for code, name in options.items())
    return f'<select id="{key}" aria-label="{label}"><option value="">{label}</option>{markup}</select>'


def _controls(counts, periods, authorities, topics):
    tabs = {**LABELS, "": "Все"}
    numbers = {**counts, "": sum(counts.values())}
    buttons = "".join(f'<button data-v="{key}">{title} · {numbers.get(key, 0)}</button>'
                      for key, title in tabs.items())
    week = _select("week", "Все недели", periods) if len(periods) > 1 else ""
    return f"""
    <div id="filters" hidden>
      <nav aria-label="Группа актов">{buttons}</nav>
      <div class="filters">
        <input id="q" type="search" placeholder="Поиск по номеру или тексту" aria-label="Поиск">
        {week}
        {_select("au", "Все органы запроса", authorities)}
        {_select("topic", "Все темы", topics)}
        {_select("why", "Все основания", {k: REASON_NAMES[k] for k in QUESTIONS if k in REASON_NAMES})}
        <button id="reset">Сбросить</button>
      </div>
    </div>"""


def _link(doc):
    url, number = doc.get("publicationUrl"), doc.get("eoNumber")
    if (not isinstance(url, str) or not re.fullmatch(r"[0-9]+", number or "")
            or url not in {f"{scheme}://publication.pravo.gov.ru/document/{number}"
                           for scheme in ("http", "https")}):
        return ""
    return f'<a href="{escape(url)}" target="_blank" rel="noopener noreferrer">Публикация ↗</a>'


def _metadata(doc, index):
    first_line = (doc.get("complexName") or "").partition("\n")[0]
    name, separator, _ = first_line.partition(" от ")
    kind = doc.get("documentTypeName") or (name if separator else "Документ")
    if len(kind) > 60 and kind.startswith("Приказ "):
        kind = "Приказ"
    if doc.get("number"):
        kind += f' № {doc["number"]}'
    lines = []
    for field, prefix in (("documentDate", "от"), ("publishDateShort", "Опубликован")):
        if day := _date(doc.get(field)):
            lines.append(f"{prefix} {day}")
    pages = doc.get("pages") or (doc.get("metadata") or {}).get("pagesCount")
    page_info = f"{pages} стр. · " if type(pages) is int and pages > 0 else ""
    lines.append(f"{page_info}№ {index:03d}")
    return f'<b>{escape(kind)}</b><div class="meta">{"<br>".join(lines)}</div>'


def _card(index, doc, decision, week, authorities, topics):
    title = escape(doc.get("complexName") or "Название не указано")
    if decision.short_title and decision.label == "relevant":
        subject = decision.short_title
        heading = (f'<h2>{escape(subject)}</h2><details><summary>Полное название</summary>'
                   f'<div class="full">{title}</div></details>')
    else:
        heading = f'<div class="title full">{title}</div>'
    tags = " • ".join(escape(topics[key]) for key in decision.topics)
    # Both reasons share one reader-facing badge and one filter.
    kind = "scope" if decision.reason_type == "omnibus" else decision.reason_type
    tags_html = f'<div class="tags">{tags}</div>' if tags else ""
    identifier = escape(doc.get("eoNumber") or doc["id"])
    return f"""
    <article data-w="{escape(week)}" data-k="{kind}" data-s="{decision.label}"
             data-a="{escape(' '.join(authorities))}" data-t="{escape(' '.join(decision.topics))}">
      <div><div class="k {kind}">{REASON_NAMES[kind]}</div>
        {_metadata(doc, index)}
        {_link(doc)} <span hidden>{identifier}</span>
      </div>
      <div>{heading}{tags_html}</div>
    </article>"""


def render_html(report):
    profile = report.profile
    topics = {t["id"]: t["label"] for t in enabled_topics(profile)}
    periods = {start: _period(start, end) for start, end in report.periods.items()}
    counts = {key: Counter() for key in [*periods, ""]}
    authorities, used_topics = {}, set()
    cards = {label: [] for label in LABELS}
    for index, (doc, decision) in enumerate(zip(report.documents, report.decisions, strict=True), 1):
        week = doc.get("week_start", report.start)
        ids = doc.get("matchedAuthorityIds") or [doc["signatoryAuthorityId"]]
        for key in ids:
            authorities[key] = profile["authorities"].get(key, {}).get("name", AUTHORITY_NAMES[key])
        used_topics.update(decision.topics)
        counts[week][decision.label] += 1
        counts[""][decision.label] += 1
        cards[decision.label].append(_card(index, doc, decision, week, ids, topics))
    options = {k: v for k, v in topics.items() if k in used_topics}
    period = _period(report.start, report.end)
    content = "".join(card for group in cards.values() for card in group)
    count = f"Всего публикаций — {len(report.documents)}" if content else "За этот период публикаций нет."
    css = Path(__file__).with_name("report.css").read_text(encoding="utf-8")
    js = Path(__file__).with_name("report.js").read_text(encoding="utf-8")
    html = f"""<!doctype html>
<html lang="ru"><head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; base-uri 'none'; form-action 'none'">
<title>Правовой мониторинг • {period}</title>
<style>{css}</style></head>
<body><header><div>
<h1>Юридический мониторинг <span>/ {period}</span></h1>
<p>{summary(report)}</p></div></header>
<main>
<section>{_table(periods, counts)}</section>
{_controls(counts[""], periods, authorities, options) if content else ""}
<div id="count" aria-live="polite">{count}</div>
{content}
</main><script>{js if content else ""}</script></body></html>
"""
    return html.encode("utf-8")
