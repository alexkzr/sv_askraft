ALTER TABLE games ADD COLUMN set_id TEXT REFERENCES question_sets(id);
ALTER TABLE games ADD COLUMN theme TEXT CHECK(theme IN ('classic', 'christmas'));
