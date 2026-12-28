/*
 * Exopticon - A free video surveillance system.
 * Copyright (C) 2026 David Matthew Mattli <dmm@mattli.us>
 *
 * This file is part of Exopticon.
 *
 * Exopticon is free software: you can redistribute it and/or modify
 * it under the terms of the GNU General Public License as published by
 * the Free Software Foundation, either version 3 of the License, or
 * (at your option) any later version.
 *
 * Exopticon is distributed in the hope that it will be useful,
 * but WITHOUT ANY WARRANTY; without even the implied warranty of
 * MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
 * GNU General Public License for more details.
 *
 * You should have received a copy of the GNU General Public License
 * along with Exopticon.  If not, see <http://www.gnu.org/licenses/>.
 */

use axum::{
    Json, Router,
    extract::{Path, Query, State},
    http::{StatusCode, header},
    response::IntoResponse,
    routing::get,
};
use chrono::{DateTime, Utc};
use serde::{Deserialize, Serialize};
use tokio::task::spawn_blocking;

use crate::{
    AppState,
    analysis_protocol::BoundingBox,
    db::object_tracks::{ObjectTrack, ObjectTrackState},
};

use super::UserError;

#[derive(Debug, Deserialize)]
pub struct TrackQuery {
    begin_time: DateTime<Utc>,
    end_time: DateTime<Utc>,
    camera_name: Option<String>,
    label: Option<String>,
}

/// Lightweight track representation returned by list queries (omits full
/// observation arrays and JPEG snapshot blobs).
#[derive(Clone, Debug, PartialEq, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct ObjectTrackSummary {
    pub id: i64,
    pub camera_name: String,
    pub label: String,
    pub state: ObjectTrackState,
    pub start_time: DateTime<Utc>,
    pub confirmed_time: DateTime<Utc>,
    pub end_time: DateTime<Utc>,
    pub detection_count: i32,
    pub max_confidence: f64,
    pub mean_confidence: f64,
    pub best_frame_time: DateTime<Utc>,
    pub best_bbox: BoundingBox,
    pub has_snapshot: bool,
}

impl From<ObjectTrack> for ObjectTrackSummary {
    fn from(track: ObjectTrack) -> Self {
        Self {
            id: track.id,
            camera_name: track.camera_name,
            label: track.label,
            state: track.state,
            start_time: track.start_time,
            confirmed_time: track.confirmed_time,
            end_time: track.end_time,
            detection_count: track.detection_count,
            max_confidence: track.max_confidence,
            mean_confidence: track.mean_confidence,
            best_frame_time: track.best_frame_time,
            best_bbox: track.best_bbox,
            has_snapshot: track.has_snapshot,
        }
    }
}

async fn list_tracks(
    State(state): State<AppState>,
    Query(query): Query<TrackQuery>,
) -> Result<Json<Vec<ObjectTrackSummary>>, UserError> {
    if query.begin_time >= query.end_time {
        return Err(UserError::Validation(
            "begin_time must be strictly earlier than end_time".to_string(),
        ));
    }

    let db = state.db_service;
    let tracks = spawn_blocking(move || {
        db.fetch_object_tracks_in_range(
            query.camera_name.as_deref(),
            query.label.as_deref(),
            query.begin_time,
            query.end_time,
        )
    })
    .await??;

    let mut summaries: Vec<ObjectTrackSummary> = tracks.into_iter().map(Into::into).collect();
    summaries.reverse();
    Ok(Json(summaries))
}

async fn fetch_track(
    Path(track_id): Path<i64>,
    State(state): State<AppState>,
) -> Result<Json<ObjectTrack>, UserError> {
    let db = state.db_service;
    let track = spawn_blocking(move || db.fetch_object_track(track_id)).await??;
    Ok(Json(track))
}

async fn fetch_snapshot(
    Path(track_id): Path<i64>,
    State(state): State<AppState>,
) -> Result<impl IntoResponse, UserError> {
    let db = state.db_service;
    let (track_state, jpeg) =
        spawn_blocking(move || db.fetch_object_track_snapshot(track_id)).await??;
    let cache_control = match track_state {
        ObjectTrackState::Closed => "private, max-age=86400",
        ObjectTrackState::Confirmed => "private, no-cache",
    };
    Ok((
        StatusCode::OK,
        [
            (header::CONTENT_TYPE, "image/jpeg"),
            (header::CACHE_CONTROL, cache_control),
        ],
        jpeg,
    ))
}

pub fn router() -> Router<AppState> {
    Router::new()
        .route("/", get(list_tracks))
        .route("/{id}", get(fetch_track))
        .route("/{id}/snapshot", get(fetch_snapshot))
}
