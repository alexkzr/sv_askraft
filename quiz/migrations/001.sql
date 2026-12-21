CREATE TABLE units (
    id TEXT PRIMARY KEY, parent_id TEXT REFERENCES units,
    name TEXT NOT NULL, type TEXT, display_name TEXT, active INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE questions (
    id TEXT PRIMARY KEY, payload TEXT NOT NULL CHECK(json_valid(payload)),
    active INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE question_sets (id TEXT PRIMARY KEY, name TEXT NOT NULL);
CREATE TABLE set_cells (
    set_id TEXT REFERENCES question_sets, category TEXT, value INTEGER,
    question_id TEXT NOT NULL REFERENCES questions,
    PRIMARY KEY(set_id, category, value), UNIQUE(set_id, question_id)
);
CREATE TABLE games (
    id TEXT PRIMARY KEY, parent_id TEXT NOT NULL, units TEXT NOT NULL,
    settings TEXT NOT NULL, mode TEXT NOT NULL, state TEXT NOT NULL DEFAULT 'lobby',
    revision INTEGER NOT NULL DEFAULT 0, outcomes TEXT NOT NULL DEFAULT '{}'
);
CREATE TABLE game_questions (
    game_id TEXT REFERENCES games, id TEXT, category TEXT, value INTEGER,
    payload TEXT NOT NULL, used INTEGER NOT NULL DEFAULT 0, tie_pool INTEGER NOT NULL,
    PRIMARY KEY(game_id, id)
);
CREATE UNIQUE INDEX game_slot ON game_questions(game_id, category, value) WHERE tie_pool = 0;
CREATE TABLE participants (
    id TEXT PRIMARY KEY, game_id TEXT NOT NULL REFERENCES games,
    name TEXT NOT NULL, role TEXT NOT NULL, unit_id TEXT NOT NULL,
    counting INTEGER NOT NULL DEFAULT 0, active INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE rounds (
    id TEXT PRIMARY KEY, game_id TEXT NOT NULL REFERENCES games, question_id TEXT NOT NULL,
    phase TEXT NOT NULL, paused_phase TEXT, paused_at INTEGER,
    open_at INTEGER NOT NULL, deadline INTEGER NOT NULL, value INTEGER NOT NULL,
    winner TEXT REFERENCES participants, contest TEXT,
    FOREIGN KEY(game_id, question_id) REFERENCES game_questions(game_id, id)
);
CREATE UNIQUE INDEX live_round ON rounds(game_id)
    WHERE phase IN ('question_only', 'accepting', 'paused', 'oral_pending');
CREATE TABLE eligible (
    round_id TEXT REFERENCES rounds, player_id TEXT REFERENCES participants,
    options TEXT NOT NULL, unit_id TEXT NOT NULL, PRIMARY KEY(round_id, player_id)
);
CREATE TABLE answers (
    sequence INTEGER PRIMARY KEY, round_id TEXT, player_id TEXT,
    option_id TEXT NOT NULL, request_id TEXT NOT NULL, received INTEGER NOT NULL,
    elapsed INTEGER NOT NULL, correct INTEGER NOT NULL,
    UNIQUE(round_id, player_id),
    FOREIGN KEY(round_id, player_id) REFERENCES eligible
);
CREATE TABLE score_events (
    round_id TEXT REFERENCES rounds, player_id TEXT REFERENCES participants,
    kind TEXT NOT NULL, delta INTEGER NOT NULL, PRIMARY KEY(round_id, player_id, kind)
);
CREATE UNIQUE INDEX one_oral_award ON score_events(round_id) WHERE kind = 'oral';
CREATE TABLE audit_events (
    game_id TEXT REFERENCES games, revision INTEGER, action TEXT NOT NULL,
    details TEXT NOT NULL, PRIMARY KEY(game_id, revision)
);
CREATE TABLE commands (
    game_id TEXT REFERENCES games, request_id TEXT, action TEXT NOT NULL, result TEXT NOT NULL,
    PRIMARY KEY(game_id, request_id)
);
