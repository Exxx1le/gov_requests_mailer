"""Local reproduction of saved decisions. No portal, mail or model I/O."""
import json
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path
from textwrap import shorten

from .classifier import (
    ClassificationError, Decision, Limits, align, classify_documents, identities, index_documents,
)
from .profile_loader import load_profile, profile_matches


@dataclass
class Report:
    profile: dict
    periods: dict[str, str]
    documents: list[dict]
    decisions: list[Decision]
    flagged: tuple[int, ...] = ()

    @property
    def start(self):
        return min(self.periods)

    @property
    def end(self):
        return max(self.periods.values())


def _unique_object(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ClassificationError("Повтор ключа JSON.")
    return obj


def read_json(path):
    data = json.loads(Path(path).read_text(encoding="utf-8-sig"), object_pairs_hook=_unique_object)
    if not isinstance(data, dict) or not isinstance(data.get("documents"), list):
        raise ClassificationError("В JSON требуется массив documents.")
    return data


def _check_profile(data, profile):
    if (data.get("stage", "title_only") != "title_only"
            or any(data.get(k, profile[k]) != profile[k] for k in ("profile_id", "profile_version"))
            or ("profile_sha256" in data and not profile_matches(profile, data["profile_sha256"]))):
        raise ClassificationError("Этап или профиль сохранённых решений отличается от текущего.")


def _check_count(meta, count):
    expected = meta.get("document_count", count)
    if meta.get("complete", True) is not True or type(expected) is not int or expected != count:
        raise ClassificationError("Неполные данные за период.")


def _period(meta, count):
    _check_count(meta, count)
    start = date.fromisoformat(meta["start_date"])
    end = date.fromisoformat(meta["end_date"])
    if end < start:
        raise ClassificationError("Неверные границы периода.")
    return start.isoformat(), end.isoformat()


def _group(data):
    documents = data["documents"]
    _check_count(data, len(documents))
    index_documents(documents)
    groups = {}
    for doc in documents:
        week = doc.get("week_start") or data.get("week_start") or data.get("start_date")
        groups.setdefault(date.fromisoformat(week).isoformat(), []).append(doc)
    inputs = data.get("inputs")
    if inputs is None:
        if "start_date" in data:
            inputs = [data]
        else:
            starts = list(groups) or [data["week_start"]]
            inputs = [
                {"start_date": start, "end_date": (date.fromisoformat(start) + timedelta(days=6)).isoformat()}
                for start in starts
            ]
    periods = {}
    for meta in inputs:
        week = date.fromisoformat(meta["start_date"]).isoformat()
        start, end = _period(meta, len(groups.get(week, [])))
        if start in periods:
            raise ClassificationError("Период указан дважды.")
        periods[start] = end
    if not periods or groups.keys() - periods.keys():
        raise ClassificationError("Не определены периоды публикации.")
    return dict(sorted(periods.items())), groups


class ReplayClient:
    """Adapt saved decisions to the same batch interface used in tests."""

    def __init__(self, documents, rows):
        self.answers = {}
        for doc, row in zip(documents, align(documents, rows)):
            if row.get("complexName") and row["complexName"] != doc.get("complexName"):
                raise ClassificationError("Название в снимке изменилось.")
            if doc.get("week_start") and row.get("week_start") and doc["week_start"] != row["week_start"]:
                raise ClassificationError("Неделя в снимке и решении различается.")
            answer = {k: row[k] for k in (
                "eoNumber", "id", "label", "reason_type", "reason", "topic_candidates",
                "short_title", "question",
            ) if k in row}
            if row.get("label") == "relevant" and not row.get("short_title"):
                # Older exports start the rationale with a brief description of the subject.
                subject = str(row.get("reason") or "").partition(". ")[0]
                answer["short_title"] = shorten(subject, width=120, placeholder="…")
            self.answers[identities(doc)[0]] = answer

    def classify(self, request, *, timeout):
        return [self.answers[identities(doc)[0]] for doc in request["documents"]]


def _check_dates(documents, start, end):
    for doc in documents:
        published = doc.get("publishDateShort")
        if published and not start <= date.fromisoformat(published[:10]).isoformat() <= end:
            raise ClassificationError("Дата публикации вне периода.")


def _build(profile, periods, documents, rows, limits):
    client = ReplayClient(documents, rows)
    decisions = classify_documents(documents, profile, client, limits)
    return Report(profile, periods, documents, decisions)


def preview_report(path, week_start=None, snapshots=()):
    profile = load_profile()
    data = read_json(path)
    _check_profile(data, profile)
    data_periods, groups = _group(data)
    periods = data_periods
    if week_start:
        if week_start not in periods:
            raise ClassificationError("Выбранной недели нет в файле.")
        periods = {week_start: periods[week_start]}
    sources = {}
    for file in snapshots:
        snapshot = read_json(file)
        start, end = _period(snapshot, len(snapshot["documents"]))
        if start in sources or start not in data_periods or end != data_periods[start]:
            raise ClassificationError("Лишний или повторный снимок.")
        sources[start] = snapshot
    documents, rows = [], []
    for start, end in periods.items():
        records = groups.get(start, [])
        originals = sources[start]["documents"] if start in sources else records
        _check_dates(originals, start, end)
        documents.extend({**doc, "week_start": start} for doc in originals)
        rows.extend(records)
    return _build(profile, periods, documents, rows, Limits())


def mailing_report(collection, path):
    profile = load_profile()
    documents = collection["documents"]
    start, end = _period(collection, len(documents))
    _check_dates(documents, start, end)
    rows = []
    if documents:
        if not path:
            raise ClassificationError("Источник решений не настроен.")
        data = read_json(path)
        _check_profile(data, profile)
        periods, groups = _group(data)
        for week, last in periods.items():
            if start <= week and last <= end:
                rows.extend(groups.get(week, []))
    return _build(profile, {start: end}, documents, rows, Limits.from_env())
