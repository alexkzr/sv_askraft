import csv
from io import StringIO


OPTIONS = tuple(f"option_{index}" for index in range(1, 5))
COLUMNS = ("id", "pool", "category", "value", "question", *OPTIONS, "correct_option",
           "cat_in_bag", "tie_break", "host_note")
TEXT_COLUMNS = {"question", *OPTIONS, "host_note"}


def escape_cell(value):
    if value.startswith(("'", "\t", "\r", "\n")) or value.lstrip().startswith(("=", "+", "-", "@")):
        return "'" + value
    return value


def unescape_cell(value):
    if value.startswith("'") and escape_cell(value[1:]) != value[1:]:
        return value[1:]
    return value


def context(question):
    return (question["pool"], question["category"],
            "" if question["value"] is None else str(question["value"]))


def export_questions(questions):
    stream = StringIO(newline="")
    writer = csv.writer(stream, delimiter=";")
    writer.writerow(COLUMNS)
    for q in questions:
        writer.writerow((q["id"], *context(q), escape_cell(q["question"]),
                         *(escape_cell(item) for item in q["options"]), q["correct_index"] + 1,
                         int(q["cat_in_bag"]), int(q["tie_break"]), escape_cell(q["host_note"] or "")))
    return stream.getvalue().encode("utf-8-sig")


def read_questions(content):
    content = content.removeprefix("\ufeff")
    header = content.partition("\n")[0]
    reader = csv.reader(StringIO(content, newline=""), delimiter=";" if ";" in header else ",", strict=True)
    try:
        fields = next(reader, [])
        if len(fields) != len(COLUMNS) or set(fields) != set(COLUMNS):
            raise ValueError("Используйте заголовки из выгруженного CSV")
        for values in reader:
            if not values:
                continue
            if len(values) != len(fields):
                raise ValueError(f"Строка {reader.line_num}: неверное число колонок")
            row = dict(zip(fields, values))
            yield reader.line_num, row
    except csv.Error as error:
        raise ValueError(f"Строка {reader.line_num}: некорректный CSV") from error


def editable_fields(row):
    if row["correct_option"] not in {"1", "2", "3", "4"}:
        raise ValueError("correct_option должен быть номером варианта от 1 до 4")
    if row["cat_in_bag"] not in {"0", "1"} or row["tie_break"] not in {"0", "1"}:
        raise ValueError("cat_in_bag и tie_break должны содержать 0 или 1")
    text = {key: unescape_cell(row[key]) for key in TEXT_COLUMNS}
    return {"question": text["question"], "options": [text[key] for key in OPTIONS],
            "correct_index": int(row["correct_option"]) - 1, "host_note": text["host_note"],
            "cat_in_bag": row["cat_in_bag"] == "1", "tie_break": row["tie_break"] == "1"}
