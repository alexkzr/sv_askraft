CREATE TABLE operators (
    username TEXT PRIMARY KEY, password_hash TEXT NOT NULL,
    role TEXT NOT NULL CHECK(role IN ('admin','host'))
);
CREATE TABLE operator_sessions (
    digest TEXT PRIMARY KEY, username TEXT NOT NULL REFERENCES operators,
    expires INTEGER NOT NULL
);
CREATE TABLE player_sessions (
    digest TEXT PRIMARY KEY, player_id TEXT NOT NULL REFERENCES participants,
    expires INTEGER NOT NULL
);
