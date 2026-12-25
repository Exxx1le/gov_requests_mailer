"""RusLawOD metadata only. The original catalogue stays read-only."""
import re
import sqlite3
from contextlib import closing
from datetime import date
from pathlib import Path


MONTHS = "января февраля марта апреля мая июня июля августа сентября октября ноября декабря".split()
GOV = "Правительство Российской Федерации"
FSB = "Федеральная служба безопасности"
TYPES = (
    (r"постановление Правительства Российской Федерации от ", "Постановление", GOV),
    (r"постановление Совета Министров [–—-] Правительства Российской Федерации от ",
     "Постановление", "Совет Министров - Правительство Российской Федерации"),
    (r"приказов ФСБ России от ", "Приказ", FSB),
)


def subject(title):
    return " ".join(title.split("\n", 1)[-1].split()).strip('«»"')


def references(title):
    text = subject(title)
    for pattern, kind, issuer in TYPES:
        match = re.search(pattern, text, re.I)
        if not match:
            continue
        keys = []
        for part in text[match.end():].split(" и от "):
            rec = re.fullmatch(r"(\d{1,2}) ([а-я]+) (\d{4}) г\. № (\d+)", part)
            if not rec:
                return []
            day, month, year, number = rec.groups()
            try:
                signed = date(int(year), MONTHS.index(month) + 1, int(day))
            except ValueError:
                return []
            keys.append((kind, issuer, signed.isoformat(), number))
        return keys
    return []


def resolve(db, keys):
    found = []
    for key in keys:
        rows = db.execute(
            "SELECT DISTINCT title FROM all_titles WHERE kind=? AND issuer=? "
            "AND signed=? AND number=? LIMIT 2", key).fetchall()
        if len(rows) != 1 or not isinstance(rows[0][0], str) or not rows[0][0].strip():
            return []
        found.append(f"{key[2]} № {key[3]} — {rows[0][0]}")
    return found


def _records(documents):
    for doc in documents:
        title = doc.get("complexName") or ""
        header = title.partition("\n")[0]
        if header.startswith("Постановление Правительства Российской Федерации от "):
            kind, issuer = "Постановление", GOV
        elif header.startswith("Приказ Федеральной службы безопасности Российской Федерации от "):
            kind, issuer = "Приказ", FSB
        elif header.startswith("Федеральный закон от "):
            kind, issuer = "Федеральный закон", "Государственная Дума"
        elif header.startswith("Федеральный конституционный закон от "):
            kind, issuer = "Федеральный конституционный закон", "Государственная Дума"
        else:
            kind, _, full_issuer = header.partition(" от ")[0].partition(" ")
            issuer = doc.get("signatoryAuthorityName") or full_issuer
            if kind == "Приказ":
                issuer = issuer.removesuffix(" Российской Федерации")
        name = (doc.get("metadata") or {}).get("name") or title.partition("\n")[2]
        number = doc.get("number")
        try:
            day = date.fromisoformat((doc.get("documentDate") or "")[:10]).isoformat()
        except ValueError:
            continue
        if all(isinstance(v, str) and v.strip() for v in (kind, issuer, name, number)):
            yield kind, issuer, day, number.strip(), " ".join(name.split()).strip('«»"')


def hints(documents, source):
    if not documents:
        return {}
    titles = {doc.get("complexName") or "" for doc in documents}
    lookups = {title: keys for title in titles if (keys := references(title))}
    if not source:
        # A recognized citation alone is not enough to classify the underlying act.
        return {title: [] for title in lookups}
    base = Path(source).resolve(strict=True)
    # Only the small supplement is writable. Never open a missing base as a new database.
    supplement = base.with_name(base.name + ".weekly.sqlite")
    if supplement.is_symlink() or (supplement.exists() and supplement.samefile(base)):
        raise ValueError("Небезопасный путь к недельному индексу.")
    with closing(sqlite3.connect(supplement.as_uri() + "?mode=rwc", uri=True, timeout=3)) as db:
        db.execute("ATTACH DATABASE ? AS corpus", (base.as_uri() + "?mode=ro",))
        db.execute("SELECT kind, issuer, signed, number, title FROM corpus.acts LIMIT 0")
        db.execute("CREATE TABLE IF NOT EXISTS weekly(kind, issuer, signed, number, title, "
                   "PRIMARY KEY(kind,issuer,signed,number,title)) WITHOUT ROWID")
        db.execute("CREATE TEMP VIEW all_titles AS SELECT kind,issuer,signed,number,title "
                   "FROM corpus.acts UNION ALL SELECT * FROM weekly")
        with db:
            db.executemany("INSERT OR IGNORE INTO weekly VALUES (?,?,?,?,?)", _records(documents))
        return {title: resolve(db, keys) for title, keys in lookups.items()}
