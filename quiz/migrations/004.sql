CREATE TABLE game_replays (
    game_id TEXT PRIMARY KEY REFERENCES games,
    replay_id TEXT NOT NULL UNIQUE REFERENCES games
);
CREATE TABLE participant_replays (
    player_id TEXT PRIMARY KEY REFERENCES participants,
    replay_player_id TEXT NOT NULL UNIQUE REFERENCES participants
);
