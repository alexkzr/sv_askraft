const workspace = document.querySelector("#workspace");
const message = document.querySelector("#message");
const connection = document.querySelector("#connection");
const [, route, code] = location.pathname.split("/");
const view = route === "play" ? "player" : route;
const viewLabel = document.querySelector("#view-label");
const navigation = document.querySelector("#operator-nav");
document.body.classList.add(view || "landing");
viewLabel.textContent = {host: "Пульт ведущего", admin: "Администратор"}[view] || "";
navigation.querySelector(`a[href="/${view}"]`)?.setAttribute("aria-current", "page");
const roles = {leader: "Президент / епископ", secretary: "Секретарь", other: "Другое"};
const modeNames = {individual: "Индивидуальный", team: "Командный", mixed: "Смешанный"};
const gameStates = {lobby: "Лобби", active: "Игра идёт", finished: "Завершена", aborted: "Остановлена"};
let game = code || "";
let state;
let socket;
let online = false;
let offset = 0;
let pendingAnswer;
let commandPending = false;
let playerRanking = false;
let playerChart = "team";

function applyGameTheme({office, theme, title = office ? "Рождественская викторина" : "Своя игра"}) {
    document.body.classList.toggle("christmas", theme ? theme === "christmas" : office);
    document.querySelector(".masthead h1").textContent = title;
    document.title = title;
}

function node(tag, label, parent = workspace) {
    const element = document.createElement(tag);
    if (label !== undefined) element.textContent = label;
    parent.append(element);
    return element;
}

function button(parent, label, action, disabled = false) {
    const element = node("button", label, parent);
    element.type = "button";
    element.disabled = disabled || commandPending;
    element.addEventListener("click", () => run(action));
    return element;
}

function run(action) {
    message.textContent = "";
    Promise.resolve().then(action).catch(error => { message.textContent = error.message; });
}

async function api(path, data) {
    const response = await fetch(path, data === undefined ? {} : {
        method: "POST",
        headers: {"Content-Type": "application/json"},
        body: JSON.stringify(data),
    });
    const result = await response.json();
    if (!response.ok) {
        const error = new Error(typeof result.detail === "string" ? result.detail : "Проверьте введённые данные");
        error.status = response.status;
        throw error;
    }
    return result;
}

function form(parent, fields, label, submit) {
    const element = node("form", undefined, parent);
    for (const [name, title, type, choices, initial] of fields) {
        const field = node("label", title, element);
        const input = node(choices ? "select" : (type === "textarea" ? "textarea" : "input"), undefined, field);
        input.name = name;
        input.setAttribute("aria-label", title);
        input.required = name !== "unit";
        if (choices) {
            for (const [value, text] of Object.entries(choices)) {
                node("option", text, input).value = value;
            }
        } else if (type !== "textarea") {
            input.type = type;
            input.maxLength = type === "password" ? 256 : 4000;
            if (type === "number") input.step = "any";
        }
        if (type === "textarea") input.rows = 3;
        if (initial !== undefined) input.value = initial;
    }
    const submitButton = node("button", label, element);
    submitButton.disabled = commandPending;
    element.addEventListener("submit", event => {
        event.preventDefault();
        if (submitButton.disabled) return;
        submitButton.disabled = true;
        run(async () => {
            try {
                await submit(Object.fromEntries(new FormData(element)));
            } finally {
                submitButton.disabled = false;
            }
        });
    });
}

function login(then) {
    workspace.replaceChildren();
    const panel = node("article");
    panel.className = "login-panel";
    node("h2", "Вход в панель", panel);
    node("p", "Используйте учётную запись оператора.", panel);
    form(panel, [["username", "Имя пользователя", "text"], ["password", "Пароль", "password"]],
        "Войти", async values => { await api("/api/login", values); await then(); });
}

function connect() {
    const target = new URL(`/ws/${encodeURIComponent(game)}/${view}`, location.href);
    target.protocol = location.protocol === "https:" ? "wss:" : "ws:";
    const current = new WebSocket(target);
    socket = current;
    current.addEventListener("message", event => {
        if (current !== socket) return;
        const next = JSON.parse(event.data);
        if (state && next.revision < state.revision) return;
        const redraw = !online || state?.revision !== next.revision;
        offset = next.server_now - Date.now();
        online = true;
        state = next;
        connection.textContent = "На связи";
        if (redraw) render();
        refreshTimer();
    });
    current.addEventListener("close", event => {
        if (current !== socket) return;
        online = false;
        connection.textContent = event.code === 1008 ? "Сессия недоступна" : "Связь потеряна. Переподключение…";
        if (view === "player" && event.code === 1008) {
            state = null;
            viewLabel.textContent = "";
            workspace.replaceChildren();
            node("p", "Участие в игре завершено. Обратитесь к ведущему.");
            return;
        }
        render();
        if (event.code !== 1008) setTimeout(connect, 1200);
    });
}

function refreshTimer() {
    const timer = document.querySelector("#timer");
    if (!timer) return;
    const round = state.round;
    const milliseconds = round.phase === "paused" ? round.remaining : round.deadline - Date.now() - offset;
    const seconds = Math.max(0, Math.ceil(milliseconds / 1000));
    const clock = [Math.floor(seconds / 60), seconds % 60].map(part => String(part).padStart(2, "0")).join(":");
    timer.textContent = round.phase === "paused" ? `Пауза · ${clock}` : clock;
    const progress = document.querySelector(".round-progress-fill");
    if (progress && round.duration > 0) {
        progress.style.width = `${Math.min(100, Math.max(0, milliseconds / round.duration * 100))}%`;
    }
    if (!seconds) for (const choice of document.querySelectorAll(".answers button")) choice.disabled = true;
}
setInterval(refreshTimer, 200);

async function answer(round, option) {
    if (!online || state.round?.id !== round.id || state.round.phase !== "accepting") return;
    if (!pendingAnswer || pendingAnswer.round !== round.id) {
        pendingAnswer = {round: round.id, option, request: crypto.randomUUID(), sent: false};
    }
    try {
        await api(`/api/games/${game}/rounds/${round.id}/answer`, {
            option: pendingAnswer.option, request: pendingAnswer.request,
        });
        pendingAnswer.sent = true;
        render();
    } catch (error) {
        if (error.status) pendingAnswer = undefined;
        throw error;
    }
}

async function command(action, args = {}) {
    if (!online || commandPending) return;
    commandPending = true;
    render();
    try {
        const result = await api(`/api/host/games/${game}/${action}`, {
            revision: state.revision, request: crypto.randomUUID(), args,
        });
        if (state.revision < result.revision) {
            const latest = await api(`/api/host/games/${game}`);
            if (latest.revision > state.revision) {
                state = latest;
                offset = latest.server_now - Date.now();
            }
        }
        return result.result;
    } finally {
        commandPending = false;
        render();
    }
}

function board(parent) {
    if (!state.board.length) return;
    const grid = node("div", undefined, parent);
    grid.className = "board";
    const categories = [...new Set(state.board.map(cell => cell.category))];
    for (const category of categories) {
        const column = node("article", undefined, grid);
        node("h3", category, column);
        for (const cell of state.board.filter(item => item.category === category).sort((a, b) => a.value - b.value)) {
            const label = cell.used ? `${cell.value} · закрыт` : cell.value;
            if (view === "host") {
                const busy = ["question_only", "accepting", "paused", "oral_pending"].includes(state.round?.phase);
                const tile = button(column, label,
                    () => command("open", {category, value: cell.value}),
                    !!cell.used || !online || busy || state.state !== "active");
                tile.className = cell.used ? "tile tile-closed" : "tile";
                tile.setAttribute("aria-label", label);
                tile.replaceChildren();
                node("strong", cell.value, tile);
                if (cell.used) node("small", "закрыт", tile);
            } else {
                const tile = node("span", undefined, column);
                tile.className = cell.used ? "tile tile-closed" : "tile";
                node("strong", cell.value, tile);
                if (cell.used) node("small", "закрыт", tile);
            }
        }
    }
}

function roundPanel(parent = workspace) {
    const round = state.round;
    if (!round || round.phase === "cancelled") return;
    const panel = node("article", undefined, parent);
    panel.className = `round-panel round-${round.phase}`;
    const longestOption = Math.max(0, ...(round.options || []).map(option => option.text.length));
    if (round.question.length > 110 || longestOption > 95) panel.classList.add("round-long");
    if (round.question.length > 210 || longestOption > 160) panel.classList.add("round-extra-long");
    const phase = node("div", undefined, panel);
    phase.className = "round-meta";
    const category = round.category ? `${round.category} · ` : "";
    if (round.cat && !round.contest) {
        const banner = node("p", undefined, phase);
        banner.className = "cat-banner";
        node("strong", "Кот в мешке!", banner);
        node("span", `${round.value} баллов`, banner);
        panel.classList.add("round-cat");
    } else {
        node("p", round.contest ? "Решающий вопрос" : `${category}${round.value} баллов`, phase);
    }
    if (round.phase === "accepting" || round.phase === "paused") {
        const timer = node("p", "", phase);
        timer.id = "timer";
    }
    node("h2", round.question, panel).className = "round-question";
    if (round.phase === "oral_pending") node("p", "Есть желающие ответить устно?", panel);
    if (round.phase === "revealed") {
        const result = node("div", undefined, panel);
        result.className = "round-result";
        const correct = node("p", undefined, result);
        node("span", "Верный ответ: ", correct);
        node("strong", round.correct, correct);
        if (view === "player") {
            const verdict = !round.answered ? "Вы не дали ответ"
                : round.own_correct ? "Ваш ответ правильный" : "Ваш ответ неправильный";
            node("p", verdict, result).className = round.own_correct ? "verdict correct" : "verdict";
            node("strong", `За раунд: +${round.own_award ?? 0}`, result).className = "own-award";
        } else {
            const winner = state.players.find(player => player.id === round.winner);
            if (winner) node("p", `Первый: ${winner.name}${winner.unit_id ? ` · ${state.units[winner.unit_id]}` : ""}`, result);
            const awards = round.awards || [];
            node("h3", "Результаты раунда", result);
            if (!awards.length) node("p", "Правильных ответов не было.", result);
            const list = node("ul", undefined, result);
            list.className = "round-awards";
            for (const award of awards) {
                const person = state.players.find(player => player.id === award.player_id);
                if (!person) continue;
                const entry = node("li", undefined, list);
                node("span", `${person.name}${award.kind === "oral" ? " · устный ответ" : ""}`, entry);
                node("strong", `+${award.points}`, entry);
            }
        }
    }
    if (view === "player" && round.phase === "accepting" && !round.options) {
        node("p", "Вы сможете ответить на следующий вопрос.", panel);
    }
    const submitted = round.answered || (pendingAnswer?.round === round.id && pendingAnswer.sent);
    if (submitted && round.phase === "accepting") {
        node("p", "Ответ принят. Ожидаем завершения раунда.", panel).className = "accepted";
    }
    const showOptions = view === "player" || (!submitted && round.phase !== "revealed");
    if (round.options && showOptions) {
        const answers = node("div", undefined, panel);
        answers.className = "answers";
        for (const [index, option] of round.options.entries()) {
            let item;
            if (view === "player") {
                item = button(answers, option.text, () => answer(round, option.id),
                    !online || submitted || round.phase !== "accepting");
                item.setAttribute("aria-label", option.text);
                const selected = round.selected_option || (submitted && pendingAnswer?.round === round.id
                    ? pendingAnswer.option : null);
                if (option.id === selected) item.classList.add("answer-selected");
                if (round.phase === "revealed" && option.id === round.correct_option) item.classList.add("answer-correct");
            } else {
                item = node("p", undefined, answers);
            }
            item.replaceChildren();
            item.dataset.letter = "АБВГ"[index];
            node("span", option.text, item);
        }
    }
    if (view !== "host" && (round.phase === "accepting" || round.phase === "paused")) {
        const meter = node("div", undefined, panel);
        meter.className = "round-progress";
        node("span", undefined, meter).className = "round-progress-fill";
        if (view === "screen" && Number.isInteger(round.eligible_count)) {
            node("p", `Ответили ${round.answered_count} из ${round.eligible_count}`, panel).className = "round-count";
        }
    }
    if (view === "host") {
        const actions = node("div", undefined, panel);
        actions.className = "actions";
        node("p", `Ответили: ${round.answered_count} из ${round.eligible_count}`, panel);
        if (round.host_note) node("p", round.host_note, panel);
        if (round.source_file) node("p", `${round.source_file}, строка ${round.source_row}`, panel);
        if (["question_only", "accepting"].includes(round.phase)) {
            button(actions, "Пауза", () => command("pause", {round_id: round.id}), !online);
        }
        if (round.phase === "paused") {
            button(actions, "Продолжить", () => command("resume", {round_id: round.id}), !online);
        }
        if (round.phase === "oral_pending") {
            const select = node("select", undefined, panel);
            select.setAttribute("aria-label", "Участник для устного ответа");
            for (const player of state.players) node("option", player.name, select).value = player.id;
            button(actions, "Начислить за устный ответ",
                () => command("oral", {round_id: round.id, player: select.value}), !online || !state.players.length);
            button(actions, "Завершить без победителя", () => command("oral", {round_id: round.id}), !online);
        }
        if (state.state === "active") {
            button(actions, round.phase === "revealed" ? "Отменить результат" : "Отменить раунд", () => {
                const reason = prompt("Причина отмены");
                if (reason?.trim() && confirm("Подтвердить отмену раунда?")) {
                    return command("cancel", {round_id: round.id, reason: reason.trim()});
                }
            }, !online);
        }
        if (round.phase !== "oral_pending") panel.insertBefore(actions, panel.querySelector(".answers"));
    }
}

function rankings(display = "auto", snapshot = state, parent = workspace) {
    const panel = node("article", undefined, parent);
    panel.className = "rankings";
    if (display === "team" || (display === "auto" && snapshot.mode !== "individual")) {
        node("h2", "Подразделения", panel);
        const teamPlaces = snapshot.places?.team;
        const teams = Object.entries(snapshot.teams).sort((a, b) =>
            teamPlaces ? teamPlaces[a[0]] - teamPlaces[b[0]] : b[1] - a[1]);
        const max = teams[0]?.[1] || 1;
        for (const [unit, score] of teams) {
            const position = teamPlaces?.[unit] ?? teams.findIndex(entry => entry[1] === score) + 1;
            const row = node("div", undefined, panel);
            row.className = "team-row";
            const title = node("p", undefined, row);
            title.className = "team-title";
            node("strong", String(position), title).className = "team-position";
            node("strong", snapshot.units[unit], title);
            node("strong", score, title);
            const contributions = node("div", undefined, row);
            contributions.className = "team-contributions";
            const track = node("div", undefined, row);
            track.className = "track";
            track.setAttribute("aria-hidden", "true");
            for (const player of snapshot.players.filter(row => row.unit_id === unit && row.counting)) {
                node("span", undefined, track).style.width = `${player.score / max * 100}%`;
                node("p", `${player.name} · ${roles[player.role]} · ${player.score}`, contributions);
            }
        }
        if (snapshot.state === "lobby" || snapshot.state === "active") {
            const waitingUnits = new Set(snapshot.players.map(player => player.unit_id).filter(unit =>
                Object.hasOwn(snapshot.units, unit) && !Object.hasOwn(snapshot.teams, unit)));
            for (const unit of waitingUnits) {
                const row = node("div", undefined, panel);
                row.className = "team-row";
                node("strong", snapshot.units[unit], row);
                node("p", "Ожидает зачётных участников", row);
            }
            if (!teams.length && !waitingUnits.size) node("p", "Пока нет участников с подразделением.", panel);
        }
        showWinners(panel, "team", snapshot);
    }
    if (display === "team") return;
    node("h2", "Участники", panel);
    const individualPlaces = snapshot.places?.individual;
    const roster = individualPlaces ? [...snapshot.players].sort((a, b) =>
        individualPlaces[a.id] - individualPlaces[b.id]) : snapshot.players;
    for (const player of roster) {
        const position = individualPlaces ? `${individualPlaces[player.id]} место · ` : "";
        const unit = snapshot.office ? "" : ` · ${snapshot.units[player.unit_id] || "Без подразделения"}`;
        const line = node("p", `${position}${player.name}${unit} · ${player.score}`, panel);
        line.className = "player-line";
        if (view === "host") {
            if (snapshot.mode !== "individual" && !snapshot.office) button(line, player.counting ? "Снять зачёт" : "Зачесть", () => {
                if (state.state === "active" && !confirm("Пересчитать командный итог?")) return;
                return command("roster", {player: player.id, name: player.name, role: player.role,
                    unit: player.unit_id, counting: !player.counting, confirm: true});
            }, !online || !player.unit_id || state.state === "finished");
            if (["lobby", "active"].includes(state.state) && !Object.keys(state.outcomes).length) {
                button(line, "Удалить игрока", () => {
                    if (confirm(`Удалить игрока «${player.name}» из игры? Его баллы будут исключены из зачёта.`)) {
                        return command("remove_player", {player: player.id});
                    }
                }, !online);
            }
            if (state.state !== "finished") {
                const edit = node("details", undefined, panel);
                node("summary", `Исправить данные · ${player.name}`, edit);
                const fields = [["name", "Имя", "text", null, player.name]];
                if (!snapshot.office) fields.push(
                    ["unit", "Подразделение", "", {"": "Без подразделения", ...state.units}, player.unit_id],
                    ["role", "Призвание", "", roles, player.role]);
                form(edit, fields, "Сохранить", values => {
                    if (state.state === "active" && !confirm("Применить к накопленному командному счёту?")) return;
                    return command("roster", {unit: player.unit_id, role: player.role, ...values,
                        player: player.id, counting: !!player.counting, confirm: true});
                });
            }
        }
    }
    if (snapshot.mode !== "team") showWinners(panel, "individual", snapshot);
}

function showWinners(panel, contest, snapshot) {
    if (snapshot.state !== "finished") return;
    const winners = (snapshot.outcomes[contest] || []).map(id => contest === "team"
        ? snapshot.units[id] : snapshot.players.find(player => player.id === id)?.name).filter(Boolean);
    if (winners.length) node("p", `${winners.length === 1 ? "Первое место" : "Общее первое место"} · ${winners.join(", ")}`, panel);
}

function finalScreen(own = null) {
    const title = "Итоги игры";
    viewLabel.textContent = title;
    node("h2", title).className = "page-title";
    if (own) {
        const personal = state.places.individual?.[own.id];
        const team = state.places.team?.[own.unit_id];
        const summary = node("article");
        summary.className = "player-final-summary";
        node("p", `Ваше место: ${personal ?? team ?? "—"}`, summary);
        node("p", `Набрано баллов: ${own.score}`, summary);
        if (personal && team) node("p", `Место подразделения: ${team}`, summary);
    }
    const results = node("div");
    results.className = "podiums";
    for (const [contest, places] of Object.entries(state.places)) {
        const panel = node("section", undefined, results);
        node("h3", contest === "individual" ? "Личный зачёт" : "Командный зачёт", panel);
        const podium = node("ol", undefined, panel);
        podium.className = "podium";
        for (const place of [1, 2, 3]) {
            const step = node("li", undefined, podium);
            step.dataset.place = place;
            const ownPlace = contest === "individual" && places[own?.id] === place;
            if (ownPlace) step.classList.add("podium-self");
            node("h4", ownPlace ? `Вы заняли ${place}-е место` : `${place} место`, step);
            const winners = Object.entries(places).filter(([, rank]) => rank === place);
            for (const [id] of winners) {
                const player = state.players.find(person => person.id === id);
                const entry = node("div", undefined, step);
                node("strong", contest === "individual" ? player.name : state.units[id], entry);
                if (!ownPlace || id !== own.id) {
                    node("p", `${contest === "individual" ? player.score : state.teams[id]} баллов`, entry);
                }
            }
            if (!winners.length) node("p", "—", step);
        }
    }
}

function joinQr(parent) {
    const qr = node("img", undefined, parent);
    qr.src = `/api/host/games/${game}/qr`;
    qr.alt = "QR-код для входа в игру";
    qr.width = 240;
}

function render() {
    if (!state) return;
    applyGameTheme(state);
    workspace.replaceChildren();
    const holdLastRound = view === "screen" && state.state === "active" &&
        ["auto", "round", "final"].includes(state.display) && state.round?.phase === "revealed" &&
        state.board.length > 0 && state.board.every(cell => cell.used);
    workspace.classList.toggle("last-round", holdLastRound);
    const compactBoard = view === "screen" && !holdLastRound &&
        state.display === "auto" && state.round?.phase === "revealed" && state.state !== "finished";
    workspace.classList.toggle("compact-board", compactBoard);
    if (view === "screen" && state.display === "final" && state.places) {
        finalScreen();
        return;
    }
    if (view === "screen" && state.state === "active" && state.display === "qr") {
        viewLabel.textContent = "Вход в игру";
        const panel = node("div", undefined, workspace);
        panel.className = "invites projector-join";
        node("h2", "Присоединяйтесь к игре", panel);
        joinQr(panel);
        node("p", "Отсканируйте QR-код. Отвечать можно со следующего вопроса.", panel);
        return;
    }
    if (view === "screen" && state.state !== "lobby") {
        const showingStandings = ["team", "individual", "overall"].includes(state.display);
        viewLabel.textContent = state.state === "finished" || showingStandings
            ? "Рейтинг" : workspace.classList.contains("compact-board") ? "Следующий вопрос"
            : ["question_only", "accepting", "paused", "oral_pending", "revealed"].includes(state.round?.phase)
                && state.display !== "board" ? (state.round.category || "Вопрос")
                : `${modeNames[state.mode]} зачёт`;
        if (showingStandings || state.state === "finished") {
            node("h2", "Турнирная таблица").className = "page-title";
            rankings(["team", "individual"].includes(state.display) ? state.display : "auto");
        } else if (state.display === "board" || !state.round || state.round.phase === "cancelled") {
            const heading = node("div");
            heading.className = "board-heading";
            node("h2", "Игровое поле", heading);
            node("p", "Выберите категорию и стоимость", heading);
            board(workspace);
        } else {
            if (compactBoard) board(workspace);
            roundPanel();
        }
        return;
    }
    if (view === "host" || view === "screen") {
        const heading = node("div");
        heading.className = "page-heading";
        node("h2", state.state === "lobby" ? "Лобби" : "Управление игрой", heading);
        node("p", `${modeNames[state.mode]} зачёт · участников: ${state.players.length}`, heading);
        const invitePanel = node("div");
        invitePanel.className = "invites";
        const link = node("a", "Ссылка для игроков", invitePanel);
        link.href = `/play/${game}`;
        if (state.state === "lobby") {
            joinQr(invitePanel);
            node("p", `Код игры: ${game}`, invitePanel);
        }
        if (view === "host") {
            const screen = node("p", undefined, invitePanel);
            button(screen, "Создать ссылку проектора", async () => {
                const {invite} = await api(`/api/screen/${game}/invite`, {});
                const link = node("a", "Открыть проектор", screen);
                link.href = `/screen/${game}#${invite}`;
                link.target = "_blank";
                link.rel = "noopener";
                link.focus();
            });
            const display = node("div");
            display.className = "actions display-actions";
            node("span", "Показ на проекторе", display);
            if (state.state === "finished") {
                const showingFinal = state.display === "final";
                const toggle = button(display, "Показать итоги",
                    () => command("display", {display: "final"}), !online || showingFinal);
                toggle.setAttribute("aria-pressed", String(showingFinal));
            }
            if (state.state === "active") {
                const showingQr = state.display === "qr";
                const toggle = button(display, showingQr ? "Скрыть QR-код" : "Показать QR-код",
                    () => command("display", {display: showingQr ? "auto" : "qr"}), !online);
                toggle.setAttribute("aria-pressed", String(showingQr));
            }
            for (const [key, title] of Object.entries({
                auto: "Автопоказ", board: "Поле", round: "Вопрос", overall: "Общий зачёт",
                team: "Подразделения", individual: "Участники",
            })) {
                const toggle = button(display, title, () => command("display", {display: key}), !online || state.display === key);
                toggle.setAttribute("aria-pressed", String(state.display === key));
            }
            if (state.state === "lobby") button(workspace, "Начать игру", () => command("start"), !online);
            if (state.replay) {
                node("a", "Открыть новое лобби").href = `/host?game=${state.replay}`;
            } else if (["active", "finished"].includes(state.state)) {
                button(workspace, state.state === "finished" ? "Новая игра с теми же участниками"
                    : "Перезапустить с теми же участниками", async () => {
                    if (state.state === "active" && !confirm("Начать заново и сохранить набранные баллы в прежней игре?")) return;
                    const replay = await command("replay");
                    if (replay) location.href = `/host?game=${replay}`;
                }, !online).className = "replay-button";
            }
            if (state.state === "active" && state.board.every(cell => cell.used)) {
                const busy = ["question_only", "accepting", "paused", "oral_pending"].includes(state.round?.phase);
                button(workspace, "Завершить игру", () => command("finish"), !online || busy);
                for (const contest of ["team", "individual"]) {
                    if (state.mode === "mixed" || state.mode === contest) {
                        button(workspace, `Решающий раунд · ${modeNames[contest]}`,
                            () => command("tie", {contest}), !online || busy || contest in state.outcomes);
                    }
                }
            }
        }
        if (view === "host" && state.board.length) {
            const consoleGrid = node("div");
            consoleGrid.className = "host-console";
            const field = node("section", undefined, consoleGrid);
            node("h3", "Поле", field);
            board(field);
            if (state.round && state.round.phase !== "cancelled") {
                const current = node("section", undefined, consoleGrid);
                node("h3", "Текущий раунд", current);
                roundPanel(current);
            }
        }
    }
    if (view === "player") {
        const own = state.players.find(player => player.id === state.player);
        viewLabel.textContent = own ? `${own.score} баллов` : "";
        const showingResults = Boolean(state.places);
        if (!showingResults && own) node("p", `${own.name} · Ваш счёт: ${own.score}`).className = "own-score";
        if (state.replay) node("a", "Перейти в новую игру").href = `/play/${state.replay}`;
        if (playerRanking && !["question_only", "accepting", "paused", "oral_pending"].includes(state.round?.phase)) {
            button(workspace, showingResults ? "К итогам" : "К игре", () => { playerRanking = false; render(); });
            node("h2", "Рейтинг").className = "page-title";
            if (state.mode !== "individual") {
                const selector = node("div");
                selector.className = "actions display-actions";
                for (const [key, title] of [["team", "Подразделения"], ["individual", "Участники"]]) {
                    const tab = button(selector, title, () => { playerChart = key; render(); });
                    tab.setAttribute("aria-pressed", String(playerChart === key));
                }
            }
            rankings(state.mode === "individual" ? "individual" : playerChart);
            return;
        }
        playerRanking = false;
        if (showingResults) {
            finalScreen(own);
            button(workspace, "Посмотреть рейтинг", () => { playerRanking = true; render(); }).className = "show-ranking";
            return;
        }
    }
    if (state.state === "lobby") node("h2", "Ожидаем начала игры");
    if (state.state === "finished") node("h2", "Игра завершена");
    if (state.state === "aborted") node("h2", "Игра остановлена. Баллы сохранены.");
    if (view !== "host") roundPanel();
    if (state.players.length && view !== "player") rankings();
    if (view === "player" && state.players.length && (!state.round || ["revealed", "cancelled"].includes(state.round.phase))) {
        button(workspace, "Посмотреть рейтинг", () => { playerRanking = true; render(); }).className = "show-ranking";
    }
}

async function host() {
    let parents;
    try {
        parents = await api("/api/host/units");
    } catch (error) {
        if (error.status === 401) return login(host);
        throw error;
    }
    workspace.replaceChildren();
    navigation.hidden = false;
    game = new URLSearchParams(location.search).get("game") || "";
    if (game) return connect();
    node("h2", "Новая игра");
    node("p", "Настройте лобби перед приглашением игроков.").className = "intro";
    const types = await api("/api/host/game-types");
    const choices = Object.fromEntries(types.map(type => [type.id, type.name]));
    form(workspace, [["edition", "Игра", "", choices],
        ["theme", "Тема", "", {classic: "Классика", christmas: "Рождество"}],
        ["parent", "Вышестоящее подразделение", "", parents],
        ["mode", "Режим", "", modeNames, "individual"],
        ["scoring", "Формула начислений", "", {dynamic: "По времени", fixed: "Фиксированная", classic: "Только первому"}],
        ["delay", "Задержка до вариантов, с", "number", null, 2],
        ["duration", "Окно ответа, с", "number", null, 15],
        ["cat_value", "Цена кота", "number", null, 100],
        ["minimum", "Минимум баллов", "number", null, 5],
        ["fixed", "Фиксированный процент", "number", null, 20],
        ["high", "Начальный процент", "number", null, 80],
        ["low", "Конечный процент", "number", null, 20]], "Создать лобби", async data => {
        const {edition, theme, parent, mode, scoring, delay, duration, ...values} = data;
        const settings = Object.fromEntries(Object.entries(values).map(([key, value]) => [key, Number(value)]));
        Object.assign(settings, {scoring, delay: Number(delay) * 1000, duration: Number(duration) * 1000});
        const created = await api("/api/host/games", edition === "christmas"
            ? {parent: "", mode: "individual", settings, set_id: edition, theme}
            : {parent, mode, settings, set_id: edition, theme});
        location.search = new URLSearchParams({game: created.game});
    });
    const setup = workspace.querySelector("form");
    setup.classList.add("game-setup");
    const fields = [...setup.querySelectorAll("label")];
    const start = setup.querySelector("button");
    for (const [title, group] of [["Состав игры", fields.slice(0, 5)],
        ["Время и начисления", fields.slice(5)]]) {
        const panel = node("section", undefined, setup);
        panel.className = "setup-group";
        node("h3", title, panel);
        panel.append(...group);
    }
    setup.append(start);
    const mode = setup.querySelector('[name="mode"]');
    const parent = setup.querySelector('[name="parent"]');
    const edition = setup.querySelector('[name="edition"]');
    const theme = setup.querySelector('[name="theme"]');
    const syncEdition = () => {
        const christmas = edition.value === "christmas";
        theme.value = christmas ? "christmas" : "classic";
        parent.closest("label").hidden = christmas;
        parent.required = !christmas;
        mode.closest("label").hidden = christmas;
    };
    edition.addEventListener("change", syncEdition);
    syncEdition();

    const add = node("details");
    node("summary", "Добавить новый вид игры", add);
    node("p", "Загрузите CSV с пятью категориями и пятью вопросами в каждой. Используйте заголовки из выгрузки банка.", add);
    form(add, [["name", "Название игры", "text"], ["bank", "Банк вопросов (CSV)", "file"]],
        "Добавить игру", async ({name, bank}) => {
            const created = await api("/api/host/game-types", {name, content: await bank.text()});
            node("option", created.name, edition).value = created.id;
            edition.value = created.id;
            syncEdition();
            add.querySelector("form").reset();
            add.open = false;
            edition.focus();
        });
    add.querySelector('input[type="file"]').accept = ".csv,text/csv";
    add.querySelector('[name="name"]').maxLength = 100;
}

async function player() {
    try {
        await api(`/api/games/${game}`);
        return connect();
    } catch (error) {
        if (error.status !== 401) throw error;
    }
    const joinInfo = await api(`/api/games/${game}/join`);
    const {units, office} = joinInfo;
    applyGameTheme(joinInfo);
    node("h2", "Вход в игру");
    const fields = [["name", "Имя", "text"]];
    if (office) fields.push(["surname", "Фамилия", "text"]);
    else fields.push(["unit", "Подразделение", "", {"": "Выберите подразделение", ...units}], ["role", "Призвание", "", roles]);
    form(workspace, fields, "Войти", async values => {
        await api(`/api/games/${game}/join`, values);
        workspace.replaceChildren();
        connect();
    });
    if (!office) workspace.querySelector('select[name="unit"]').required = true;
}

function csvTools() {
    const panel = node("article");
    panel.className = "csv-tools";
    node("h2", "Импорт и экспорт CSV", panel);
    node("a", "Скачать CSV", panel).href = "/api/admin/questions/export.csv";
    node("p", "Меняйте тексты, варианты и отметки. Оставьте заголовки, ID, пул, категорию и цену как в выгрузке.", panel);
    const label = node("label", "Файл CSV в UTF-8", panel);
    const file = node("input", undefined, label);
    file.type = "file";
    file.accept = ".csv,text/csv";
    const preview = node("div", undefined, panel);
    file.addEventListener("change", () => preview.replaceChildren());
    button(panel, "Проверить CSV", async () => {
        preview.replaceChildren();
        const selected = file.files[0];
        if (!selected) throw new Error("Выберите CSV-файл");
        if (selected.size > 2_000_000) throw new Error("Размер CSV превышает 2 МБ");
        let content;
        try {
            content = new TextDecoder("utf-8", {fatal: true}).decode(await selected.arrayBuffer());
        } catch {
            throw new Error("Сохраните файл в кодировке UTF-8");
        }
        const path = "/api/admin/questions/import.csv";
        const result = await api(path, {content});
        if (file.files[0] !== selected) return;
        node("p", `Проверено вопросов: ${result.checked}. Изменится: ${result.changes.length}.`, preview);
        if (!result.changes.length) return;
        const fields = {question: "вопрос", options: "варианты", correct_index: "верный вариант",
            cat_in_bag: "кот в мешке", tie_break: "решающий раунд", host_note: "заметка"};
        const list = node("ul", undefined, preview);
        for (const change of result.changes) {
            node("li", `${change.id} · ${change.question} (${change.fields.map(field => fields[field]).join(", ")})`, list);
        }
        const apply = button(preview, "Применить изменения", async () => {
            apply.disabled = true;
            try {
                const applied = await api(path, {content, preview: result.preview});
                await admin();
                connection.textContent = `Обновлено вопросов: ${applied.changes.length}`;
            } finally {
                apply.disabled = false;
            }
        });
    });
}

async function admin() {
    let questions;
    try {
        questions = await api("/api/admin/questions");
    } catch (error) {
        if (error.status === 401) return login(admin);
        throw error;
    }
    workspace.replaceChildren();
    navigation.hidden = false;
    node("h2", "Банк вопросов");
    node("p", "Основной набор и резерв").className = "intro";
    const overall = node("div");
    button(overall, "Общий зачёт", async () => {
        const games = await api("/api/admin/games");
        overall.replaceChildren();
        if (!games.length) {
            node("p", "Пока нет игр.", overall);
            return;
        }
        const choices = Object.fromEntries(games.map(game => [game.id,
            `${gameStates[game.state]} · ${modeNames[game.mode]} · ${game.id.slice(0, 8)}`]));
        const output = node("section", undefined, overall);
        form(overall, [["game", "Сессия игры", "", choices]], "Показать зачёт", async values => {
            const snapshot = await api(`/api/host/games/${values.game}`);
            output.replaceChildren();
            rankings("auto", snapshot, output);
        });
        overall.append(output);
    });
    csvTools();
    const sets = await api("/api/admin/sets");
    for (const set of sets) {
        const item = node("details");
        item.className = "question-set";
        node("summary", `${set.name} · ${set.valid ? "25 ячеек, набор готов" : "Неполный набор"}`, item);
        for (const cell of set.cells) {
            node("p", `${cell.category} · ${cell.value} · ${cell.question_id}`, item);
        }
    }
    for (const question of questions) {
        const item = node("details");
        item.className = "question-item";
        const summary = node("summary", undefined, item);
        const heading = node("strong", question.question, summary);
        node("span", question.category, summary);
        node("span", question.value ?? "—", summary).className = "question-value";
        node("span", "Редактировать", summary).className = "edit-label";
        const flag = {"false": "Нет", "true": "Да"};
        form(item, [["question", "Вопрос", "textarea", null, question.question],
            ...question.options.map((option, index) => [`option_${index}`, `Ответ ${index + 1}`, "textarea", null, option]),
            ["correct_index", "Верный ответ", "", {0: "Первый", 1: "Второй", 2: "Третий", 3: "Четвёртый"}, question.correct_index],
            ["cat_in_bag", "Кот в мешке", "", flag, String(question.cat_in_bag)],
            ["tie_break", "Решающий раунд", "", flag, String(question.tie_break)],
            ["host_note", "Заметка ведущему", "textarea", null, question.host_note]], "Сохранить", async values => {
            const {question: text, correct_index, cat_in_bag, tie_break, host_note} = values;
            const saved = await api(`/api/admin/questions/${question.id}`, {
                question: text, options: [0, 1, 2, 3].map(index => values[`option_${index}`]),
                correct_index: Number(correct_index), cat_in_bag: cat_in_bag === "true",
                tie_break: tie_break === "true", host_note,
            });
            heading.textContent = saved.question;
            connection.textContent = "Вопрос сохранён";
        });
        item.querySelector("textarea[name=host_note]").required = false;
    }
}

run(async () => {
    if (view === "host") return host();
    if (view === "admin") return admin();
    if (view === "player") return player();
    if (view === "screen") {
        const invite = location.hash.slice(1);
        if (invite) {
            history.replaceState(null, "", location.pathname);
            await api(`/api/screen/${game}/access`, {invite});
        }
        await api(`/api/screen/${game}`);
        return connect();
    }
    const hero = node("article");
    hero.className = "landing-hero";
    node("h2", "Своя игра", hero);
    node("p", "Вход в викторину", hero);
    form(workspace, [["game", "Код игры", "text"]], "Открыть игру",
        ({game: value}) => { location.href = `/play/${encodeURIComponent(value.trim())}`; });
    node("p").append(Object.assign(document.createElement("a"), {href: "/host", textContent: "Панель ведущего"}));
});
