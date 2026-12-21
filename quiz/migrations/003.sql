ALTER TABLE games ADD COLUMN display TEXT NOT NULL DEFAULT 'auto';
CREATE TABLE screen_invites (
    digest TEXT PRIMARY KEY, game_id TEXT NOT NULL REFERENCES games, expires INTEGER NOT NULL
);
CREATE TABLE screen_sessions (
    digest TEXT PRIMARY KEY, game_id TEXT NOT NULL REFERENCES games, expires INTEGER NOT NULL
);
