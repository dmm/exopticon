CREATE TABLE object_tracks (
    id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT,
    camera_name TEXT NOT NULL,
    worker_track_id BIGINT NOT NULL,
    label TEXT NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('Confirmed', 'Closed')),
    start_time_us BIGINT NOT NULL,
    confirmed_time_us BIGINT NOT NULL,
    end_time_us BIGINT NOT NULL,
    detection_count INTEGER NOT NULL,
    max_confidence REAL NOT NULL,
    mean_confidence REAL NOT NULL,
    best_frame_time_us BIGINT NOT NULL,
    best_bbox_json TEXT NOT NULL,
    observations_json TEXT NOT NULL,
    FOREIGN KEY (camera_name) REFERENCES cameras(name)
        ON UPDATE CASCADE
        ON DELETE CASCADE
);

CREATE INDEX object_tracks_camera_time_idx
    ON object_tracks(camera_name, start_time_us, end_time_us);

CREATE INDEX object_tracks_label_time_idx
    ON object_tracks(label, start_time_us, end_time_us);
