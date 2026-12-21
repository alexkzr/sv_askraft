from dataclasses import asdict, dataclass
from fractions import Fraction
import json
import secrets
import time

from .store import BOARD, CHRISTMAS_BOARD, CHRISTMAS_PREFIX, CHRISTMAS_SET, VALUES, dump


class GameError(ValueError):
    pass


@dataclass(frozen=True)
class Settings:
    scoring: str = "dynamic"
    delay: int = 2000
    duration: int = 15000
    cat_value: int = 100
    minimum: int = 5
    fixed: int = 20
    high: int = 80
    low: int = 20

    def __post_init__(self):
        bounds = {"delay": (0, 60000), "duration": (1, 600000),
                  "cat_value": (1, 10000), "minimum": (0, 10000),
                  "fixed": (0, 100), "high": (0, 100), "low": (0, 100)}
        for field, (low, high) in bounds.items():
            value = getattr(self, field)
            if type(value) is not int or not low <= value <= high:
                raise GameError(f"Недопустимый параметр: {field}")
        if self.scoring not in {"classic", "fixed", "dynamic"} or self.high < self.low:
            raise GameError("Недопустимый режим или диапазон баллов")

    def award(self, value, elapsed, first):
        if first:
            return value
        if self.scoring == "classic":
            return 0
        percent = self.fixed
        if self.scoring == "dynamic":
            ratio = Fraction(min(self.duration, max(0, elapsed)), self.duration)
            percent = self.high - (self.high - self.low) * ratio
        return min(value, max(self.minimum, int(Fraction(value * percent, 100) + Fraction(1, 2))))


def load(row, column):
    return json.loads(row[column])


def one(db, query, *params):
    row = db.execute(query, params).fetchone()
    if row is None:
        raise GameError("Запись не найдена")
    return row


def token():
    return secrets.token_urlsafe(16)


def bump(db, game, action, details):
    revision = db.execute("UPDATE games SET revision=revision+1 WHERE id=? RETURNING revision",
                          (game,)).fetchone()[0]
    db.execute("INSERT INTO audit_events VALUES(?,?,?,?)", (game, revision, action, dump(details)))
    return revision


def totals(db, game):
    return [dict(row) for row in db.execute(
        "SELECT p.id,p.name,p.unit_id,p.role,p.counting,coalesce(sum(s.delta),0) AS score "
        "FROM participants p LEFT JOIN score_events s ON p.id=s.player_id WHERE p.game_id=? AND p.active=1 "
        "GROUP BY p.id ORDER BY score DESC,p.id", (game,))]


def standings(db, game, contest):
    players = totals(db, game)
    if contest == "individual":
        return {p["id"]: p["score"] for p in players}
    teams = {}
    for player in players:
        if player["counting"]:
            unit = player["unit_id"]
            teams[unit] = teams.get(unit, 0) + player["score"]
    return teams


def places(scores, winners):
    winner = winners[0] if len(winners) == 1 else None
    order = sorted(scores, key=lambda key: (-scores[key], key != winner, key))
    result = {}
    previous = None
    for index, key in enumerate(order, 1):
        rank_key = (scores[key], key == winner)
        if rank_key != previous:
            position = index
        result[key] = position
        previous = rank_key
    return result


class Engine:
    def __init__(self, store, clock=None):
        self.store = store
        self.clock = clock or (lambda: time.time_ns() // 1_000_000)

    def create(self, parent, mode, settings=Settings(), set_id=None, theme=None):
        if mode not in {"individual", "team", "mixed"}:
            raise GameError("Неизвестный режим игры")
        with self.store.write() as db:
            if set_id is not None:
                one(db, "SELECT id FROM question_sets WHERE id=?", set_id)
            units = {}
            if parent or mode != "individual":
                one(db, "SELECT id FROM units WHERE id=? AND parent_id IS NULL AND active=1", parent)
                units = dict(db.execute("SELECT id,coalesce(display_name,name) FROM units "
                                        "WHERE parent_id=? AND active=1", (parent,)))
            game = token()
            db.execute("INSERT INTO games(id,parent_id,units,settings,mode,set_id,theme) VALUES(?,?,?,?,?,?,?)",
                       (game, parent, dump(units), dump(asdict(settings)), mode, set_id, theme))
            return game

    def join(self, game, name, unit, role):
        with self.store.write() as db:
            return self.register(db, game, name, unit, role)

    def register(self, db, game, name, unit, role, surname=""):
        name = name.strip()
        surname = surname.strip()
        session = one(db, "SELECT * FROM games WHERE id=?", game)
        if not session["parent_id"]:
            if not name or not surname:
                raise GameError("Укажите имя и фамилию")
            name, unit, role = f"{name} {surname}", "", "other"
        elif unit not in load(session, "units"):
            raise GameError("Выберите подразделение из списка")
        if not 1 <= len(name) <= 80 or role not in {"leader", "secretary", "other"}:
            raise GameError("Проверьте имя участника (до 80 символов)")
        if session["state"] not in {"lobby", "active"} or (unit and unit not in load(session, "units")):
            raise GameError("Вход в игру недоступен")
        player = token()
        db.execute("INSERT INTO participants(id,game_id,name,role,unit_id) VALUES(?,?,?,?,?)",
                   (player, game, name, role, unit))
        bump(db, game, "join", {"player": player})
        return player

    def mutate(self, game, action, revision, request, **args):
        if action not in {"start", "roster", "remove_player", "open", "pause", "resume", "oral", "cancel",
                          "finish", "tie", "display", "replay"} or not request:
            raise GameError("Неизвестное действие или отсутствует ключ запроса")
        signature = json.dumps([action, args], sort_keys=True, ensure_ascii=False)
        with self.store.write() as db:
            cached = db.execute("SELECT action,result FROM commands WHERE game_id=? AND request_id=?",
                                (game, request)).fetchone()
            if cached:
                if cached["action"] != signature:
                    raise GameError("Ключ уже использован для другого действия")
                return load(cached, "result")
            session = one(db, "SELECT * FROM games WHERE id=?", game)
            now = self.clock()
            if session["revision"] != revision:
                raise GameError("Состояние изменилось. Обновите игру")
            result = getattr(self, "_" + action)(db, session, now, **args)
            result = {"result": result, "revision": bump(db, game, action, args)}
            db.execute("INSERT INTO commands VALUES(?,?,?,?)", (game, request, signature, dump(result)))
            return result

    def _start(self, db, session, now, set_id=None):
        if session["state"] != "lobby":
            raise GameError("Игра уже запущена")
        game = session["id"]
        set_id = session["set_id"] or set_id
        if set_id is None:
            christmas_ready = db.execute("SELECT 1 FROM question_sets WHERE id=?", (CHRISTMAS_SET,)).fetchone()
            set_id = CHRISTMAS_SET if not session["parent_id"] and christmas_ready else "initial"
        christmas = set_id == CHRISTMAS_SET
        rows = list(db.execute("SELECT c.category,c.value,q.id,q.payload FROM set_cells c "
                               "JOIN questions q ON q.id=c.question_id WHERE set_id=? AND q.active=1",
                               (set_id,)))
        categories = {r["category"] for r in rows}
        expected = (CHRISTMAS_BOARD if christmas else BOARD) if set_id in {"initial", CHRISTMAS_SET} else {
            (category, value) for category in categories for value in VALUES
        }
        if len(expected) != 25 or {(r["category"], r["value"]) for r in rows} != expected:
            raise GameError("В наборе должны быть все 25 ячеек")
        db.executemany("INSERT INTO game_questions VALUES(?,?,?,?,?,0,0)",
                       ((game, r["id"], r["category"], r["value"], r["payload"]) for r in rows))
        if set_id == "initial":
            candidates = db.execute("SELECT * FROM questions WHERE active=1 AND id NOT GLOB ? AND id NOT GLOB ?",
                                    (f"{CHRISTMAS_PREFIX}*", "custom-*"))
        else:
            candidates = db.execute("SELECT * FROM questions WHERE active=1 AND id GLOB ?", (f"{set_id}-*",))
        for row in candidates:
            q = load(row, "payload")
            if q["pool"] == "reserve" and q["review_status"] == "Готов":
                db.execute("INSERT INTO game_questions VALUES(?,?,?,?,?,0,?)",
                           (game, row["id"], q["category"], q["value"], row["payload"],
                            1 if q["tie_break"] else 2))
        db.execute("UPDATE games SET state='active',set_id=? WHERE id=?", (set_id, game))

    def _display(self, db, session, now, display):
        if display not in {"auto", "board", "round", "team", "individual", "overall", "qr", "final"}:
            raise GameError("Неизвестный режим показа")
        if display == "final" and session["state"] != "finished":
            raise GameError("Сначала завершите игру")
        if display == "qr" and session["state"] not in {"lobby", "active"}:
            raise GameError("Регистрация завершена")
        db.execute("UPDATE games SET display=? WHERE id=?", (display, session["id"]))

    def _remove_player(self, db, session, now, player):
        if session["state"] not in {"lobby", "active"}:
            raise GameError("Изменения состава доступны до завершения игры")
        game = session["id"]
        participant = one(db, "SELECT active FROM participants WHERE id=? AND game_id=?", player, game)
        if not participant["active"]:
            return
        outcomes = load(session, "outcomes")
        if outcomes:
            raise GameError("Состав зафиксирован после определения победителя в тай-брейке")
        db.execute("UPDATE participants SET active=0 WHERE id=?", (player,))
        row = db.execute("SELECT * FROM rounds WHERE game_id=? AND phase='accepting'",
                         (game,)).fetchone()
        if row:
            answered, eligible = self._active_response_counts(db, row["id"])
            if eligible and answered == eligible:
                self._close(db, row)

    def _replay(self, db, session, now):
        old = session["id"]
        replay = db.execute("SELECT replay_id FROM game_replays WHERE game_id=?", (old,)).fetchone()
        if replay:
            return replay["replay_id"]

        new = token()
        db.execute("INSERT INTO games(id,parent_id,units,settings,mode,set_id,theme) VALUES(?,?,?,?,?,?,?)",
                   (new, session["parent_id"], session["units"], session["settings"], session["mode"],
                    session["set_id"], session["theme"]))
        players = db.execute("SELECT id,name,role,unit_id,counting FROM participants "
                             "WHERE game_id=? AND active=1", (old,)).fetchall()
        for player in players:
            copied = token()
            db.execute("INSERT INTO participants(id,game_id,name,role,unit_id,counting) VALUES(?,?,?,?,?,?)",
                       (copied, new, player["name"], player["role"], player["unit_id"], player["counting"]))
            db.execute("INSERT INTO participant_replays VALUES(?,?)", (player["id"], copied))
        if session["state"] in {"lobby", "active"}:
            db.execute("UPDATE games SET state='aborted' WHERE id=?", (old,))
            db.execute("UPDATE rounds SET phase='cancelled' WHERE game_id=? AND phase IN "
                       "('question_only','accepting','paused','oral_pending')", (old,))
        db.execute("INSERT INTO game_replays VALUES(?,?)", (old, new))
        return new

    def _roster(self, db, session, now, player, name, role, unit, counting, confirm=False):
        if session["state"] not in {"lobby", "active"} or (session["state"] == "active" and not confirm):
            raise GameError("Изменения состава требуют подтверждения")
        game = session["id"]
        one(db, "SELECT id FROM participants WHERE id=? AND game_id=? AND active=1", player, game)
        if ((unit and unit not in load(session, "units")) or (counting and not unit)
                or not 1 <= len(name.strip()) <= 80
                or role not in {"leader", "secretary", "other"} or type(counting) is not bool):
            raise GameError("Проверьте данные участника")
        count = db.execute("SELECT count(*) FROM participants WHERE game_id=? AND unit_id=? "
                           "AND active=1 AND counting=1 AND id<>?", (game, unit, player)).fetchone()[0]
        if counting and count >= 2:
            raise GameError("У подразделения уже два зачётных участника")
        db.execute("UPDATE participants SET name=?,role=?,unit_id=?,counting=? WHERE id=?",
                   (name.strip(), role, unit, counting, player))

    def _open(self, db, session, now, category, value):
        question = one(db, "SELECT * FROM game_questions WHERE game_id=? AND category=? "
                       "AND value=? AND tie_pool=0 AND used=0", session["id"], category, value)
        return self._open_round(db, session, now, question)

    def _open_round(self, db, session, now, question, contest=None, players=None):
        game = session["id"]
        self._assert_idle(db, session)
        settings = Settings(**load(session, "settings"))
        value = settings.cat_value if load(question, "payload")["cat_in_bag"] else question["value"]
        if contest:
            value = 0
        round_id = token()
        opens = now + settings.delay
        db.execute("INSERT INTO rounds(id,game_id,question_id,phase,open_at,deadline,value,contest) "
                   "VALUES(?,?,?,'question_only',?,?,?,?)",
                   (round_id, game, question["id"], opens, opens + settings.duration, value, contest))
        if players is None:
            players = [r[0] for r in db.execute("SELECT id FROM participants WHERE game_id=? AND active=1",
                                               (game,))]
        for player in players:
            indices = list(range(4))
            secrets.SystemRandom().shuffle(indices)
            options = {token(): index for index in indices}
            unit = one(db, "SELECT unit_id FROM participants WHERE id=?", player)["unit_id"]
            db.execute("INSERT INTO eligible VALUES(?,?,?,?)", (round_id, player, dump(options), unit))
        db.execute("UPDATE game_questions SET used=1 WHERE game_id=? AND id=?", (game, question["id"]))
        return round_id

    def _assert_idle(self, db, session):
        if session["state"] != "active" or db.execute(
            "SELECT 1 FROM rounds WHERE game_id=? AND phase IN ('question_only','accepting','paused','oral_pending')",
            (session["id"],)
        ).fetchone():
            raise GameError("Сначала завершите текущий раунд")

    def _round(self, db, session, round_id):
        return one(db, "SELECT * FROM rounds WHERE game_id=? AND id=?", session["id"], round_id)

    def _pause(self, db, session, now, round_id):
        row = self._round(db, session, round_id)
        if row["phase"] not in {"question_only", "accepting"} or now >= row["deadline"]:
            raise GameError("Раунд нельзя приостановить")
        phase = "accepting" if now >= row["open_at"] else "question_only"
        db.execute("UPDATE rounds SET phase='paused',paused_phase=?,paused_at=? WHERE id=?",
                   (phase, now, round_id))

    def _resume(self, db, session, now, round_id):
        row = self._round(db, session, round_id)
        if row["phase"] != "paused":
            raise GameError("Раунд не на паузе")
        paused = max(0, now - row["paused_at"])
        db.execute("UPDATE rounds SET phase=paused_phase,paused_phase=NULL,paused_at=NULL,"
                   "open_at=open_at+?,deadline=deadline+? WHERE id=?", (paused, paused, round_id))

    def _oral(self, db, session, now, round_id, player=None):
        row = self._round(db, session, round_id)
        if row["phase"] != "oral_pending" or row["contest"]:
            raise GameError("Устное начисление недоступно")
        if player is not None:
            one(db, "SELECT id FROM participants WHERE game_id=? AND id=? AND active=1", session["id"], player)
            db.execute("INSERT INTO score_events VALUES(?,?,'oral',?)", (round_id, player, row["value"]))
        db.execute("UPDATE rounds SET phase='revealed',winner=? WHERE id=?", (player, round_id))
        self._hold_round_if_board_closed(db, session["id"])

    def _cancel(self, db, session, now, round_id, reason, replacement=None):
        row = self._round(db, session, round_id)
        if (not reason.strip() or row["phase"] == "cancelled" or session["state"] != "active"
                or row["contest"] and row["winner"]):
            raise GameError("Укажите причину и выберите раунд, доступный для отмены")
        if db.execute("SELECT 1 FROM rounds WHERE game_id=? AND contest IS NOT NULL AND winner IS NOT NULL",
                      (session["id"],)).fetchone():
            raise GameError("Отмена недоступна после определения победителя в тай-брейке")
        if replacement is not None:
            if row["phase"] == "revealed" or row["contest"]:
                raise GameError("Замена доступна только до раскрытия обычного вопроса")
            game = session["id"]
            original = one(db, "SELECT category,value FROM game_questions WHERE game_id=? AND id=?",
                           game, row["question_id"])
            one(db, "SELECT id FROM game_questions WHERE game_id=? AND id=? AND used=0 "
                "AND tie_pool IN (1,2)", game, replacement)
            db.execute("UPDATE game_questions SET tie_pool=3 WHERE game_id=? AND id=?",
                       (game, row["question_id"]))
            db.execute("UPDATE game_questions SET tie_pool=0,category=?,value=? WHERE game_id=? AND id=?",
                       (original["category"], original["value"], game, replacement))
        db.execute("INSERT INTO score_events SELECT round_id,player_id,'undo',-delta "
                   "FROM score_events WHERE round_id=?", (round_id,))
        db.execute("UPDATE rounds SET phase='cancelled',winner=NULL WHERE id=?", (round_id,))

    def _contests(self, session):
        return {"mixed": ("team", "individual"), "team": ("team",),
                "individual": ("individual",)}[session["mode"]]

    def _leaders(self, db, game, contest):
        scores = standings(db, game, contest)
        return [key for key, value in scores.items() if value == max(scores.values())]

    def _check_end(self, db, session):
        self._assert_idle(db, session)
        if db.execute("SELECT 1 FROM game_questions WHERE game_id=? AND used=0 AND tie_pool=0",
                      (session["id"],)).fetchone():
            raise GameError("На поле остались вопросы")

    def _tie(self, db, session, now, contest):
        self._check_end(db, session)
        game = session["id"]
        if contest not in self._contests(session) or contest in load(session, "outcomes"):
            raise GameError("Этот зачёт не требует решающего раунда")
        leaders = self._leaders(db, game, contest)
        if len(leaders) < 2:
            raise GameError("Нет ничьей за первое место")
        question = one(db, "SELECT * FROM game_questions WHERE game_id=? AND used=0 "
                       "AND tie_pool=1 ORDER BY random() LIMIT 1", game)
        players = [p["id"] for p in totals(db, game)
                   if (p["id"] in leaders if contest == "individual"
                       else p["counting"] and p["unit_id"] in leaders)]
        return self._open_round(db, session, now, question, contest, players)

    def _finish(self, db, session, now, share=False):
        self._check_end(db, session)
        game = session["id"]
        outcomes = load(session, "outcomes")
        for contest in self._contests(session):
            if contest in outcomes:
                continue
            leaders = self._leaders(db, game, contest)
            if len(leaders) > 1:
                available = db.execute(
                    "SELECT 1 FROM game_questions WHERE game_id=? AND used=0 AND tie_pool=1",
                    (game,)).fetchone()
                if available or not share:
                    raise GameError("Нужен решающий раунд или подтверждение общего места после исчерпания пула")
            outcomes[contest] = leaders
        db.execute("UPDATE games SET state='finished',display='final',outcomes=? WHERE id=?", (dump(outcomes), game))
        return outcomes

    def advance(self):
        with self.store.write() as db:
            self._advance(db, self.clock())

    def _advance(self, db, now):
        rows = db.execute("SELECT * FROM rounds WHERE phase IN ('question_only','accepting') "
                          "AND open_at<=?", (now,)).fetchall()
        for row in rows:
            if now >= row["deadline"]:
                self._close(db, row)
            elif row["phase"] == "question_only":
                db.execute("UPDATE rounds SET phase='accepting' WHERE id=?", (row["id"],))
                bump(db, row["game_id"], "answers_opened", {"round": row["id"]})

    def answer(self, game, player, round_id, option, request):
        received = self.clock()
        with self.store.write() as db:
            session = one(db, "SELECT * FROM games WHERE id=?", game)
            row = self._round(db, session, round_id)
            one(db, "SELECT id FROM participants WHERE id=? AND game_id=? AND active=1", player, game)
            previous = db.execute("SELECT request_id,option_id FROM answers WHERE round_id=? "
                                  "AND player_id=?", (round_id, player)).fetchone()
            if previous:
                if previous["request_id"] == request and previous["option_id"] == option:
                    return {"accepted": True, "round": round_id}
                raise GameError("Ответ уже принят")
            if (not request or row["phase"] not in {"question_only", "accepting"}
                    or not row["open_at"] <= received < row["deadline"]):
                raise GameError("Приём ответов закрыт")
            eligibility = one(db, "SELECT options FROM eligible WHERE round_id=? AND player_id=?",
                              round_id, player)
            options = load(eligibility, "options")
            if option not in options:
                raise GameError("Неизвестный вариант ответа")
            question = self._question(db, row)
            correct = options[option] == question["correct_index"]
            if row["phase"] == "question_only":
                db.execute("UPDATE rounds SET phase='accepting' WHERE id=?", (round_id,))
            db.execute("INSERT INTO answers(round_id,player_id,option_id,request_id,received,elapsed,correct) "
                       "VALUES(?,?,?,?,?,?,?)", (round_id, player, option, request, received,
                                               received - row["open_at"], correct))
            count, eligible = self._active_response_counts(db, round_id)
            if count == eligible:
                self._close(db, row)
            else:
                bump(db, game, "answer", {"round": round_id})
            return {"accepted": True, "round": round_id}

    def _active_response_counts(self, db, round_id):
        return db.execute(
            "SELECT count(a.player_id),count(*) FROM eligible e "
            "JOIN participants p ON p.id=e.player_id AND p.active=1 "
            "LEFT JOIN answers a ON a.round_id=e.round_id AND a.player_id=e.player_id "
            "WHERE e.round_id=?", (round_id,)).fetchone()

    def _question(self, db, row):
        return load(one(db, "SELECT payload FROM game_questions WHERE game_id=? AND id=?",
                        row["game_id"], row["question_id"]), "payload")

    def _close(self, db, row):
        round_id, game = row["id"], row["game_id"]
        winners = db.execute("SELECT a.player_id,a.elapsed FROM answers a "
                             "JOIN participants p ON p.id=a.player_id AND p.active=1 "
                             "WHERE a.round_id=? AND a.correct=1 ORDER BY a.received,a.sequence", (round_id,)).fetchall()
        winner = winners[0]["player_id"] if winners else None
        contest = row["contest"]
        if winners:
            session = one(db, "SELECT * FROM games WHERE id=?", game)
            if contest:
                outcomes = load(session, "outcomes")
                key = winner
                if contest == "team":
                    key = one(db, "SELECT unit_id FROM eligible WHERE round_id=? AND player_id=?",
                              round_id, winner)["unit_id"]
                outcomes[contest] = [key]
                db.execute("UPDATE games SET outcomes=? WHERE id=?", (dump(outcomes), game))
            else:
                settings = Settings(**load(session, "settings"))
                db.executemany("INSERT INTO score_events VALUES(?,?,'electronic',?)",
                               ((round_id, w["player_id"], settings.award(row["value"], w["elapsed"], i == 0))
                                for i, w in enumerate(winners)))
        phase = "revealed" if winner or contest else "oral_pending"
        db.execute("UPDATE rounds SET phase=?,winner=? WHERE id=?", (phase, winner, round_id))
        if phase == "revealed":
            self._hold_round_if_board_closed(db, game)
        bump(db, game, phase, {"round": round_id})

    def _hold_round_if_board_closed(self, db, game):
        if not db.execute("SELECT 1 FROM game_questions WHERE game_id=? AND tie_pool=0 AND used=0",
                          (game,)).fetchone():
            db.execute("UPDATE games SET display='round' WHERE id=?", (game,))

    def snapshot(self, game, player=None, *, host=False):
        with self.store.write() as db:
            now = self.clock()
            self._advance(db, now)
            session = one(db, "SELECT * FROM games WHERE id=?", game)
            if player:
                one(db, "SELECT id FROM participants WHERE id=? AND game_id=? AND active=1", player, game)
            board = [dict(row) for row in db.execute(
                "SELECT category,value,used FROM game_questions WHERE game_id=? AND tie_pool=0", (game,))]
            state = {"id": game, "state": session["state"], "revision": session["revision"],
                     "server_now": now, "mode": session["mode"], "units": load(session, "units"),
                     "board": board, "outcomes": load(session, "outcomes"), "round": None,
                     "players": totals(db, game), "teams": standings(db, game, "team"),
                     "display": session["display"], "office": not session["parent_id"],
                     "theme": session["theme"] or ("classic" if session["parent_id"] else "christmas")}
            named_set = db.execute("SELECT id,name FROM question_sets WHERE id=?", (session["set_id"],)).fetchone()
            if named_set:
                state["title"] = "Своя игра" if named_set["id"] == "initial" else named_set["name"]
            replay = db.execute("SELECT replay_id FROM game_replays WHERE game_id=?", (game,)).fetchone()
            if replay:
                state["replay"] = replay["replay_id"]
            row = db.execute("SELECT * FROM rounds WHERE game_id=? ORDER BY rowid DESC LIMIT 1",
                             (game,)).fetchone()
            if session["state"] == "finished":
                state["places"] = {contest: places(standings(db, game, contest),
                                                  state["outcomes"].get(contest, []))
                                   for contest in self._contests(session)}
            if host:
                state["settings"] = load(session, "settings")
            if row is None:
                return state
            q, phase = self._question(db, row), row["phase"]
            round_state = {"id": row["id"], "phase": phase, "value": row["value"],
                           "contest": row["contest"], "deadline": row["deadline"],
                           "remaining": max(0, row["deadline"] - (row["paused_at"] or now)),
                           "duration": row["deadline"] - row["open_at"]}
            round_state["answered_count"], round_state["eligible_count"] = (
                self._active_response_counts(db, row["id"]))
            if phase != "cancelled":
                round_state.update(question=q["question"], cat=q["cat_in_bag"], category=q["category"])
            if phase in {"accepting", "oral_pending", "revealed"} or (
                    phase == "paused" and row["paused_phase"] == "accepting"):
                options = db.execute("SELECT options FROM eligible WHERE round_id=? AND player_id=?",
                                     (row["id"], player)).fetchone()
                if options:
                    mapping = load(options, "options")
                    round_state["options"] = [{"id": key, "text": q["options"][index]}
                                              for key, index in mapping.items()]
                    answer = db.execute("SELECT option_id,correct FROM answers WHERE round_id=? "
                                        "AND player_id=?", (row["id"], player)).fetchone()
                    round_state["answered"] = answer is not None
                    if answer:
                        round_state["selected_option"] = answer["option_id"]
                    if phase == "revealed":
                        round_state["correct_option"] = next(key for key, index in mapping.items()
                                                             if index == q["correct_index"])
                        round_state["own_correct"] = bool(answer["correct"]) if answer else None
                elif not player:
                    round_state["options"] = [{"text": option} for option in q["options"]]
            if phase == "revealed":
                round_state.update(correct=q["options"][q["correct_index"]], winner=row["winner"])
                if player:
                    round_state["own_award"] = db.execute(
                        "SELECT coalesce(sum(delta),0) FROM score_events WHERE round_id=? AND player_id=?",
                        (row["id"], player)).fetchone()[0]
                else:
                    round_state["awards"] = [dict(result) for result in db.execute(
                        "SELECT a.player_id,coalesce(s.delta,0) AS points,'electronic' AS kind "
                        "FROM answers a LEFT JOIN score_events s ON "
                        "s.round_id=a.round_id AND s.player_id=a.player_id AND s.kind='electronic' "
                        "WHERE a.round_id=? AND a.correct=1 ORDER BY a.received,a.sequence",
                        (row["id"],))]
                    round_state["awards"].extend(dict(result) for result in db.execute(
                        "SELECT player_id,delta AS points,kind FROM score_events WHERE round_id=? AND kind='oral'",
                        (row["id"],)))
                if host:
                    round_state.update(host_note=q["host_note"], source_file=q["source_file"],
                                       source_row=q["source_row"])
            state["round"] = round_state
            return state
