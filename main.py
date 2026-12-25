import argparse
import logging
import os
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from dotenv import load_dotenv

from document_collector import collect_documents
from email_sender import is_definite_send_failure, send_email
from mailing_history import (
    HistoryError,
    last_blocking_status,
    load_history,
    mailing_lock,
    new_attempt,
    print_history,
    save_history,
)
from recipients import RecipientsError, load_recipients
from utils import cleanup_generated_file, cleanup_old_files, process_documents, save_collection_to_doc


logger = logging.getLogger(__name__)


def _parse_date(value):
    try:
        parsed = date.fromisoformat(value)
        if parsed.isoformat() == value:
            return parsed
    except ValueError:
        pass
    raise argparse.ArgumentTypeError("ожидается существующая дата в формате YYYY-MM-DD")


def _previous_week():
    today = datetime.now(ZoneInfo("Europe/Moscow")).date()
    this_monday = today - timedelta(days=today.weekday())
    return this_monday - timedelta(days=7), this_monday - timedelta(days=1)


def _report_enabled():
    load_dotenv(interpolate=False)
    return os.getenv("NPA_HTML_ENABLED", "").strip().lower() in {"1", "true", "yes", "on"}


def _prepare_report(collection):
    # Keep all optional dependencies and configuration inside the pre-SMTP fallback.
    from analysis.replay import mailing_report
    from analysis.report import render_html, summary

    provider = os.getenv("NPA_PROVIDER", "replay").strip().lower()
    if provider == "cloudru":
        from analysis.cloud_titles import cloud_report
        report = cloud_report(collection)
    elif provider == "replay":
        report = mailing_report(collection, os.getenv("NPA_REPLAY_FILE"))
    else:
        raise ValueError("Неизвестный источник решений.")
    content = render_html(report)
    if not isinstance(content, bytes) or not content.decode("utf-8").strip():
        raise ValueError("Пустой HTML.")
    description = (
        f"{summary(report)}\n\n"
        "В DOCX собрана полная подборка. Сохраните HTML-файл и откройте его в браузере "
        "для выполнения мониторинга."
    )
    return description, content


def _run_mailing(attempts, start_date, end_date, force):
    status = last_blocking_status(attempts, start_date, end_date)
    if not force:
        if status == "sent":
            logger.info("Подборка за этот период уже отправлена.")
            return 0
        if status in ("pending", "uncertain"):
            logger.warning(
                "Результат предыдущей отправки неизвестен (%s). "
                "Проверьте доставку вручную перед использованием --force.",
                status,
            )
            return 1
    elif status is not None:
        logger.warning("Выполняется принудительная повторная отправка (--force).")

    attempt = new_attempt(start_date, end_date)
    attempts.append(attempt)
    start_label, end_label = (
        f"{day.day:02d}.{day.month:02d}.{day.year:04d}"
        for day in (start_date, end_date)
    )
    logger.info("Подготовка подборки за %s — %s", start_label, end_label)

    stage = "проверить список получателей"
    try:
        if not load_recipients():
            raise RecipientsError("Список получателей пуст. Добавьте адрес через recipients.py.")
        stage = "очистить старые документы"
        cleanup_old_files(max_age_days=7)
        stage = "сформировать подборку"
        collection = None
        if _report_enabled():
            collection = collect_documents(start_date, end_date)
            if (collection.get("complete") is not True
                    or collection["document_count"] != len(collection["documents"])):
                raise ValueError("Неполный снимок.")
            file_path = save_collection_to_doc(collection)
        else:
            file_path = process_documents(start_date, end_date)
    except Exception as error:
        detail = str(error) if isinstance(error, RecipientsError) else type(error).__name__
        logger.error("Не удалось %s (%s)", stage, detail)
        attempt["status"] = "failed"
        save_history(attempts)
        return 1

    subject = f"Подборка нормативных правовых актов за {start_label} — {end_label}"
    greeting = (
        "Коллеги, добрый день!\n\n"
        "Направляем еженедельную подборку нормативных правовых актов, "
        f"опубликованных за период с {start_label} по {end_label}.\n\n"
    )
    closing = "\n\nПисьмо сформировано автоматически. Отвечать на него не требуется."
    description = "Подборка документов представлена во вложении."
    attachments = {}
    if collection is not None:
        warning = (
            f"Всего актов — {collection['document_count']}. Внимание! HTML-отчёт недоступен. "
            "Предварительный отбор не подтверждён. Проверьте полную подборку в DOCX."
        )
        try:
            description, content = _prepare_report(collection)
            attachments = {
                "html_bytes": content,
                "html_filename": f"npa_{start_date}_{end_date}.html",
                "html_fallback_body": greeting + warning + closing,
            }
        except Exception as error:
            logger.warning("HTML недоступен (%s). Отправляем только DOCX.", type(error).__name__)
            description = warning
    body = greeting + description + closing
    save_history(attempts)  # Persist pending before opening the SMTP connection.
    try:
        send_email(subject, body, file_path, **attachments)
    except Exception as error:
        attempt["status"] = "failed" if is_definite_send_failure(error) else "uncertain"
        logger.error(
            "Ошибка отправки письма (%s, %s). DOCX сохранён.",
            type(error).__name__, attempt["status"],
        )
        save_history(attempts)
        return 1

    attempt["status"] = "sent"
    try:
        save_history(attempts)
    except OSError:
        logger.error("SMTP-сервер принял письмо, но обновить историю не удалось. DOCX сохранён.")
        return 1

    try:
        cleanup_generated_file(file_path)
    except Exception as error:
        logger.error(
            "SMTP-сервер принял письмо, но удалить вложение не удалось (%s)",
            type(error).__name__,
        )
        return 1

    return 0


def main(argv=None):
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    parser = argparse.ArgumentParser(description="Сформировать и отправить подборку правовых актов.")
    parser.add_argument("--start-date", type=_parse_date, metavar="YYYY-MM-DD")
    parser.add_argument("--end-date", type=_parse_date, metavar="YYYY-MM-DD")
    parser.add_argument("--force", action="store_true", help="Принудительно отправить подборку повторно.")
    parser.add_argument("--history", action="store_true", help="Показать локальную историю рассылок.")
    args = parser.parse_args(argv)

    start_date, end_date = args.start_date, args.end_date
    if not args.history:
        if (start_date is None) != (end_date is None):
            parser.error("--start-date и --end-date необходимо указать вместе")
        if start_date is None:
            try:
                start_date, end_date = _previous_week()
            except ZoneInfoNotFoundError:
                logger.error("Часовой пояс Europe/Moscow недоступен. Установите tzdata.")
                return 1
        elif start_date > end_date:
            parser.error("--start-date должна быть не позже --end-date")

    try:
        with mailing_lock():
            attempts = load_history()
            if args.history:
                print_history(attempts)
                return 0
            return _run_mailing(attempts, start_date, end_date, args.force)
    except HistoryError as error:
        logger.error("%s", error)
    except OSError as error:
        logger.error("Не удалось прочитать или записать историю рассылок (%s)", type(error).__name__)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
