CREATE TABLE clubs (
	season text NOT NULL,
	club_id integer NOT NULL,
	name text NOT NULL,
	PRIMARY KEY (season, club_id)
);

CREATE TABLE players (
	season text NOT NULL,
	player_id integer NOT NULL,
	name text NOT NULL,
	PRIMARY KEY (season, player_id)
);

CREATE TABLE gameweeks (
	season text NOT NULL,
	gw integer NOT NULL,
	deadline_at timestamptz,
	PRIMARY KEY (season, gw)
);

CREATE TABLE fixtures (
	season text NOT NULL,
	fixture_id integer NOT NULL,
	home_club_id integer NOT NULL,
	away_club_id integer NOT NULL,
	gw integer,
	kickoff_at timestamptz,
	PRIMARY KEY (season, fixture_id),
	FOREIGN KEY (season, home_club_id) REFERENCES clubs (season, club_id),
	FOREIGN KEY (season, away_club_id) REFERENCES clubs (season, club_id),
	FOREIGN KEY (season, gw) REFERENCES gameweeks (season, gw),
	CHECK (home_club_id <> away_club_id)
);

CREATE TABLE player_performances (
	season text NOT NULL,
	player_id integer NOT NULL,
	club_id integer NOT NULL,
	fixture_id integer NOT NULL,
	mins integer NOT NULL CHECK (mins >= 0),
	p_off integer NOT NULL,
	xg numeric,
	xa numeric,
	PRIMARY KEY (season, player_id, fixture_id),
	FOREIGN KEY (season, player_id) REFERENCES players (season, player_id),
	FOREIGN KEY (season, club_id) REFERENCES clubs (season, club_id),
	FOREIGN KEY (season, fixture_id) REFERENCES fixtures (season, fixture_id)
);

CREATE TABLE collection_runs (
	season text NOT NULL,
	capture_id text NOT NULL,
	started_at timestamptz NOT NULL,
	completed_at timestamptz NOT NULL,
	PRIMARY KEY (season, capture_id)
);

CREATE TABLE player_snapshots (
	season text NOT NULL,
	player_id integer NOT NULL,
	club_id integer NOT NULL,
	capture_id text NOT NULL,
	captured_at timestamptz NOT NULL,
	price_tenths integer,
	status text,
	chance_of_playing_next_round integer,
	PRIMARY KEY (season, player_id, capture_id),
	FOREIGN KEY (season, player_id) REFERENCES players (season, player_id),
	FOREIGN KEY (season, club_id) REFERENCES clubs (season, club_id),
	FOREIGN KEY (season, capture_id) REFERENCES collection_runs (season, capture_id),
	CHECK (chance_of_playing_next_round BETWEEN 0 AND 100)
);