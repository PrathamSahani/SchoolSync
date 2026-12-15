from __future__ import annotations

import re
from datetime import datetime
from typing import Iterable


INTEGER_RE = re.compile(r"^[+-]?\d+$")
DECIMAL_RE = re.compile(r"^[+-]?(\d+(?:\.\d*)?|\.\d+)$")
MEANINGS = {
    "student_id", "student_name", "class", "section", "date_of_birth",
    "admission_date", "house", "class_teacher", "room", "class_strength",
    "date", "attendance_status", "subject", "exam", "exam_date", "marks",
    "max_marks", "remarks", "other",
}
TYPES = {"text", "integer", "decimal", "date", "boolean"}
DATE_FORMATS = {
    "DD/MM/YYYY": "%d/%m/%Y", "MM/DD/YYYY": "%m/%d/%Y",
    "DD-MM-YYYY": "%d-%m-%Y", "MM-DD-YYYY": "%m-%d-%Y",
    "YYYY-MM-DD": "%Y-%m-%d", "DD-Mon-YYYY": "%d-%b-%Y",
}


def trimmed(value) -> str:
    if value is None:
        return ""
    return str(value).strip()


def is_empty(value, column: dict) -> bool:
    value = trimmed(value)
    if not value:
        return True
    return value in {trimmed(x) for x in column.get("empty_values", [])}


def parse_integer(value: str):
    value = trimmed(value)
    if not INTEGER_RE.fullmatch(value):
        raise ValueError("cannot_convert")
    return int(value)


def parse_decimal(value: str):
    value = trimmed(value)
    if not DECIMAL_RE.fullmatch(value):
        raise ValueError("cannot_convert")
    return float(value)


def parse_boolean(value: str):
    value = trimmed(value).lower()
    if value in {"y", "yes", "true", "t", "1"}:
        return True
    if value in {"n", "no", "false", "f", "0"}:
        return False
    raise ValueError("cannot_convert")


def parse_date(value: str, fmt: str):
    value = trimmed(value)
    if fmt not in DATE_FORMATS:
        raise ValueError("cannot_convert")
    parsed = datetime.strptime(value, DATE_FORMATS[fmt])
    # strptime may accept non-zero-padded input, so enforce exact format shape.
    if parsed.strftime(DATE_FORMATS[fmt]) != value:
        raise ValueError("cannot_convert")
    return parsed.date().isoformat()


def convert(value, column: dict):
    if is_empty(value, column):
        return None
    typ = column["type"]
    text = trimmed(value)
    if typ == "text":
        return text
    if typ == "integer":
        return parse_integer(text)
    if typ == "decimal":
        return parse_decimal(text)
    if typ == "boolean":
        return parse_boolean(text)
    if typ == "date":
        return parse_date(text, column.get("format"))
    raise ValueError("cannot_convert")


def ordered_rows(rows: Iterable[dict]):
    return sorted(rows, key=lambda r: (r["source_file"], r["source_row"]))


def check_suggestion(rows: list[dict], columns: list[dict]) -> list[dict]:
    checks = []
    for column in columns:
        name = column["source_name"]
        present_rows = [r for r in rows if name in r["row_data"]]
        exists = bool(present_rows)
        checks.append(make_check("column_exists", name, exists, 1, 0 if exists else 1, present_rows))

        nonempty = [(r, r["row_data"].get(name)) for r in present_rows if not is_empty(r["row_data"].get(name), column)]
        if column["type"] != "text":
            failed = []
            for r, value in nonempty:
                try:
                    convert(value, column)
                except (ValueError, TypeError):
                    failed.append(r)
            checked = len(nonempty)
            checks.append(make_check("type_cast", name, len(failed) == 0 or (len(failed) / checked if checked else 0) <= 0.001,
                                     checked, len(failed), failed))

        if column["type"] in {"integer", "decimal"}:
            failed = [r for r, value in nonempty if re.match(r"^0\d", trimmed(value))]
            checks.append(make_check("leading_zeros", name, len(failed) == 0, len(nonempty), len(failed), failed))

        if column["type"] == "date" and column.get("format") in {"DD/MM/YYYY", "MM/DD/YYYY", "DD-MM-YYYY", "MM-DD-YYYY"}:
            ambiguous = []
            convertible = []
            fmt = column["format"]
            for r, value in nonempty:
                try:
                    converted = parse_date(trimmed(value), fmt)
                except (ValueError, TypeError):
                    continue
                convertible.append(r)
                parts = re.split(r"[/.-]", trimmed(value))
                if len(parts) == 3:
                    try:
                        a, b, c = map(int, parts)
                        sep = "/" if "/" in trimmed(value) else "-"
                        swapped = f"{b:02d}{sep}{a:02d}{sep}{c:04d}"
                        swapped_fmt = "DD/MM/YYYY" if fmt == "MM/DD/YYYY" else \
                                      "MM/DD/YYYY" if fmt == "DD/MM/YYYY" else \
                                      "DD-MM-YYYY" if fmt == "MM-DD-YYYY" else "MM-DD-YYYY"
                        if 1 <= a <= 12 and 1 <= b <= 12:
                            try:
                                parse_date(swapped, swapped_fmt)
                                ambiguous.append(r)
                            except (ValueError, TypeError):
                                pass
                    except ValueError:
                        pass
            checked = len(convertible)
            passed = not (checked > 0 and len(ambiguous) == checked)
            checks.append(make_check("date_ambiguous", name, passed, checked, len(ambiguous), ambiguous))

        if not column["can_be_empty"]:
            failed = [r for r in rows if is_empty(r["row_data"].get(name), column)]
            checks.append(make_check("not_empty", name, len(failed) == 0, len(rows), len(failed), failed))

    id_columns = [c for c in columns if c["part_of_id"]]
    if id_columns:
        checks.append(make_check("id_present", None, True, 1, 0, []))
        empty_rows = []
        full_id_rows = []
        for r in rows:
            if any(is_empty(r["row_data"].get(c["source_name"]), c) for c in id_columns):
                empty_rows.append(r)
            else:
                full_id_rows.append(r)
        checks.append(make_check("id_not_empty", None, len(empty_rows) == 0, len(rows), len(empty_rows), empty_rows))

        seen = set()
        repeated = []
        for r in ordered_rows(full_id_rows):
            key = tuple(trimmed(r["row_data"].get(c["source_name"])) for c in id_columns)
            if key in seen:
                repeated.append(r)
            else:
                seen.add(key)
        checks.append(make_check("id_unique", None, len(repeated) == 0, len(full_id_rows), len(repeated), repeated))
    else:
        checks.append(make_check("id_present", None, False, 1, 1, []))
    return checks


def make_check(name, column, passed, checked, failed, rows):
    ordered = ordered_rows(rows)
    return {
        "check": name,
        "column": column,
        "passed": bool(passed),
        "checked": int(checked),
        "failed": int(failed),
        "failure_rate": (failed / checked) if checked else 0.0,
        "sample_rows": [{"source_file": r["source_file"], "source_row": r["source_row"]} for r in ordered[:10]],
    }
