CREATE TABLE fixture_snapshots (
	season text NOT NULL,
	fixture_id integer NOT NULL,
	capture_id text NOT NULL,
	captured_at timestamptz NOT NULL,
	gw integer,
	kickoff_at timestamptz,
	PRIMARY KEY (season, fixture_id, capture_id),
	FOREIGN KEY (season, fixture_id) REFERENCES fixtures (season, fixture_id),
	FOREIGN KEY (season, capture_id) REFERENCES collection_runs (season, capture_id)
);