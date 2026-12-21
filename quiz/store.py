import argparse
from contextlib import closing, contextmanager
import json
from pathlib import Path
import sqlite3

from .unit_names import read_names


CATEGORIES = ("Отчеты", "Процессы", "Учетные карточки", "Финансы", "Храмы и технологии")
VALUES = (10, 20, 30, 40, 50)
BOARD = {(category, value) for category in CATEGORIES for value in VALUES}
CHRISTMAS_CATEGORIES = ("Рождественская история", "Советский Новый год", "Рождество вокруг света",
                        "Мелодии праздника", "Рождественский калейдоскоп")
CHRISTMAS_BOARD = {(category, value) for category in CHRISTMAS_CATEGORIES for value in VALUES}
CHRISTMAS_SET = "christmas"
CHRISTMAS_PREFIX = "christmas-"


def dump(value):
    return json.dumps(value, ensure_ascii=False)


class Store:
    def __init__(self, path):
        self.path = path

    def connect(self):
        db = sqlite3.connect(self.path, isolation_level=None, timeout=10)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        return db

    @contextmanager
    def write(self):
        db = self.connect()
        try:
            db.execute("BEGIN IMMEDIATE")
            yield db
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    def migrate(self):
        with closing(self.connect()) as db:
            db.execute("PRAGMA journal_mode=WAL")
        with self.write() as db:
            current = db.execute("PRAGMA user_version").fetchone()[0]
            for path in sorted(Path(__file__).with_name("migrations").glob("*.sql")):
                version = int(path.stem)
                if version <= current:
                    continue
                for statement in path.read_text(encoding="utf-8").split(";"):
                    if statement.strip():
                        db.execute(statement)
                db.execute(f"PRAGMA user_version={version}")


def validate_questions(questions, *, require_board=True, expected_board=BOARD):
    ids, slots = set(), set()
    for q in questions:
        key, options, index = q["id"], q["options"], q["correct_index"]
        if not isinstance(key, str) or not key or key in ids:
            raise ValueError(f"Недопустимый или повторный ID вопроса: {key}")
        ids.add(key)
        if not isinstance(q["question"], str) or not q["question"].strip():
            raise ValueError(f"{key}: пустой вопрос")
        if (not isinstance(options, list) or len(options) != 4
                or any(not isinstance(option, str) or not option.strip() for option in options)
                or len({option.strip().casefold() for option in options}) != 4
                or type(index) is not int or index not in range(4)):
            raise ValueError(f"{key}: требуются четыре разных варианта и индекс ответа 0–3")
        category, value = q["category"], q["value"]
        allowed_prices = VALUES if q["pool"] == "main" else (*VALUES, 0)
        categories = {key[0] for key in expected_board} if require_board else {category}
        if not isinstance(category, str) or not category.strip():
            raise ValueError(f"{key}: пустая категория")
        if category not in categories or (value is not None and
                                           (type(value) is not int or value not in allowed_prices)):
            raise ValueError(f"{key}: недопустимая категория или цена")
        if q["pool"] not in {"main", "reserve"}:
            raise ValueError(f"{key}: неизвестный пул")
        if any(type(q[field]) is not bool for field in ("cat_in_bag", "tie_break")):
            raise ValueError(f"{key}: недопустимые флаги")
        if q["pool"] == "main":
            slot = (category, value)
            if value is None or slot in slots:
                raise ValueError(f"{key}: пустая или повторная ячейка")
            slots.add(slot)
    if require_board and slots != expected_board:
        raise ValueError("Основное поле должно содержать все 25 ячеек")


def unit_rows(parents):
    rows = []
    for parent in parents:
        if parent["type"] not in {"stake", "district", "mission"}:
            raise ValueError("Недопустимый тип вышестоящего подразделения")
        rows.append((parent["id"], None, parent["name"], parent["type"]))
        rows.extend((child["id"], parent["id"], child["name"], None)
                    for child in parent["children"])
    if (len({row[0] for row in rows}) != len(rows)
            or any(not all(isinstance(value, str) and value.strip() for value in (row[0], row[2]))
                   for row in rows)):
        raise ValueError("Некорректный ID или название подразделения")
    return rows


def seed(store, directory):
    directory = Path(directory)
    questions = json.loads((directory / "questions.json").read_text(encoding="utf-8-sig"))
    parents = json.loads((directory / "units.json").read_text(encoding="utf-8-sig"))
    validate_questions(questions)
    units = unit_rows(parents)
    name_file = directory / "unit_display_names.json"
    names = read_names(name_file) if name_file.is_file() else {}
    source_names = {key: name for key, _, name, _ in units}
    if any(source_names.get(key) != name for key, (name, _) in names.items()):
        raise ValueError("Отображаемое название не соответствует исходному подразделению")
    with store.write() as db:
        db.executemany("INSERT INTO units(id,parent_id,name,type,display_name) VALUES(?,?,?,?,?) "
                       "ON CONFLICT(id) DO NOTHING",
                       ((*row, names.get(row[0], (None, None))[1]) for row in units))
        db.executemany("INSERT INTO questions(id,payload) VALUES(?,?) ON CONFLICT(id) DO NOTHING",
                       ((q["id"], dump(q)) for q in questions))
        created = db.execute("INSERT INTO question_sets VALUES('initial','Основной набор') "
                             "ON CONFLICT(id) DO NOTHING").rowcount
        if created:
            db.executemany("INSERT INTO set_cells VALUES('initial',?,?,?)",
                           ((q["category"], q["value"], q["id"]) for q in questions
                            if q["pool"] == "main"))


def main():
    parser = argparse.ArgumentParser(description="Миграции и начальный импорт викторины")
    parser.add_argument("--db", type=Path, default=Path("instance/quiz.sqlite3"))
    parser.add_argument("--data", type=Path, default=Path("data"))
    parser.add_argument("command", choices=["migrate", "seed"])
    args = parser.parse_args()
    args.db.parent.mkdir(parents=True, exist_ok=True)
    store = Store(args.db)
    store.migrate()
    if args.command == "seed":
        seed(store, args.data)


if __name__ == "__main__":
    main()
