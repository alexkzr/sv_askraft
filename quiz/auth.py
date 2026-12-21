import argparse
from getpass import getpass
import hashlib
import os
from pathlib import Path
import time

from argon2 import PasswordHasher
from argon2.exceptions import VerifyMismatchError

from .engine import token
from .store import Store


PASSWORDS = PasswordHasher()
SESSION_SECONDS = 12 * 60 * 60


def digest(secret):
    return hashlib.sha256(secret.encode()).hexdigest()


def issue(db, table, owner):
    secret = token() + token()
    db.execute(f"DELETE FROM {table} WHERE expires<=?", (int(time.time()),))
    db.execute(f"INSERT INTO {table} VALUES(?,?,?)",
               (digest(secret), owner, int(time.time()) + SESSION_SECONDS))
    return secret


def verify(password_hash, password):
    try:
        return PASSWORDS.verify(password_hash, password)
    except VerifyMismatchError:
        return False


def add_operator(store, username, password, role):
    if not 1 <= len(username) <= 64 or not 12 <= len(password) <= 256:
        raise ValueError("Имя до 64 символов, пароль от 12 до 256 символов")
    encoded = PASSWORDS.hash(password)
    with store.write() as db:
        db.execute("INSERT INTO operators VALUES(?,?,?)", (username, encoded, role))


def main():
    parser = argparse.ArgumentParser(description="Создать учётную запись оператора")
    parser.add_argument("username")
    parser.add_argument("--role", choices=["admin", "host"], default="admin")
    args = parser.parse_args()
    path = Path(os.environ.get("QUIZ_DATABASE", "instance/quiz.sqlite3"))
    path.parent.mkdir(parents=True, exist_ok=True)
    store = Store(path)
    store.migrate()
    if not 1 <= len(args.username) <= 64:
        parser.error("Имя пользователя должно содержать от 1 до 64 символов")
    while True:
        password = getpass("Пароль (12–256 символов): ")
        if not 12 <= len(password) <= 256:
            print("Введите пароль длиной от 12 до 256 символов.")
        elif password != getpass("Повторите пароль: "):
            print("Пароли не совпали. Попробуйте ещё раз.")
        else:
            add_operator(store, args.username, password, args.role)
            break


if __name__ == "__main__":
    main()
