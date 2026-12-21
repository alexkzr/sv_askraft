"""Local browser rehearsal with isolated cookies and a temporary SQLite database."""

import asyncio
from contextlib import contextmanager
import json
import os
from pathlib import Path
import socket
import tempfile
import threading
import time

from playwright.sync_api import expect, sync_playwright
import uvicorn

from quiz.api import create_app
from quiz.auth import add_operator
from quiz.store import Store, seed


@contextmanager
def local_game(data):
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=os.name == "nt") as directory:
        database = Path(directory) / "quiz.sqlite3"
        store = Store(database)
        store.migrate()
        seed(store, data)
        add_operator(store, "browser-test", "temporary-browser-test-password", "host")
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            port = listener.getsockname()[1]
            origin = f"http://127.0.0.1:{port}"
            app = create_app(database, origin)
            server = uvicorn.Server(uvicorn.Config(app, log_level="warning", ws="websockets-sansio",
                                                  timeout_graceful_shutdown=3))
            runner = threading.Thread(target=lambda: asyncio.run(server.serve(sockets=[listener])),
                                      daemon=True)
            runner.start()
            try:
                for _ in range(50):
                    if server.started:
                        break
                    time.sleep(0.1)
                assert server.started, "Local Uvicorn did not start"
                yield origin
            finally:
                server.should_exit = True
                runner.join(timeout=8)


def pick_answer(page, expected, correct):
    choices = page.locator(".round-accepting .answers button")
    expect(choices).to_have_count(4)
    labels = choices.all_text_contents()
    index = next(i for i, label in enumerate(labels) if (label == expected) == correct)
    choices.nth(index).click()


def rehearse(browser, origin, bank):
    operator = browser.new_page(viewport={"width": 1280, "height": 900})
    projector = browser.new_page(viewport={"width": 1600, "height": 900})
    mobile = browser.new_context(viewport={"width": 360, "height": 780}, is_mobile=True, has_touch=True)
    second_mobile = browser.new_context(viewport={"width": 390, "height": 844}, is_mobile=True, has_touch=True)
    first, second = mobile.new_page(), second_mobile.new_page()
    errors = []
    for page in (operator, projector, first, second):
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.set_default_timeout(12000)

    operator.goto(f"{origin}/host")
    operator.get_by_label("Имя пользователя").fill("browser-test")
    operator.get_by_label("Пароль").fill("temporary-browser-test-password")
    operator.get_by_role("button", name="Войти").click()
    operator.get_by_label("Режим").select_option("mixed")
    operator.get_by_label("Вышестоящее подразделение").select_option("p02")
    operator.get_by_label("Задержка до вариантов, с").fill("0")
    operator.get_by_label("Окно ответа, с").fill("20")
    operator.get_by_role("button", name="Создать лобби").click()
    print("Lobby created", flush=True)
    operator.get_by_role("button", name="Создать ссылку проектора").click()
    invitation = operator.get_by_role("link", name="Открыть проектор")
    projector.goto(origin + invitation.get_attribute("href"))
    expect(projector.get_by_role("img", name="QR-код для входа в игру")).to_be_visible()
    assert projector.request.get(f"{origin}/api/host/units").status == 401
    print("Projector authorized", flush=True)
    player_url = projector.get_by_role("link", name="Ссылка для игроков").get_attribute("href")
    for index, (page, name) in enumerate(((first, "Тест Первый"), (second, "Тест Второй"))):
        page.goto(origin + player_url)
        page.get_by_label("Имя", exact=True).fill(name)
        unit = page.get_by_label("Подразделение", exact=True)
        expect(unit).to_be_visible()
        assert unit.evaluate("(select) => select.required && !select.validity.valid")
        unit.select_option(index=index + 1)
        page.get_by_role("button", name="Войти").click()
        expect(page.get_by_text(f"{name} · Ваш счёт: 0")).to_be_visible()
    print("Both players joined", flush=True)
    expect(operator.get_by_text("Тест Второй ·", exact=False).first).to_be_visible()
    for name in ("Тест Первый", "Тест Второй"):
        row = operator.locator("p").filter(has_text=name).filter(
            has=operator.get_by_role("button", name="Зачесть", exact=True))
        row.get_by_role("button", name="Зачесть", exact=True).click()
        expect(operator.locator("p").filter(has_text=name).filter(
            has=operator.get_by_role("button", name="Снять зачёт", exact=True))).to_be_visible()

    with operator.expect_response(lambda response: response.url.endswith("/start")) as start:
        operator.get_by_role("button", name="Начать игру").click()
    assert start.value.ok, start.value.text()
    main = sorted((q for q in bank if q["pool"] == "main"), key=lambda q: q["value"])
    for index, question in enumerate(main):
        category = operator.locator(".board article").filter(has_text=question["category"])
        category.get_by_role("button", name=str(question["value"]), exact=True).click()
        if index == 0:
            operator.get_by_role("button", name="Показать QR-код").click()
            expect(projector.get_by_role("heading", name="Присоединяйтесь к игре")).to_be_visible()
            expect(projector.get_by_role("img", name="QR-код для входа в игру")).to_be_visible()
            late = browser.new_page()
            late.goto(origin + player_url)
            late.get_by_label("Имя", exact=True).fill("Тест Опоздавший")
            late.get_by_label("Подразделение", exact=True).select_option(index=1)
            late.get_by_role("button", name="Войти").click()
            expect(late.get_by_text("Вы сможете ответить на следующий вопрос.")).to_be_visible()
            late_row = operator.locator(".player-line").filter(has_text="Тест Опоздавший")
            operator.once("dialog", lambda dialog: dialog.accept())
            late_row.get_by_role("button", name="Удалить игрока").click()
            expect(late_row).to_have_count(0)
            expect(late.get_by_text("Участие в игре завершено. Обратитесь к ведущему.")).to_be_visible()
            late.close()
            operator.get_by_role("button", name="Скрыть QR-код").click()
            expect(projector.get_by_role("heading", name="Присоединяйтесь к игре")).to_have_count(0)
        if index == 0:
            operator.get_by_role("button", name="Пауза", exact=True).click()
            expect(first.locator("#timer")).to_contain_text("Пауза")
            expect(first.locator(".answers button").first).to_be_disabled()
            operator.get_by_role("button", name="Продолжить").click()
        correct = question["options"][question["correct_index"]]
        pick_answer(first, correct, False)
        if index == 0:
            expect(first.get_by_text("Ответ принят. Ожидаем завершения раунда.")).to_be_visible()
            expect(first.locator(".answer-selected")).to_have_count(1)
            expect(first.locator(".answer-correct")).to_have_count(0)
            mobile.set_offline(True)
            mobile.set_offline(False)
            first.reload()
            expect(first.get_by_text("Ответ принят. Ожидаем завершения раунда.")).to_be_visible()
        pick_answer(second, correct, False)
        expect(projector.get_by_text("Есть желающие ответить устно?")).to_be_visible()
        if index < 2:
            player_name = ("Тест Первый", "Тест Второй")[index]
            operator.get_by_label("Участник для устного ответа").select_option(label=player_name)
            operator.get_by_role("button", name="Начислить за устный ответ").click()
        else:
            operator.get_by_role("button", name="Завершить без победителя").click()
        expect(projector.get_by_text("Верный ответ:", exact=False)).to_be_visible()
        if index == len(main) - 1:
            expect(projector.get_by_role("heading", name=question["question"], exact=True)).to_be_visible()
            expect(first.get_by_role("heading", name=question["question"], exact=True)).to_be_visible()
            for page in (projector, first, second):
                expect(page.get_by_role("heading", name="Итоги игры", exact=True)).to_have_count(0)
        if index == 0:
            expect(first.get_by_text("Ваш ответ неправильный")).to_be_visible()
            expect(first.get_by_text("За раунд: +10")).to_be_visible()
            expect(second.get_by_text("За раунд: +0")).to_be_visible()
            expect(first.locator(".answer-selected:not(.answer-correct)")).to_have_count(1)
            expect(first.locator(".answer-correct:not(.answer-selected)")).to_have_count(1)
            expect(projector.locator(".round-awards li")).to_have_count(1)
        print(f"Board cell {index + 1}/25", flush=True)

    for contest, winner in (("Индивидуальный", "Тест Первый"), ("Командный", "Тест Второй")):
        with operator.expect_response(lambda response: response.url.endswith("/tie")) as tie_request:
            operator.get_by_role("button", name=f"Решающий раунд · {contest}").click()
        assert tie_request.value.ok, tie_request.value.text()
        prompt = operator.locator(".round-accepting .round-question").text_content()
        for player_page in (first, second):
            expect(player_page.locator(".round-accepting .round-question")).to_have_text(prompt)
        tie = next(q for q in bank if q["question"] == prompt and q["tie_break"])
        correct = tie["options"][tie["correct_index"]]
        pick_answer(first, correct, winner == "Тест Первый")
        pick_answer(second, correct, winner == "Тест Второй")
        expect(projector.get_by_text(f"Первый: {winner}", exact=False)).to_be_visible()
        expect(first.get_by_role("heading", name="Итоги игры", exact=True)).to_have_count(0)
        expect(operator.get_by_text(f"Первый: {winner}", exact=False)).to_be_visible()
    operator.get_by_role("button", name="Участники", exact=True).click()
    expect(projector.get_by_role("heading", name="Участники")).to_be_visible()
    with operator.expect_response(lambda response: response.url.endswith("/finish")) as finish:
        operator.get_by_role("button", name="Завершить игру", exact=True).click()
    assert finish.value.ok, finish.value.text()
    expect(projector.get_by_role("heading", name="Итоги игры")).to_be_visible()
    expect(operator.get_by_role("button", name="Показать итоги")).to_be_disabled()
    podium = projector.locator(".podiums section").filter(has_text="Личный зачёт").locator(".podium")
    expect(podium.locator('[data-place="1"]')).to_contain_text("Тест Первый")
    expect(podium.locator('[data-place="2"]')).to_contain_text("Тест Второй")
    expect(podium.locator('[data-place="3"]')).to_contain_text("—")
    expect(projector.locator(".podium")).to_have_count(2)

    expect(first.get_by_text("Набрано баллов: 10", exact=True)).to_be_visible()
    expect(first.locator(".round-question")).to_have_count(0)
    expect(first.locator(".podiums section").filter(has_text="Личный зачёт").locator(".podium li")).to_have_count(3)
    first.get_by_role("button", name="Посмотреть рейтинг").click()
    first.get_by_role("button", name="К итогам").click()
    expect(first.get_by_text("Ваше место: 1", exact=True)).to_be_visible()
    expect(second.get_by_text("Ваше место: 2", exact=True)).to_be_visible()
    expect(first.locator("li.podium-self h4")).to_have_text("Вы заняли 1-е место")
    expect(second.locator("li.podium-self h4")).to_have_text("Вы заняли 2-е место")
    expect(second.locator("li.podium-self p")).to_have_count(0)
    expect(projector.locator(".podium-self")).to_have_count(0)
    operator.get_by_role("button", name="Подразделения", exact=True).click()
    expect(projector.get_by_role("heading", name="Подразделения")).to_be_visible()
    expect(projector.get_by_text("Тест Второй · Президент / епископ · 10", exact=True)).to_be_visible()
    expect(projector.locator(".track span")).to_have_count(2)
    operator.get_by_role("button", name="Показать итоги").click()
    expect(projector.get_by_role("heading", name="Итоги игры")).to_be_visible()

    for page in (first, second):
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth"), "Mobile horizontal overflow"
    operator.get_by_role("button", name="Новая игра с теми же участниками").click()
    expect(operator.get_by_role("heading", name="Лобби", exact=True)).to_be_visible()
    expect(first.get_by_text("Ваше место: 1", exact=True)).to_be_visible()
    first.get_by_role("link", name="Перейти в новую игру").click()
    expect(first.get_by_text("Тест Первый · Ваш счёт: 0")).to_be_visible()
    assert not errors, errors
    print("Rehearsal passed: QR page, three roles, 25 cells, pause, reconnect, oral rounds and tie-break.", flush=True)


def main():
    data = Path(os.environ.get("QUIZ_TEST_DATA", "data"))
    bank = json.loads((data / "questions.json").read_text(encoding="utf-8-sig"))
    with local_game(data) as origin, sync_playwright() as playwright:
        executable = os.environ.get("QUIZ_CHROME")
        browser = playwright.chromium.launch(executable_path=executable)
        try:
            rehearse(browser, origin, bank)
        finally:
            browser.close()


if __name__ == "__main__":
    main()
