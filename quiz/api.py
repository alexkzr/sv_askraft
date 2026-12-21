import asyncio
from collections import OrderedDict, deque
from contextlib import asynccontextmanager, closing
from io import BytesIO
import os
from pathlib import Path
from threading import Lock
import time
from typing import Annotated, Literal

from fastapi import FastAPI, HTTPException, Request, Response, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, Field, ValidationError
import segno
from starlette.concurrency import run_in_threadpool
from starlette.staticfiles import StaticFiles

from .auth import PASSWORDS, SESSION_SECONDS, digest, issue, verify
from .engine import Engine, GameError, Settings, load, token
from . import question_csv
from .store import BOARD, CHRISTMAS_BOARD, CHRISTMAS_SET, Store, VALUES, dump, validate_questions


Name = Annotated[str, Field(min_length=1, max_length=80)]
Key = Annotated[str, Field(min_length=1, max_length=80)]
Role = Literal["leader", "secretary", "other"]
STATIC = Path(__file__).with_name("static")


class Login(BaseModel):
    username: Annotated[str, Field(min_length=1, max_length=64)]
    password: Annotated[str, Field(min_length=1, max_length=256)]


class GameInput(BaseModel):
    set_id: Key | None = None
    theme: Literal["classic", "christmas"] | None = None
    parent: Annotated[str, Field(max_length=80)] = ""
    mode: Literal["individual", "team", "mixed"]
    settings: dict[str, int | str] = Field(default_factory=dict)


class Join(BaseModel):
    name: Name
    surname: Annotated[str, Field(max_length=80)] = ""
    unit: Annotated[str, Field(max_length=80)] = ""
    role: Role = "other"


class Answer(BaseModel):
    option: Key
    request: Key


class ScreenAccess(BaseModel):
    invite: Key


class QuestionEdit(BaseModel):
    question: Annotated[str, Field(min_length=1, max_length=4000)]
    options: Annotated[list[Annotated[str, Field(max_length=4000)]], Field(min_length=4, max_length=4)]
    correct_index: int = Field(ge=0, le=3)
    cat_in_bag: bool
    tie_break: bool
    host_note: Annotated[str, Field(max_length=4000)]


class GameTypeInput(BaseModel):
    name: Annotated[str, Field(min_length=1, max_length=100)]
    content: Annotated[str, Field(min_length=1, max_length=2_000_000)]


class CSVImport(BaseModel):
    content: Annotated[str, Field(min_length=1, max_length=2_000_000)]
    preview: Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")] | None = None


class Command(BaseModel):
    revision: int = Field(ge=0)
    request: Key
    args: dict = Field(default_factory=dict)


class RateLimits:
    def __init__(self):
        self.lock = Lock()
        self.buckets = OrderedDict()

    def require(self, key, limit, window):
        now = time.monotonic()
        with self.lock:
            samples = self.buckets.setdefault(key, deque())
            self.buckets.move_to_end(key)
            if len(self.buckets) > 4096:
                self.buckets.popitem(last=False)
            while samples and samples[0] <= now - window:
                samples.popleft()
            if len(samples) >= limit:
                raise HTTPException(429, "Слишком много запросов. Повторите позже.")
            samples.append(now)


def create_app(database, origin, join_limit=180):
    store = Store(Path(database))
    engine = Engine(store)
    limits = RateLimits()
    dummy_password = PASSWORDS.hash(token())
    secure_cookie = origin.startswith("https://")

    async def timers():
        while True:
            await run_in_threadpool(engine.advance)
            await asyncio.sleep(0.25)

    @asynccontextmanager
    async def lifespan(app):
        Path(database).parent.mkdir(parents=True, exist_ok=True)
        store.migrate()
        task = asyncio.create_task(timers())
        try:
            yield
        finally:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)

    @app.middleware("http")
    async def protect(request, call_next):
        if request.method not in {"GET", "HEAD", "OPTIONS"} and request.headers.get("origin") != origin:
            return JSONResponse({"detail": "Недопустимый источник запроса"}, status_code=403)
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        return response

    @app.exception_handler(GameError)
    async def game_error(request, error):
        return JSONResponse({"detail": str(error)}, status_code=409)

    def cookie(response, name, secret):
        response.set_cookie(name, secret, max_age=SESSION_SECONDS, httponly=True,
                            samesite="strict", secure=secure_cookie)

    def operator(connection, admin=False):
        with closing(store.connect()) as db:
            row = db.execute("SELECT o.username,o.role FROM operator_sessions s "
                             "JOIN operators o USING(username) WHERE digest=? AND expires>?",
                             (digest(connection.cookies.get("operator", "")), int(time.time()))).fetchone()
        if row is None:
            raise HTTPException(401, "Войдите как ведущий")
        if admin and row["role"] != "admin":
            raise HTTPException(403, "Требуются права администратора")
        return dict(row)

    def player_session(connection, game):
        with closing(store.connect()) as db:
            row = db.execute("WITH RECURSIVE linked(id) AS ("
                             "SELECT player_id FROM player_sessions WHERE digest=? AND expires>? "
                             "UNION ALL SELECT r.replay_player_id FROM participant_replays r "
                             "JOIN linked ON r.player_id=linked.id) "
                             "SELECT p.id FROM participants p JOIN linked ON p.id=linked.id "
                             "WHERE p.game_id=? AND p.active=1",
                             (digest(connection.cookies.get("player", "")), int(time.time()), game)).fetchone()
        if row is None:
            raise HTTPException(401, "Войдите в эту игру")
        return row["id"]

    def screen_session(connection, game):
        with closing(store.connect()) as db:
            row = db.execute("SELECT 1 FROM screen_sessions WHERE digest=? AND game_id=? AND expires>?",
                             (digest(connection.cookies.get("screen", "")), game, int(time.time()))).fetchone()
        if row is None:
            raise HTTPException(401, "Откройте ссылку проектора, выданную ведущим")

    @app.get("/healthz")
    def health():
        return {"status": "ok"}

    @app.post("/api/login")
    def login(payload: Login, request: Request, response: Response):
        ip = request.client.host if request.client else ""
        limits.require(("login", ip), 12, 60)
        with closing(store.connect()) as db:
            user = db.execute("SELECT * FROM operators WHERE username=?", (payload.username,)).fetchone()
        matches = verify(user["password_hash"] if user else dummy_password, payload.password)
        if not matches or user is None:
            raise HTTPException(401, "Неверное имя или пароль")
        with store.write() as db:
            db.execute("DELETE FROM operator_sessions WHERE digest=?",
                       (digest(request.cookies.get("operator", "")),))
            cookie(response, "operator", issue(db, "operator_sessions", user["username"]))
        return {"role": user["role"]}

    @app.post("/api/logout")
    def logout(request: Request, response: Response):
        with store.write() as db:
            db.execute("DELETE FROM operator_sessions WHERE digest=?",
                       (digest(request.cookies.get("operator", "")),))
        response.delete_cookie("operator", secure=secure_cookie, httponly=True, samesite="strict")
        return {"ok": True}

    @app.get("/api/host/units")
    def parents(request: Request):
        operator(request)
        with closing(store.connect()) as db:
            return dict(db.execute("SELECT id,coalesce(display_name,name) FROM units "
                                   "WHERE parent_id IS NULL AND active=1 ORDER BY name"))

    @app.get("/api/admin/questions")
    def question_bank(request: Request):
        operator(request, admin=True)
        with closing(store.connect()) as db:
            return [load(row, "payload") for row in db.execute(
                "SELECT payload FROM questions WHERE active=1 ORDER BY id")]

    @app.get("/api/admin/games")
    def admin_games(request: Request):
        operator(request, admin=True)
        with closing(store.connect()) as db:
            return [dict(row) for row in db.execute(
                "SELECT id,state,mode FROM games ORDER BY rowid DESC")]

    @app.get("/api/admin/questions/export.csv")
    def export_bank(request: Request):
        questions = question_bank(request)
        return Response(question_csv.export_questions(questions), media_type="text/csv",
                        headers={"Content-Disposition": 'attachment; filename="questions.csv"'})

    @app.post("/api/admin/questions/import.csv")
    def import_bank(payload: CSVImport, request: Request):
        operator(request, admin=True)
        with store.write() as db:
            bank = {row["id"]: load(row, "payload") for row in db.execute(
                "SELECT id,payload FROM questions WHERE active=1")}
            changes = {}
            seen = set()
            try:
                for line, row in question_csv.read_questions(payload.content):
                    key = row["id"]
                    try:
                        if key in seen:
                            raise ValueError("повторный ID")
                        if key not in bank:
                            raise ValueError("неизвестный или архивный ID")
                        seen.add(key)
                        original = bank[key]
                        if tuple(row[field] for field in ("pool", "category", "value")) != question_csv.context(original):
                            raise ValueError("pool, category и value нельзя менять через CSV")
                        edit = QuestionEdit.model_validate(question_csv.editable_fields(row)).model_dump()
                        if original["host_note"] is None and not edit["host_note"]:
                            edit["host_note"] = None
                        updated = original | edit
                        validate_questions([updated], require_board=False)
                    except ValidationError as error:
                        field = error.errors(include_input=False)[0]["loc"][0]
                        raise ValueError(f"Строка {line}: недопустимое поле {field}") from error
                    except ValueError as error:
                        raise ValueError(f"Строка {line}: {error}") from error
                    if updated != original:
                        changes[key] = updated
                if not seen:
                    raise ValueError("В CSV нет вопросов")
            except ValueError as error:
                raise HTTPException(422, str(error)) from error

            preview = digest(dump([payload.content, [(key, bank[key]) for key in sorted(seen)]]))
            if payload.preview is not None:
                if payload.preview != preview:
                    raise HTTPException(409, "Файл или банк изменился. Повторите предпросмотр.")
                db.executemany("UPDATE questions SET payload=? WHERE id=?",
                               ((dump(question), key) for key, question in changes.items()))
            return {"preview": preview, "checked": len(seen),
                    "changes": [{"id": key, "question": q["question"],
                                 "fields": [field for field in q if q[field] != bank[key][field]]}
                                for key, q in changes.items()],
                    "applied": payload.preview is not None}

    @app.post("/api/admin/questions/{question_id}")
    def edit_question(question_id: Key, edit: QuestionEdit, request: Request):
        operator(request, admin=True)
        with store.write() as db:
            row = db.execute("SELECT payload FROM questions WHERE id=? AND active=1",
                             (question_id,)).fetchone()
            if not row:
                raise HTTPException(404, "Вопрос не найден")
            question = load(row, "payload")
            question.update(edit.model_dump())
            try:
                validate_questions([question], require_board=False)
            except ValueError as error:
                raise HTTPException(422, str(error)) from error
            db.execute("UPDATE questions SET payload=? WHERE id=?", (dump(question), question_id))
        return question

    @app.get("/api/admin/sets")
    def sets(request: Request):
        operator(request, admin=True)
        with closing(store.connect()) as db:
            sets = []
            for record in db.execute("SELECT id,name FROM question_sets ORDER BY name"):
                cells = [dict(row) for row in db.execute(
                    "SELECT c.category,c.value,c.question_id,q.active FROM set_cells c "
                    "JOIN questions q ON q.id=c.question_id WHERE set_id=? ORDER BY c.category,c.value",
                    (record["id"],))]
                present = {(cell["category"], cell["value"]) for cell in cells if cell["active"]}
                expected = CHRISTMAS_BOARD if record["id"] == CHRISTMAS_SET else BOARD
                if record["id"].startswith("custom-"):
                    expected = {(cell["category"], value) for cell in cells for value in VALUES}
                sets.append(dict(record) | {"cells": cells, "valid": present == expected,
                                            "missing": sorted(expected - present)})
            return sets

    @app.get("/api/host/game-types")
    def game_types(request: Request):
        operator(request)
        with closing(store.connect()) as db:
            return [dict(row) for row in db.execute(
                "SELECT id,CASE WHEN id='initial' THEN 'Бизнес-версия' ELSE name END AS name "
                "FROM question_sets ORDER BY CASE id WHEN 'initial' THEN 0 WHEN 'christmas' THEN 1 ELSE 2 END,name"
            )]

    @app.post("/api/host/game-types")
    def add_game_type(payload: GameTypeInput, request: Request):
        operator(request)
        name = payload.name.strip()
        if not name:
            raise HTTPException(422, "Введите название игры")
        set_id = f"custom-{token()}"
        questions = []
        try:
            for line, row in question_csv.read_questions(payload.content):
                if not 1 <= len(row["id"].strip()) <= 45:
                    raise ValueError(f"Строка {line}: ID вопроса должен содержать от 1 до 45 символов")
                questions.append({
                    "id": f"{set_id}-{row['id'].strip()}", "pool": row["pool"].strip(),
                    "category": row["category"].strip(),
                    "value": int(row["value"]) if row["value"] else None,
                    "review_status": "Готов", "source_file": "CSV", "source_row": line,
                    **question_csv.editable_fields(row),
                })
            categories = {q["category"] for q in questions if q["pool"] == "main"}
            if len(categories) != 5:
                raise ValueError("В основном наборе должно быть пять категорий")
            validate_questions(questions, expected_board={(category, value)
                               for category in categories for value in VALUES})
        except ValueError as error:
            raise HTTPException(422, str(error)) from error
        with store.write() as db:
            if any(row[0].casefold() == name.casefold() for row in db.execute(
                    "SELECT name FROM question_sets UNION ALL SELECT 'Бизнес-версия'")):
                raise HTTPException(409, "Игра с таким названием уже существует")
            db.execute("INSERT INTO question_sets(id,name) VALUES(?,?)", (set_id, name))
            db.executemany("INSERT INTO questions(id,payload) VALUES(?,?)",
                           ((q["id"], dump(q)) for q in questions))
            db.executemany("INSERT INTO set_cells VALUES(?,?,?,?)",
                           ((set_id, q["category"], q["value"], q["id"])
                            for q in questions if q["pool"] == "main"))
        return {"id": set_id, "name": name}

    @app.post("/api/host/games")
    def create(payload: GameInput, request: Request):
        operator(request)
        try:
            settings = Settings(**payload.settings)
        except TypeError as error:
            raise HTTPException(422, "Неизвестный параметр игры") from error
        return {"game": engine.create(payload.parent, payload.mode, settings, payload.set_id, payload.theme)}

    @app.post("/api/host/games/{game}/{action}")
    def command(game: Key, action: Key, payload: Command, request: Request):
        operator(request)
        try:
            return engine.mutate(game, action, payload.revision, payload.request, **payload.args)
        except (TypeError, AttributeError) as error:
            raise HTTPException(422, "Недопустимые параметры команды") from error

    @app.get("/api/host/games/{game}")
    def host_snapshot(game: Key, request: Request):
        operator(request)
        return engine.snapshot(game, host=True)

    @app.post("/api/screen/{game}/invite")
    def screen_invite(game: Key, request: Request):
        operator(request)
        engine.snapshot(game)
        secret = token() + token()
        with store.write() as db:
            db.execute("DELETE FROM screen_invites WHERE expires<=? OR game_id=?",
                       (int(time.time()), game))
            db.execute("INSERT INTO screen_invites VALUES(?,?,?)",
                       (digest(secret), game, int(time.time()) + 300))
        return {"invite": secret}

    @app.post("/api/screen/{game}/access")
    def screen_access(game: Key, payload: ScreenAccess, request: Request, response: Response):
        ip = request.client.host if request.client else ""
        limits.require(("screen", ip), 40, 60)
        with store.write() as db:
            invite = db.execute("DELETE FROM screen_invites WHERE digest=? AND game_id=? AND expires>? "
                                "RETURNING digest", (digest(payload.invite), game, int(time.time()))).fetchone()
            if not invite:
                raise HTTPException(401, "Ссылка проектора истекла или уже использована")
            cookie(response, "screen", issue(db, "screen_sessions", game))
        return {"ok": True}

    @app.get("/api/screen/{game}")
    def screen_snapshot(game: Key, request: Request):
        screen_session(request, game)
        return engine.snapshot(game)

    @app.get("/api/games/{game}/join")
    def join_info(game: Key):
        state = engine.snapshot(game)
        if state["state"] not in {"lobby", "active"}:
            raise HTTPException(404, "Регистрация завершена")
        return {key: state[key] for key in ("units", "office", "theme", "title") if key in state}

    @app.get("/api/host/games/{game}/qr")
    def join_qr(game: Key, request: Request):
        try:
            screen_session(request, game)
        except HTTPException:
            operator(request)
        engine.snapshot(game)
        output = BytesIO()
        segno.make_qr(f"{origin}/play/{game}").save(output, kind="svg", scale=6)
        return Response(output.getvalue(), media_type="image/svg+xml")

    @app.post("/api/games/{game}/join")
    def join(game: Key, payload: Join, request: Request, response: Response):
        try:
            return {"player": player_session(request, game)}
        except HTTPException as error:
            if error.status_code != 401:
                raise
        ip = request.client.host if request.client else ""
        limits.require(("join", ip), join_limit, 60)
        with store.write() as db:
            player = engine.register(db, game, payload.name, payload.unit, payload.role, payload.surname)
            cookie(response, "player", issue(db, "player_sessions", player))
        return {"player": player}

    @app.get("/api/games/{game}")
    def player_snapshot(game: Key, request: Request):
        player = player_session(request, game)
        return dict(engine.snapshot(game, player), player=player)

    @app.post("/api/games/{game}/rounds/{round_id}/answer")
    def answer(game: Key, round_id: Key, payload: Answer, request: Request):
        player = player_session(request, game)
        limits.require(("answer", player), 12, 10)
        return engine.answer(game, player, round_id, payload.option, payload.request)

    @app.websocket("/ws/{game}/{view}")
    async def updates(ws: WebSocket, game: Key, view: Literal["player", "host", "screen"]):
        if ws.headers.get("origin") != origin:
            await ws.close(code=1008)
            return
        await ws.accept()
        last = None
        sent_at = 0.0
        try:
            while True:
                if view == "player":
                    player = await run_in_threadpool(player_session, ws, game)
                elif view == "host":
                    await run_in_threadpool(operator, ws)
                    player = None
                else:
                    await run_in_threadpool(screen_session, ws, game)
                    player = None
                state = await run_in_threadpool(engine.snapshot, game, player, host=view == "host")
                if player:
                    state["player"] = player
                if state["revision"] != last or time.monotonic() - sent_at >= 5:
                    await ws.send_json(state)
                    last, sent_at = state["revision"], time.monotonic()
                try:
                    message = await asyncio.wait_for(ws.receive(), timeout=0.5)
                    if message["type"] == "websocket.disconnect":
                        return
                except TimeoutError:
                    pass
        except (HTTPException, GameError):
            await ws.close(code=1008)
        except WebSocketDisconnect:
            pass

    app.mount("/static", StaticFiles(directory=STATIC), name="static")

    @app.get("/")
    @app.get("/play/{game}")
    @app.get("/host")
    @app.get("/screen/{game}")
    @app.get("/admin")
    def player_page(game: str = ""):
        return FileResponse(STATIC / "index.html")

    return app


def application():
    return create_app(os.environ.get("QUIZ_DATABASE", "instance/quiz.sqlite3"),
                      os.environ.get("QUIZ_ORIGIN", "http://127.0.0.1:8000"),
                      int(os.environ.get("QUIZ_JOIN_LIMIT", "180")))
