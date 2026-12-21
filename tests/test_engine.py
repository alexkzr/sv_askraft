from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import copy
import json
import os
from pathlib import Path
import tempfile
import time
import unittest

from quiz.engine import Engine, GameError, Settings, places
from quiz.store import Store, seed, validate_questions


DATA = Path(os.environ.get("QUIZ_TEST_DATA", "data"))


def cleanup_database(directory):
    for attempt in range(5):
        try:
            directory.cleanup()
            return
        except OSError as error:
            if getattr(error, "winerror", None) not in {32, 145} or attempt == 4:
                raise
            time.sleep(0.1)


class EngineTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(cleanup_database, directory)
        self.store = Store(Path(directory.name) / "game.sqlite3")
        self.store.migrate()
        seed(self.store, DATA)
        self.now = 100_000
        self.engine = Engine(self.store, lambda: self.now)
        self.game = self.engine.create("p02", "mixed")
        self.unit = next(iter(self.state()["units"]))
        self.requests = 0

    def state(self, player=None):
        return self.engine.snapshot(self.game, player)

    def action(self, action, **args):
        self.requests += 1
        return self.engine.mutate(self.game, action, self.state()["revision"], str(self.requests), **args)

    def join(self):
        return self.engine.join(self.game, "Тест", self.unit, "secretary")

    def start(self):
        self.action("start")

    def open(self, category="Отчеты", value=10):
        return self.action("open", category=category, value=value)["result"]

    def option(self, player, round_id, correct=True):
        with closing(self.store.connect()) as db:
            row = db.execute("SELECT e.options,q.payload FROM eligible e JOIN rounds r ON e.round_id=r.id "
                             "JOIN game_questions q ON q.game_id=r.game_id AND q.id=r.question_id "
                             "WHERE e.player_id=? AND e.round_id=?", (player, round_id)).fetchone()
        index = json.loads(row["payload"])["correct_index"]
        return next(key for key, value in json.loads(row["options"]).items() if (value == index) == correct)

    def test_remove_player_excludes_current_answer_and_preserves_history(self):
        removed, remaining = self.join(), self.join()
        self.start()
        first = self.open()
        self.now += 2100
        self.engine.answer(self.game, removed, first, self.option(removed, first), "first")
        self.action("cancel", round_id=first, reason="Подготовка следующего раунда")
        second = self.open(value=20)
        self.now += 2100
        self.engine.answer(self.game, removed, second, self.option(removed, second), "second")
        self.action("remove_player", player=removed)
        state = self.state()
        self.assertEqual([remaining], [player["id"] for player in state["players"]])
        self.assertEqual((0, 1), (state["round"]["answered_count"], state["round"]["eligible_count"]))
        with self.assertRaises(GameError):
            self.engine.answer(self.game, removed, second, self.option(removed, second), "second")
        self.engine.answer(self.game, remaining, second, self.option(remaining, second), "remaining")
        self.assertEqual(remaining, self.state()["round"]["winner"])
        with closing(self.store.connect()) as db:
            self.assertEqual(2, db.execute("SELECT count(*) FROM answers WHERE player_id=?",
                                           (removed,)).fetchone()[0])

    def test_seed_exact_and_idempotent(self):
        questions = json.loads((DATA / "questions.json").read_text(encoding="utf-8-sig"))
        with self.store.write() as db:
            self.assertEqual(questions, [json.loads(row[0]) for row in
                                        db.execute("SELECT payload FROM questions ORDER BY rowid")])
            self.assertEqual(25, db.execute("SELECT count(*) FROM set_cells").fetchone()[0])
            self.assertEqual(25, sum(q["tie_break"] for q in questions))
            self.assertEqual(3, sum(q["cat_in_bag"] for q in questions))
            self.assertEqual(39, sum(q["pool"] == "reserve" for q in questions))
            self.assertEqual((11, 65), tuple(db.execute(
                "SELECT sum(parent_id IS NULL),sum(parent_id IS NOT NULL) FROM units").fetchone()))
            db.execute("UPDATE questions SET active=0 WHERE id=?", (questions[0]["id"],))
        self.store.migrate()
        seed(self.store, DATA)
        with closing(self.store.connect()) as db:
            self.assertEqual((64, 63), tuple(db.execute("SELECT count(*),sum(active) FROM questions").fetchone()))

    def test_validation(self):
        questions = json.loads((DATA / "questions.json").read_text(encoding="utf-8-sig"))
        for field, value in [("options", ["a", "a", "b", "c"]), ("value", 11), ("correct_index", 4)]:
            broken = copy.deepcopy(questions)
            broken[0][field] = value
            with self.subTest(field=field), self.assertRaises(ValueError):
                validate_questions(broken)
        broken = copy.deepcopy(questions)
        broken[0]["value"] = broken[1]["value"]
        with self.assertRaises(ValueError):
            validate_questions(broken)

    def test_timing_snapshot_and_pause(self):
        first, second = self.join(), self.join()
        self.start()
        with self.store.write() as db:
            db.execute("UPDATE questions SET active=0 WHERE id='main-001'")
        round_id = self.open()
        self.assertNotIn("options", self.state(first)["round"])
        option = self.option(first, round_id)
        with self.assertRaises(GameError):
            self.engine.answer(self.game, first, round_id, option, "first")
        self.now += 4000
        options = self.state(first)["round"]["options"]
        self.assertEqual(options, self.state(first)["round"]["options"])
        self.engine.answer(self.game, first, round_id, option, "first")
        self.assertNotIn("correct", self.state(first)["round"])
        self.action("pause", round_id=round_id)
        self.now += 100_000
        with self.assertRaises(GameError):
            self.engine.answer(self.game, second, round_id, self.option(second, round_id), "second")
        self.action("resume", round_id=round_id)
        self.now = self.state()["round"]["deadline"]
        with self.assertRaises(GameError):
            self.engine.answer(self.game, second, round_id, self.option(second, round_id), "second")
        restarted = Engine(self.store, lambda: self.now)
        self.assertEqual(first, restarted.snapshot(self.game)["round"]["winner"])
        self.assertEqual({"accepted": True, "round": round_id},
                         restarted.answer(self.game, first, round_id, option, "first"))

    def test_thirty_concurrent_answers_and_retry(self):
        players = [self.join() for _ in range(30)]
        self.start()
        round_id = self.open(value=50)
        self.now += 7000
        requests = [(self.game, player, round_id, self.option(player, round_id), player)
                    for player in players]
        with ThreadPoolExecutor(max_workers=15) as pool:
            results = list(pool.map(lambda args: self.engine.answer(*args), requests + requests[:1]))
        self.assertTrue(all(result["accepted"] for result in results))
        with closing(self.store.connect()) as db:
            scores = [row[0] for row in db.execute("SELECT delta FROM score_events ORDER BY delta DESC")]
            self.assertEqual(30, db.execute("SELECT count(*) FROM answers").fetchone()[0])
        self.assertEqual([50] + [30] * 29, scores)
        with self.assertRaises(GameError):
            self.action("oral", round_id=round_id, player=players[0])

    def test_roster_concurrency_and_host_retry(self):
        players = [self.join() for _ in range(3)]
        for player in players[:1]:
            self.action("roster", player=player, name="Тест", role="secretary",
                        unit=self.unit, counting=True)
        revision = self.state()["revision"]

        def assign(player):
            try:
                return self.engine.mutate(self.game, "roster", revision, player, player=player,
                                          name="Тест", role="secretary", unit=self.unit, counting=True)
            except GameError:
                return None

        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertEqual(1, sum(result is not None for result in pool.map(assign, players[1:])))
        self.assertEqual(2, sum(player["counting"] for player in self.state()["players"]))
        revision = self.state()["revision"]
        result = self.engine.mutate(self.game, "start", revision, "start")
        self.assertEqual(result, self.engine.mutate(self.game, "start", revision, "start"))

    def test_oral_and_compensation(self):
        player = self.join()
        self.action("roster", player=player, name="Тест", role="secretary",
                    unit=self.unit, counting=True)
        self.start()
        round_id = self.open()
        self.now += 2000
        self.engine.answer(self.game, player, round_id, self.option(player, round_id, False), "wrong")
        self.assertEqual("oral_pending", self.state()["round"]["phase"])
        self.assertNotIn("correct", self.state()["round"])
        self.action("oral", round_id=round_id, player=player)
        self.assertEqual(10, self.state()["teams"][self.unit])
        self.assertIn("correct", self.state()["round"])
        with self.assertRaises(GameError):
            self.action("oral", round_id=round_id, player=player)
        self.action("cancel", round_id=round_id, reason="Проверка отмены")
        self.assertEqual(0, self.state()["teams"][self.unit])
        self.assertIn(1, [cell["used"] for cell in self.state()["board"]])

    def test_reserve_replacement(self):
        self.start()
        round_id = self.open()
        self.action("cancel", round_id=round_id, reason="Ошибочно открыли", replacement="reserve-009")
        replacement = self.open()
        self.assertNotEqual(round_id, replacement)
        self.assertEqual(10, self.state()["round"]["value"])

    def test_cat_and_tie_without_ordinary_points(self):
        first, second = self.join(), self.join()
        self.start()
        self.assertTrue(all("cat" not in cell for cell in self.state()["board"]))
        cat_count = 0
        for cell in self.state()["board"]:
            round_id = self.open(cell["category"], cell["value"])
            opened = self.state()["round"]
            if opened["cat"]:
                cat_count += 1
                self.assertEqual(100, opened["value"])
            self.now = opened["deadline"]
            self.action("oral", round_id=round_id)
        self.assertEqual(3, cat_count)
        tie_id = self.action("tie", contest="individual")["result"]
        self.now += 2000
        for player in (first, second):
            self.engine.answer(self.game, player, tie_id, self.option(player, tie_id), player)
        self.assertEqual({"individual": [first]}, self.state()["outcomes"])
        self.assertEqual([0, 0], [p["score"] for p in self.state()["players"]])
        self.action("finish")
        self.assertEqual("finished", self.state()["state"])

    def test_scoring_examples(self):
        self.assertEqual([50, 34, 30, 20, 12], [
            Settings().award(50, seconds * 1000, i == 0)
            for i, seconds in enumerate([2, 3, 5, 10, 14])])
        self.assertEqual([5, 5, 6, 8, 10, 20], [
            Settings(scoring="fixed").award(value, 0, False) for value in (10, 20, 30, 40, 50, 100)])
        self.assertEqual(60, Settings().award(100, 5000, False))
        self.assertEqual(3, Settings(scoring="fixed", minimum=0, fixed=25).award(10, 0, False))
        self.assertEqual(10, Settings(minimum=100).award(10, 0, False))
        self.assertEqual(0, Settings(scoring="classic").award(10, 0, False))
        with self.assertRaises(GameError):
            Settings(high=5, low=10)

    def test_round_outcomes_are_personal_and_projector_lists_correct_players(self):
        first, second, wrong = [self.join() for _ in range(3)]
        self.start()
        round_id = self.open(value=50)
        self.now += 4000
        self.engine.answer(self.game, first, round_id, self.option(first, round_id), "first")
        self.now += 3000
        self.engine.answer(self.game, second, round_id, self.option(second, round_id), "second")
        pending = self.state(second)["round"]
        self.assertEqual(self.option(second, round_id), pending["selected_option"])
        self.assertNotIn("own_correct", pending)
        self.assertNotIn("correct_option", pending)
        self.assertNotIn("awards", self.state()["round"])
        self.engine.answer(self.game, wrong, round_id, self.option(wrong, round_id, False), "wrong")
        self.assertEqual([50, 30, 0],
                         [self.state(p)["round"]["own_award"] for p in (first, second, wrong)])
        self.assertTrue(self.state(second)["round"]["own_correct"])
        wrong_view = self.state(wrong)["round"]
        self.assertFalse(wrong_view["own_correct"])
        self.assertNotEqual(wrong_view["selected_option"], wrong_view["correct_option"])
        self.assertEqual([(first, 50), (second, 30)], [
            (row["player_id"], row["points"]) for row in self.state()["round"]["awards"]])
        with self.store.write() as db:
            db.execute("UPDATE game_questions SET used=1 WHERE game_id=? AND tie_pool=0", (self.game,))
        self.action("finish")
        self.assertEqual({first: 1, second: 2, wrong: 3}, self.state()["places"]["individual"])
        self.assertEqual({"a": 1, "b": 1, "c": 3}, places({"a": 10, "b": 10, "c": 5}, ["a", "b"]))
        self.assertEqual({"b": 1, "a": 2, "c": 3}, places({"a": 10, "b": 10, "c": 5}, ["b"]))

    def test_replay_preserves_old_scores_and_copies_roster(self):
        player = self.join()
        self.action("roster", player=player, name="Тест", role="secretary",
                    unit=self.unit, counting=True)
        self.start()
        round_id = self.open()
        self.now += 2000
        self.engine.answer(self.game, player, round_id, self.option(player, round_id), "answer")
        another_round = self.open(value=20)
        replay_id = self.action("replay")["result"]
        self.assertEqual(replay_id, self.action("replay")["result"])
        prior = self.state()
        self.assertEqual((prior["state"], prior["players"][0]["score"]), ("aborted", 10))
        self.assertEqual((prior["round"]["id"], prior["round"]["phase"]), (another_round, "cancelled"))
        replay = self.engine.snapshot(replay_id)
        self.assertEqual("lobby", replay["state"])
        self.assertEqual((replay["players"][0]["name"], replay["players"][0]["counting"],
                          replay["players"][0]["score"]), ("Тест", 1, 0))
        self.assertNotEqual(player, replay["players"][0]["id"])
