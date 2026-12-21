import argparse
import os
from pathlib import Path
import re

from .question_csv import editable_fields, read_questions
from .store import CHRISTMAS_BOARD, CHRISTMAS_PREFIX, CHRISTMAS_SET, Store, dump, validate_questions


def load_bank(path):
    questions = []
    for line, row in read_questions(path.read_text(encoding="utf-8-sig")):
        if not re.fullmatch(r"(main|reserve)-[0-9]+", row["id"]) or not row["id"].startswith(row["pool"] + "-"):
            raise ValueError(f"Строка {line}: ID не соответствует типу вопроса")
        questions.append({
            "id": CHRISTMAS_PREFIX + row["id"],
            "pool": row["pool"],
            "category": row["category"],
            "value": int(row["value"]) if row["value"] else None,
            "review_status": "Готов",
            "source_file": path.name,
            "source_row": line,
            **editable_fields(row),
        })
    validate_questions(questions, expected_board=CHRISTMAS_BOARD)
    return questions


def install_bank(store, questions):
    with store.write() as db:
        db.execute("INSERT INTO question_sets VALUES(?,?) ON CONFLICT(id) DO NOTHING",
                   (CHRISTMAS_SET, "Рождественская викторина"))
        db.executemany("INSERT INTO questions(id,payload) VALUES(?,?) "
                       "ON CONFLICT(id) DO UPDATE SET payload=excluded.payload,active=1",
                       ((q["id"], dump(q)) for q in questions))
        db.execute("DELETE FROM set_cells WHERE set_id=?", (CHRISTMAS_SET,))
        db.executemany("INSERT INTO set_cells VALUES(?,?,?,?)",
                       ((CHRISTMAS_SET, q["category"], q["value"], q["id"])
                        for q in questions if q["pool"] == "main"))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Загрузить рождественский набор вопросов")
    parser.add_argument("csv", type=Path)
    parser.add_argument("--db", type=Path, default=Path(os.environ.get("QUIZ_DATABASE", "instance/quiz.sqlite3")))
    args = parser.parse_args()
    questions = load_bank(args.csv)
    args.db.parent.mkdir(parents=True, exist_ok=True)
    store = Store(args.db)
    store.migrate()
    install_bank(store, questions)
    print(f"Загружено вопросов: {len(questions)}.")
