ALTER TABLE cameras ADD COLUMN analysis_enabled BOOLEAN NOT NULL DEFAULT 0;
ALTER TABLE object_tracks ADD COLUMN snapshot_jpeg BLOB;
