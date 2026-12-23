"""Render a saved title-only selection without importing the mailer or collector."""
import argparse
from pathlib import Path

from .classifier import ClassificationError
from .profile_loader import ProfileError
from .replay import preview_report
from .report import render_html, summary


def main(argv=None):
    parser = argparse.ArgumentParser(description="Локальный HTML из сохранённых решений.")
    parser.add_argument("--input", required=True, type=Path, help="JSON с решениями")
    parser.add_argument("--week-start", metavar="YYYY-MM-DD", help="выбрать одну неделю")
    parser.add_argument("--snapshot", type=Path, action="append", default=[],
                        help="исходный снимок для сверки и дополнения реквизитов (можно повторять)")
    parser.add_argument("--output", type=Path, required=True, help="выходной файл .html")
    args = parser.parse_args(argv)
    if args.output.suffix.lower() != ".html" or args.output.is_symlink():
        parser.error("Укажите обычный файл .html.")
    try:
        report = preview_report(args.input, args.week_start, args.snapshot)
        content = render_html(report)
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_bytes(content)
    except ClassificationError as error:
        parser.exit(1, f"Не удалось воспроизвести решения. {error}\n")
    except ProfileError:
        parser.exit(1, "Проверьте профиль командой python -m analysis.profile_loader validate.\n")
    except (OSError, ValueError, TypeError, KeyError, AttributeError, OverflowError, RecursionError) as error:
        parser.exit(1, f"Не удалось собрать отчёт ({type(error).__name__}). Проверьте входные файлы и путь.\n")
    print(f"{report.start} — {report.end}. {summary(report)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
