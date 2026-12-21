import argparse
from contextlib import closing
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sqlite3


def read_names(path):
    rows = json.loads(path.read_text(encoding="utf-8-sig"))
    names = {row["id"]: (row["name"], row["display_name"]) for row in rows}
    if len(rows) != len(names) or any(
        not name or (label is not None and not label.strip())
        for name, label in names.values()
    ):
        raise ValueError("Invalid unit name mapping")
    return names


def update_names(database, names):
    if not database.is_file():
        raise FileNotFoundError(database)
    with closing(sqlite3.connect(database, timeout=10)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        existing = {key: (name, label) for key, name, label in db.execute(
            "SELECT id,name,display_name FROM units WHERE active=1")}
        if any(key not in existing or existing[key][0] != name for key, (name, _) in names.items()):
            raise ValueError("Unit ID or original name differs. No updates applied.")
        changed = [(label, key) for key, (_, label) in names.items() if existing[key][1] != label]
        if not changed:
            return 0

        folder = database.parent / "backups"
        folder.mkdir(mode=0o700, exist_ok=True)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
        backup = folder / f"before-unit-names-{stamp}.sqlite3"
        os.close(os.open(backup, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
        with closing(sqlite3.connect(database, timeout=10)) as source, closing(sqlite3.connect(backup)) as dest:
            source.backup(dest)
            if dest.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                raise RuntimeError("Backup integrity check failed")
        db.executemany("UPDATE units SET display_name=? WHERE id=?", changed)
        return len(changed)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Apply display names to the existing unit directory")
    parser.add_argument("--db", type=Path, default=Path(os.environ.get("QUIZ_DATABASE", "instance/quiz.sqlite3")))
    parser.add_argument("--names", type=Path, required=True)
    args = parser.parse_args()
    names = read_names(args.names)
    changed = update_names(args.db, names)
    print(f"Verified {len(names)} units, changed {changed} display names.")
