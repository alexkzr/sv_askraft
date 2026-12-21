from pathlib import Path
import csv
from io import StringIO
import tempfile
import unittest

from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from quiz.api import create_app
from quiz.auth import add_operator
from quiz.store import Store, seed
from test_engine import DATA, cleanup_database


ORIGIN = "http://testserver"
HEADERS = {"Origin": ORIGIN}
TEST_LOGIN = {"username": "operator-test", "password": "synthetic-password-for-test"}


class ApiTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(cleanup_database, directory)
        database = Path(directory.name) / "game.sqlite3"
        store = Store(database)
        store.migrate()
        seed(store, DATA)
        add_operator(store, TEST_LOGIN["username"], TEST_LOGIN["password"], "host")
        add_operator(store, "admin-test", TEST_LOGIN["password"], "admin")
        self.app = create_app(database, ORIGIN)
        self.host = self.enterContext(TestClient(self.app))
        self.player = TestClient(self.app)
        self.addCleanup(self.player.close)

    def create(self):
        self.assertEqual(200, self.host.post("/api/login", json=TEST_LOGIN, headers=HEADERS).status_code)
        response = self.host.post("/api/host/games", headers=HEADERS, json={
            "parent": "p02", "mode": "individual", "settings": {"delay": 0}})
        self.assertEqual(200, response.status_code, response.text)
        return response.json()["game"]

    def command(self, game, action, args=None):
        revision = self.host.get(f"/api/host/games/{game}").json()["revision"]
        response = self.host.post(f"/api/host/games/{game}/{action}", headers=HEADERS, json={
            "revision": revision, "request": action, "args": args or {}})
        self.assertEqual(200, response.status_code, response.text)
        return response.json()["result"]

    def test_active_qr_and_remove_player(self):
        game = self.create()
        base = f"/api/games/{game}"
        unit = next(iter(self.player.get(f"{base}/join").json()["units"]))
        old_player = self.player.post(f"{base}/join", headers=HEADERS, json={"name": "Участник", "unit": unit}).json()["player"]
        self.command(game, "start")
        first_round = self.command(game, "open", {"category": "Отчеты", "value": 10})
        self.command(game, "display", {"display": "qr"})
        invite = self.host.post(f"/api/screen/{game}/invite", headers=HEADERS).json()["invite"]
        with TestClient(self.app) as screen:
            self.assertEqual(200, screen.post(f"/api/screen/{game}/access", headers=HEADERS,
                                              json={"invite": invite}).status_code)
            self.assertEqual("qr", screen.get(f"/api/screen/{game}").json()["display"])
            self.assertEqual(200, screen.get(f"/api/host/games/{game}/qr").status_code)
        with TestClient(self.app) as newcomer:
            self.assertEqual(200, newcomer.post(f"{base}/join", headers=HEADERS,
                                                 json={"name": "Опоздавший", "unit": unit}).status_code)
            self.assertNotIn("options", newcomer.get(base).json()["round"])
            self.command(game, "remove_player", {"player": old_player})
            self.assertEqual(401, self.player.get(base).status_code)
            self.assertEqual(0, newcomer.get(base).json()["round"]["eligible_count"])
            self.command(game, "cancel", {"round_id": first_round, "reason": "Тест"})
            fresh = self.host.get(f"/api/host/games/{game}").json()
            response = self.host.post(f"/api/host/games/{game}/open", headers=HEADERS, json={
                "revision": fresh["revision"], "request": "next-question",
                "args": {"category": "Отчеты", "value": 20}})
            self.assertEqual(200, response.status_code, response.text)
            self.assertEqual(4, len(newcomer.get(base).json()["round"]["options"]))

    def test_custom_game_type_keeps_bank_and_theme_separate(self):
        import json
        from quiz.question_csv import export_questions

        self.create()
        questions = json.loads((DATA / "questions.json").read_text(encoding="utf-8-sig"))
        questions = [dict(q, category=f"Новая тема {q['category']}") for q in questions
                     if q["pool"] == "main"]
        content = export_questions(questions).decode("utf-8-sig")
        catalog = "/api/host/game-types"
        self.assertEqual(self.host.post(catalog, headers=HEADERS,
                                       json={"name": "Пустая", "content": "invalid"}).status_code, 422)
        pack = self.host.post(catalog, headers=HEADERS, json={"name": "Тестовый набор", "content": content})
        self.assertEqual(pack.status_code, 200, pack.text)
        self.assertIn(pack.json(), self.host.get(catalog).json())
        self.assertEqual(self.host.post(catalog, headers=HEADERS,
                                       json={"name": "Тестовый набор", "content": content}).status_code, 409)
        created = self.host.post("/api/host/games", headers=HEADERS, json={
            "parent": "p02", "mode": "individual", "set_id": pack.json()["id"], "theme": "christmas",
        })
        self.assertEqual(created.status_code, 200, created.text)
        game = created.json()["game"]
        join = self.player.get(f"/api/games/{game}/join").json()
        self.assertFalse(join["office"])
        self.assertEqual((join["theme"], join["title"]), ("christmas", "Тестовый набор"))
        self.command(game, "start")
        snapshot = self.host.get(f"/api/host/games/{game}").json()
        self.assertEqual(len(snapshot["board"]), 25)
        self.assertTrue(all(cell["category"].startswith("Новая тема ") for cell in snapshot["board"]))
        replay = self.command(game, "replay")
        replay_state = self.host.get(f"/api/host/games/{replay}").json()
        self.assertEqual((replay_state["theme"], replay_state["title"]), ("christmas", "Тестовый набор"))

    def test_scoped_login_and_origin(self):
        self.assertEqual(403, self.host.post("/api/login", json=TEST_LOGIN).status_code)
        self.assertEqual(401, self.player.get("/api/admin/questions").status_code)
        game = self.create()
        self.assertEqual(403, self.host.get("/api/admin/questions").status_code)
        self.assertEqual(401, self.player.get(f"/api/host/games/{game}").status_code)
        self.assertEqual(404, self.player.get("/data/questions.json").status_code)
        self.assertTrue(self.host.get(f"/api/host/games/{game}/qr").headers["content-type"]
                        .startswith("image/svg+xml"))
        with self.assertRaises(WebSocketDisconnect):
            with self.player.websocket_connect(f"/ws/{game}/player", headers={"Origin": "http://elsewhere"}):
                pass

    def test_player_reconnect_and_answer_retry(self):
        game = self.create()
        base = f"/api/games/{game}"
        unit = next(iter(self.player.get(f"{base}/join").json()["units"]))
        payload = {"name": "<Тест>", "unit": unit, "role": "other"}
        first = self.player.post(f"{base}/join", headers=HEADERS, json=payload).json()
        self.assertEqual(first, self.player.post(f"{base}/join", headers=HEADERS, json=payload).json())
        self.assertEqual(401, self.player.get("/api/games/another-game").status_code)
        self.command(game, "start")
        round_id = self.command(game, "open", {"category": "Отчеты", "value": 10})
        with self.player.websocket_connect(f"/ws/{game}/player", headers=HEADERS) as socket:
            initial = socket.receive_json()["round"]
        with self.player.websocket_connect(f"/ws/{game}/player", headers=HEADERS) as socket:
            reconnect = socket.receive_json()["round"]
        self.assertEqual(initial["options"], reconnect["options"])
        self.assertNotIn("correct", initial)
        self.assertNotIn("host_note", initial)
        answer = {"option": initial["options"][0]["id"], "request": "test-answer-request"}
        route = f"{base}/rounds/{round_id}/answer"
        first = self.player.post(route, json=answer, headers=HEADERS)
        self.assertEqual(200, first.status_code, first.text)
        self.assertTrue(first.json()["accepted"])
        self.assertEqual(first.json(), self.player.post(route, json=answer, headers=HEADERS).json())

    def test_projector_screen_session_isolated(self):
        game = self.create()
        self.command(game, "display", {"display": "team"})
        self.assertEqual(401, self.player.get(f"/api/screen/{game}").status_code)
        route = f"/api/screen/{game}/invite"
        self.assertEqual(401, self.player.post(route, headers=HEADERS, json={}).status_code)
        invite = self.host.post(route, headers=HEADERS, json={}).json()
        route = f"/api/screen/{game}/access"
        self.assertEqual(200, self.player.post(route, headers=HEADERS, json=invite).status_code)
        self.assertEqual(401, self.player.post(route, headers=HEADERS, json=invite).status_code)
        self.assertEqual(401, self.player.get(f"/api/host/games/{game}").status_code)
        self.assertEqual(401, self.player.get("/api/admin/questions").status_code)
        self.assertEqual(401, self.player.get("/api/screen/another-game").status_code)
        with self.player.websocket_connect(f"/ws/{game}/screen", headers=HEADERS) as screen:
            snapshot = screen.receive_json()
        self.assertEqual("team", snapshot["display"])
        self.assertNotIn("settings", snapshot)

    def test_admin_edit_preserves_started_game_and_original_options(self):
        game = self.create()
        self.command(game, "start")
        login = {"username": "admin-test", "password": TEST_LOGIN["password"]}
        self.assertEqual(200, self.host.post("/api/login", json=login, headers=HEADERS).status_code)
        sets = self.host.get("/api/admin/sets").json()
        self.assertEqual(25, len(sets[0]["cells"]))
        self.assertTrue(sets[0]["valid"])
        route = "/api/admin/questions/main-001"
        original = self.host.get("/api/admin/questions").json()[0]
        edit = {key: original[key] for key in ("question", "options", "correct_index",
                                                "host_note", "cat_in_bag", "tie_break")}
        invalid = edit | {"options": ["a"] * 4}
        self.assertEqual(422, self.host.post(route, json=invalid, headers=HEADERS).status_code)
        edited = edit | {"question": "Синтетический вопрос для теста"}
        self.assertEqual(200, self.host.post(route, json=edited, headers=HEADERS).status_code)
        self.command(game, "open", {"category": "Отчеты", "value": 10})
        snapshot = self.host.get(f"/api/host/games/{game}").json()
        self.assertEqual(original["question"], snapshot["round"]["question"])

    def test_csv_export_preview_and_atomic_apply(self):
        prefix = "/api/admin/questions"
        game = self.create()
        self.command(game, "start")
        self.assertEqual(403, self.host.get(f"{prefix}/export.csv").status_code)
        login = {"username": "admin-test", "password": TEST_LOGIN["password"]}
        self.assertEqual(200, self.host.post("/api/login", json=login, headers=HEADERS).status_code)
        exported = self.host.get(f"{prefix}/export.csv")
        self.assertEqual(200, exported.status_code)
        self.assertTrue(exported.content.startswith(b"\xef\xbb\xbf"))
        raw = exported.content.decode("utf-8-sig")
        route = f"{prefix}/import.csv"

        def upload(content, **extra):
            return self.host.post(route, json={"content": content, **extra}, headers=HEADERS)

        unchanged = upload(raw)
        self.assertEqual(200, unchanged.status_code, unchanged.text)
        self.assertEqual([], unchanged.json()["changes"])
        reader = csv.DictReader(StringIO(raw), delimiter=";")
        rows = list(reader)
        updated_text = 'Новый тест; "кавычки"\nСледующая строка'
        rows[0]["question"] = updated_text
        rows[0]["correct_option"] = "2"
        rows[1]["correct_option"] = "5"

        def encode(items):
            output = StringIO()
            writer = csv.DictWriter(output, reader.fieldnames, delimiter=";")
            writer.writeheader()
            writer.writerows(items)
            return output.getvalue()

        self.assertEqual(422, upload(encode(rows[:2])).status_code)
        self.assertEqual(422, upload(encode(rows[:1] * 2)).status_code)
        self.assertEqual(422, upload(encode([rows[0] | {"id": "unknown"}])).status_code)
        original = self.host.get(prefix).json()[0]
        self.assertNotEqual(updated_text, original["question"])
        content = encode(rows[:1])
        preview = upload(content).json()
        self.assertEqual(1, preview["checked"])
        self.assertEqual(["question", "correct_index"], preview["changes"][0]["fields"])
        self.assertEqual(original, self.host.get(prefix).json()[0])
        self.assertEqual(409, upload(content + "\n", preview=preview["preview"]).status_code)
        self.assertTrue(upload(content, preview=preview["preview"]).json()["applied"])
        changed = self.host.get(prefix).json()[0]
        self.assertEqual(updated_text, changed["question"])
        self.assertEqual(1, changed["correct_index"])
        self.assertEqual(409, upload(content, preview=preview["preview"]).status_code)
        self.command(game, "open", {"category": "Отчеты", "value": 10})
        self.assertEqual(original["question"], self.host.get(f"/api/host/games/{game}").json()["round"]["question"])

    def test_csv_escapes_spreadsheet_formulas_and_preserves_text(self):
        from quiz.question_csv import escape_cell, unescape_cell

        for value in ("=1+1", " +1", "@example", "-черта", "'апостроф", "\tтекст"):
            self.assertTrue(escape_cell(value).startswith("'"))
            self.assertEqual(value, unescape_cell(escape_cell(value)))
        self.assertEqual("Обычный текст", escape_cell("Обычный текст"))

    def test_office_join_requires_surname_without_unit(self):
        self.create()
        created = self.host.post("/api/host/games", headers=HEADERS, json={"mode": "individual"})
        self.assertEqual(200, created.status_code)
        base = f"/api/games/{created.json()['game']}"
        self.assertEqual({"units": {}, "office": True, "theme": "christmas"}, self.player.get(f"{base}/join").json())
        self.assertEqual(409, self.player.post(f"{base}/join", headers=HEADERS,
                                               json={"name": "Анна"}).status_code)
        response = self.player.post(f"{base}/join", headers=HEADERS,
                                    json={"name": "Анна", "surname": "Орлова"})
        self.assertEqual(200, response.status_code)
        snapshot = self.player.get(base).json()
        self.assertEqual("Анна Орлова", snapshot["players"][0]["name"])
        self.assertEqual("", snapshot["players"][0]["unit_id"])

    def test_business_join_requires_unit_from_lobby(self):
        game = self.create()
        base = f"/api/games/{game}"
        for unit in ("", "unknown-unit"):
            response = self.player.post(f"{base}/join", headers=HEADERS,
                                        json={"name": "Тест", "unit": unit})
            self.assertIn(response.status_code, (400, 409, 422))
            self.assertEqual("Выберите подразделение из списка", response.json()["detail"])
        unit = next(iter(self.player.get(f"{base}/join").json()["units"]))
        response = self.player.post(f"{base}/join", headers=HEADERS, json={"name": "Тест", "unit": unit})
        self.assertEqual(200, response.status_code)
        self.assertEqual(unit, self.player.get(base).json()["players"][0]["unit_id"])

    def test_replay_is_accessible_to_existing_player_session(self):
        game = self.create()
        base = f"/api/games/{game}"
        unit = next(iter(self.player.get(f"{base}/join").json()["units"]))
        original = self.player.post(f"{base}/join", headers=HEADERS,
                                    json={"name": "Тест", "unit": unit, "role": "other"}).json()["player"]
        self.command(game, "start")
        replay = self.command(game, "replay")
        next_game = self.player.get(f"/api/games/{replay}")
        self.assertEqual(200, next_game.status_code)
        self.assertNotEqual(original, next_game.json()["player"])
        self.assertEqual(replay, self.player.get(base).json()["replay"])
        self.assertEqual(403, self.host.get("/api/admin/games").status_code)
