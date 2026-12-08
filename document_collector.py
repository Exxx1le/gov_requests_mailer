import argparse
import json
import logging
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from tempfile import NamedTemporaryFile
from time import sleep
from urllib.parse import quote

import requests

from constants import AUTHORITY_ID, AUTHORITY_NAMES


PORTAL_URL = "http://publication.pravo.gov.ru"
API_URL = f"{PORTAL_URL}/api/Documents"
PAGE_SIZE = 100
EXCLUDED_TYPES = {"7ff5b3b5-3757-44f1-bb76-3766cabe3593": "Распоряжение"}
DOCUMENT_FIELDS = (
    "id", "eoNumber", "complexName", "signatoryAuthorityId", "signatoryAuthorityName",
    "documentTypeId", "documentTypeName", "number", "documentDate", "publishDateShort",
)
logger = logging.getLogger(__name__)


class IncompleteResultsError(ValueError):
    """The API response does not establish a complete result."""


def _request_page(day, authority_id, index):
    params = {
        "periodType": "day",
        "date": day,
        "SignatoryAuthorityId": authority_id,
        "Index": index,
        "PageSize": PAGE_SIZE,
    }
    max_attempts = 3
    for attempt in range(1, max_attempts + 1):
        try:
            response = requests.get(API_URL, params=params, timeout=30)
            response.raise_for_status()
            data = response.json()
            items = data.get("items") if isinstance(data, dict) else None
            if not isinstance(items, list) or any(not isinstance(doc, dict) for doc in items):
                raise ValueError("Ответ API должен содержать список объектов в поле 'items'")
            return data
        except (requests.exceptions.RequestException, ValueError) as error:
            if isinstance(error, requests.exceptions.HTTPError) and error.response is not None:
                status = error.response.status_code
                retryable = status == 429 or 500 <= status < 600
            else:
                retryable = isinstance(error, (
                    requests.exceptions.Timeout,
                    requests.exceptions.ConnectionError,
                    requests.exceptions.ChunkedEncodingError,
                )) and not isinstance(error, requests.exceptions.SSLError)

            will_retry = retryable and attempt < max_attempts
            logger.log(
                logging.WARNING if will_retry else logging.ERROR,
                "Ошибка запроса за %s, орган %s, страница %d, попытка %d/%d: %s",
                day, authority_id, index, attempt, max_attempts, error,
            )
            if not will_retry:
                raise
            sleep(2 ** (attempt - 1))


def _pagination(data):
    total, size, current, pages = (
        data.get(key) for key in ("itemsTotalCount", "itemsPerPage", "currentPage", "pagesTotalCount")
    )
    if (
        any(type(value) is not int for value in (total, size, current, pages))
        or total < 0 or size < 1 or current < 1
        or pages != (total + size - 1) // size
    ):
        raise IncompleteResultsError("Неверные или отсутствующие счётчики пагинации")
    return total, size, current, pages


def _text(value):
    return value if isinstance(value, str) and value.strip() else None


def _identities(document):
    keys = []
    if identifier := _text(document.get("id")):
        keys.append(("id", identifier.strip().casefold()))
    if eo_number := _text(document.get("eoNumber")):
        keys.append(("eoNumber", eo_number.strip()))
    return keys


def fetch_documents_by_date(day, authority_id):
    """Fetch every page for one publication date and authority before filtering."""
    try:
        first = _request_page(day, authority_id, 1)
        total, size, _, pages = _pagination(first)
        if size != PAGE_SIZE:
            raise IncompleteResultsError("API не применил запрошенный размер страницы")
        documents = []
        seen_identities = set()
        seen_pages = set()
        for index in range(1, max(1, pages) + 1):
            data = first if index == 1 else _request_page(day, authority_id, index)
            items = data["items"]
            expected_length = min(size, total - (index - 1) * size)
            if _pagination(data) != (total, size, index, pages) or len(items) != expected_length:
                raise IncompleteResultsError(f"Счётчики или размер страницы {index} не совпадают")
            identities = {key for item in items for key in _identities(item)}
            signature = tuple(sorted(json.dumps(item, sort_keys=True) for item in items))
            if signature in seen_pages or identities & seen_identities:
                raise IncompleteResultsError(f"API вернул повторяющиеся записи на странице {index}")
            seen_identities.update(identities)
            seen_pages.add(signature)
            documents.extend(
                item for item in items if _text(item.get("documentTypeId")) not in EXCLUDED_TYPES
            )
        return documents
    except IncompleteResultsError as error:
        raise IncompleteResultsError(f"{day}, орган {authority_id}: {error}") from error


def _normalize(item):
    document = {key: _text(item.get(key)) for key in DOCUMENT_FIELDS}
    if document["signatoryAuthorityName"] is None:
        document["signatoryAuthorityName"] = AUTHORITY_NAMES.get(document["signatoryAuthorityId"])
    eo_number = document["eoNumber"]
    document["publicationUrl"] = f"{PORTAL_URL}/document/{quote(eo_number, safe='')}" if eo_number else None
    document["metadata"] = {key: value for key, value in item.items() if key not in DOCUMENT_FIELDS}
    document["matchedAuthorityIds"] = []
    return document


def collect_documents(start_date, end_date):
    """Collect an inclusive publication period as a JSON-compatible snapshot."""
    if start_date > end_date:
        raise ValueError("Начало периода должно быть не позже окончания")
    documents = []
    by_identity = {}
    indexes_by_authority = {}
    for offset in range((end_date - start_date).days + 1):
        publication_day = start_date + timedelta(days=offset)
        day = f"{publication_day.day:02d}.{publication_day.month:02d}.{publication_day.year:04d}"
        for authority_id in AUTHORITY_ID:
            for item in fetch_documents_by_date(day, authority_id):
                normalized = _normalize(item)
                keys = _identities(normalized)
                matches = [by_identity[key] for key in keys if key in by_identity]
                if matches:
                    index = matches[0]
                    document = documents[index]
                    existing_keys = dict(_identities(document))
                    if any(match != index for match in matches) or any(
                        existing_keys.get(field, value) != value for field, value in keys
                    ):
                        raise IncompleteResultsError("API вернул противоречивые идентификаторы документа")
                    for field, value in normalized.items():
                        if document[field] is None:
                            document[field] = value
                else:
                    document = normalized
                    index = len(documents)
                    documents.append(document)
                by_identity.update((key, index) for key in keys)
                if authority_id not in document["matchedAuthorityIds"]:
                    document["matchedAuthorityIds"].append(authority_id)
                    indexes_by_authority.setdefault(authority_id, []).append(index)

    return {
        "start_date": start_date.isoformat(),
        "end_date": end_date.isoformat(),
        "retrieved_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "document_count": len(documents),
        "counts_by_authority": {
            authority_id: len(indexes_by_authority.get(authority_id, ()))
            for authority_id in AUTHORITY_ID
        },
        "document_indexes_by_authority": indexes_by_authority,
        "excluded_document_types": EXCLUDED_TYPES.copy(),
        "complete": True,
        "documents": documents,
    }


def _iso_date(value):
    try:
        parsed = date.fromisoformat(value)
        if parsed.isoformat() == value:
            return parsed
    except ValueError:
        pass
    raise argparse.ArgumentTypeError("ожидается дата в формате YYYY-MM-DD")


def _write_export(path, collection):
    temporary_path = None
    try:
        with NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=path.parent, prefix=f".{path.name}.",
            suffix=".tmp", delete=False,
        ) as temporary:
            temporary_path = Path(temporary.name)
            json.dump(collection, temporary, ensure_ascii=False, indent=2, allow_nan=False)
            temporary.write("\n")
        temporary_path.replace(path)
    finally:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description="Выгрузить метаданные опубликованных документов в JSON.")
    parser.add_argument("--start-date", type=_iso_date, required=True, metavar="YYYY-MM-DD")
    parser.add_argument("--end-date", type=_iso_date, required=True, metavar="YYYY-MM-DD")
    parser.add_argument("--output", type=Path, required=True, metavar="PATH")
    args = parser.parse_args(argv)
    if args.start_date > args.end_date:
        parser.error("--start-date должна быть не позже --end-date")
    try:
        _write_export(args.output, collect_documents(args.start_date, args.end_date))
    except (requests.exceptions.RequestException, OSError, ValueError) as error:
        logger.error("Выгрузка не записана: %s", error)
        return 1
    return 0


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    raise SystemExit(main())
