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

use base64::{Engine, engine::general_purpose::STANDARD as BASE64_STANDARD};
use chrono::{DateTime, Utc};
use diesel::deserialize::FromSql;
use diesel::serialize::ToSql;
use diesel::{
    BoolExpressionMethods, Connection, ExpressionMethods, OptionalExtension, QueryDsl, RunQueryDsl,
    sql_types::{BigInt, Text},
};

use crate::analysis_protocol::{BoundingBox, TrackObservation, TrackPayload};
use crate::schema::{cameras, object_tracks};

use super::{
    Error, OtherError, Service, configuration::ACTIVE, datetime_to_micros, micros_to_datetime,
};

#[derive(AsExpression, FromSqlRow, Serialize, Deserialize, Clone, Copy, Debug, Eq, PartialEq)]
#[diesel(sql_type = Text)]
pub enum ObjectTrackState {
    Confirmed,
    Closed,
}

impl ToSql<Text, diesel::sqlite::Sqlite> for ObjectTrackState {
    fn to_sql<'b>(
        &'b self,
        out: &mut diesel::serialize::Output<'b, '_, diesel::sqlite::Sqlite>,
    ) -> diesel::serialize::Result {
        let val = match self {
            Self::Confirmed => "Confirmed",
            Self::Closed => "Closed",
        };
        <str as ToSql<Text, diesel::sqlite::Sqlite>>::to_sql(val, out)
    }
}

impl FromSql<Text, diesel::sqlite::Sqlite> for ObjectTrackState {
    fn from_sql(
        bytes: <diesel::sqlite::Sqlite as diesel::backend::Backend>::RawValue<'_>,
    ) -> diesel::deserialize::Result<Self> {
        match <String as FromSql<Text, diesel::sqlite::Sqlite>>::from_sql(bytes)?.as_str() {
            "Confirmed" => Ok(Self::Confirmed),
            "Closed" => Ok(Self::Closed),
            other => Err(format!("Unrecognized ObjectTrackState variant: {other}").into()),
        }
    }
}

#[derive(Queryable, Clone, Debug)]
struct ObjectTrackRow {
    id: i64,
    camera_name: String,
    worker_track_id: i64,
    label: String,
    state: ObjectTrackState,
    start_time_us: i64,
    confirmed_time_us: i64,
    end_time_us: i64,
    detection_count: i32,
    max_confidence: f64,
    mean_confidence: f64,
    best_frame_time_us: i64,
    best_bbox_json: String,
    observations_json: String,
    has_snapshot: bool,
}

#[derive(Insertable, Debug)]
#[diesel(table_name = object_tracks)]
struct NewObjectTrack<'a> {
    camera_name: &'a str,
    worker_track_id: i64,
    label: &'a str,
    state: ObjectTrackState,
    start_time_us: i64,
    confirmed_time_us: i64,
    end_time_us: i64,
    detection_count: i32,
    max_confidence: f64,
    mean_confidence: f64,
    best_frame_time_us: i64,
    best_bbox_json: String,
    observations_json: String,
    snapshot_jpeg: Option<Vec<u8>>,
}

/// Domain representation of a persisted object track for alerting, timelines,
/// duration search, and async downstream processing.
#[derive(Clone, Debug, PartialEq, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct ObjectTrack {
    pub id: i64,
    pub camera_name: String,
    pub worker_track_id: i64,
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
    pub observations: Vec<TrackObservation>,
    pub has_snapshot: bool,
}

impl TryFrom<ObjectTrackRow> for ObjectTrack {
    type Error = Error;

    fn try_from(row: ObjectTrackRow) -> Result<Self, Self::Error> {
        let best_bbox: BoundingBox = serde_json::from_str(&row.best_bbox_json)
            .map_err(|err| Error::Other(OtherError::Json(err)))?;
        let observations: Vec<TrackObservation> = serde_json::from_str(&row.observations_json)
            .map_err(|err| Error::Other(OtherError::Json(err)))?;

        Ok(Self {
            id: row.id,
            camera_name: row.camera_name,
            worker_track_id: row.worker_track_id,
            label: row.label,
            state: row.state,
            start_time: micros_to_datetime("object_tracks.start_time_us", row.start_time_us)?,
            confirmed_time: micros_to_datetime(
                "object_tracks.confirmed_time_us",
                row.confirmed_time_us,
            )?,
            end_time: micros_to_datetime("object_tracks.end_time_us", row.end_time_us)?,
            detection_count: row.detection_count,
            max_confidence: row.max_confidence,
            mean_confidence: row.mean_confidence,
            best_frame_time: micros_to_datetime(
                "object_tracks.best_frame_time_us",
                row.best_frame_time_us,
            )?,
            best_bbox,
            observations,
            has_snapshot: row.has_snapshot,
        })
    }
}

macro_rules! track_row_columns {
    () => {
        (
            object_tracks::id,
            object_tracks::camera_name,
            object_tracks::worker_track_id,
            object_tracks::label,
            object_tracks::state,
            object_tracks::start_time_us,
            object_tracks::confirmed_time_us,
            object_tracks::end_time_us,
            object_tracks::detection_count,
            object_tracks::max_confidence,
            object_tracks::mean_confidence,
            object_tracks::best_frame_time_us,
            object_tracks::best_bbox_json,
            object_tracks::observations_json,
            object_tracks::snapshot_jpeg.is_not_null(),
        )
    };
}

fn serialize_track_json(payload: &TrackPayload) -> Result<(String, String), Error> {
    let best_bbox_json = serde_json::to_string(&payload.best_bbox)
        .map_err(|err| Error::Other(OtherError::Json(err)))?;
    let observations_json = serde_json::to_string(&payload.observations)
        .map_err(|err| Error::Other(OtherError::Json(err)))?;
    Ok((best_bbox_json, observations_json))
}

fn decode_snapshot(payload: &TrackPayload) -> Result<Option<Vec<u8>>, Error> {
    payload
        .snapshot_jpeg_b64
        .as_deref()
        .map(|b64| {
            BASE64_STANDARD.decode(b64).map_err(|_| Error::Field {
                field: "snapshot_jpeg_b64",
                message: "invalid base64 snapshot payload",
            })
        })
        .transpose()
}

fn i64_worker_track_id(worker_track_id: u64) -> Result<i64, Error> {
    i64::try_from(worker_track_id).map_err(|_| Error::Field {
        field: "worker_track_id",
        message: "worker_track_id exceeds SQLite integer range",
    })
}

fn i32_detection_count(detection_count: u32) -> Result<i32, Error> {
    i32::try_from(detection_count).map_err(|_| Error::Field {
        field: "detection_count",
        message: "detection_count exceeds SQLite integer range",
    })
}

impl Service {
    /// Persist a newly confirmed track and return its SQLite row ID.
    pub fn insert_confirmed_track(&self, payload: &TrackPayload) -> Result<i64, Error> {
        let worker_track_id = i64_worker_track_id(payload.worker_track_id)?;
        let detection_count = i32_detection_count(payload.detection_count)?;
        let (best_bbox_json, observations_json) = serialize_track_json(payload)?;
        let snapshot_jpeg = decode_snapshot(payload)?;

        db_write!(self, |conn| {
            let camera_exists = cameras::table
                .filter(cameras::name.eq(&payload.camera_name))
                .filter(cameras::deletion_state.eq(ACTIVE))
                .select(cameras::name)
                .first::<String>(conn)
                .optional()?
                .is_some();
            if !camera_exists {
                return Err(Error::NotFound);
            }

            let id = diesel::insert_into(object_tracks::table)
                .values(NewObjectTrack {
                    camera_name: &payload.camera_name,
                    worker_track_id,
                    label: &payload.label,
                    state: ObjectTrackState::Confirmed,
                    start_time_us: payload.start_time_us,
                    confirmed_time_us: payload.confirmed_time_us,
                    end_time_us: payload.end_time_us,
                    detection_count,
                    max_confidence: payload.max_confidence,
                    mean_confidence: payload.mean_confidence,
                    best_frame_time_us: payload.best_frame_time_us,
                    best_bbox_json,
                    observations_json,
                    snapshot_jpeg,
                })
                .returning(object_tracks::id)
                .get_result::<i64>(conn)?;
            Ok(id)
        })
    }

    /// Update an in-progress (`Confirmed`) track with fresher bounds, stats, and best frame.
    pub fn update_object_track(&self, track_id: i64, payload: &TrackPayload) -> Result<(), Error> {
        let detection_count = i32_detection_count(payload.detection_count)?;
        let (best_bbox_json, observations_json) = serialize_track_json(payload)?;
        let snapshot_jpeg = decode_snapshot(payload)?;

        db_write!(self, |conn| {
            let target = object_tracks::table
                .find(track_id)
                .filter(object_tracks::state.eq(ObjectTrackState::Confirmed));
            let updated = if let Some(jpeg) = snapshot_jpeg {
                diesel::update(target)
                    .set((
                        object_tracks::end_time_us.eq(payload.end_time_us),
                        object_tracks::detection_count.eq(detection_count),
                        object_tracks::max_confidence.eq(payload.max_confidence),
                        object_tracks::mean_confidence.eq(payload.mean_confidence),
                        object_tracks::best_frame_time_us.eq(payload.best_frame_time_us),
                        object_tracks::best_bbox_json.eq(best_bbox_json),
                        object_tracks::observations_json.eq(observations_json),
                        object_tracks::snapshot_jpeg.eq(Some(jpeg)),
                    ))
                    .execute(conn)?
            } else {
                diesel::update(target)
                    .set((
                        object_tracks::end_time_us.eq(payload.end_time_us),
                        object_tracks::detection_count.eq(detection_count),
                        object_tracks::max_confidence.eq(payload.max_confidence),
                        object_tracks::mean_confidence.eq(payload.mean_confidence),
                        object_tracks::best_frame_time_us.eq(payload.best_frame_time_us),
                        object_tracks::best_bbox_json.eq(best_bbox_json),
                        object_tracks::observations_json.eq(observations_json),
                    ))
                    .execute(conn)?
            };

            if updated == 0 {
                return Err(Error::NotFound);
            }
            Ok(())
        })
    }

    /// Finalize a track with its closing payload and transition state to `Closed`.
    pub fn close_object_track(&self, track_id: i64, payload: &TrackPayload) -> Result<(), Error> {
        let detection_count = i32_detection_count(payload.detection_count)?;
        let (best_bbox_json, observations_json) = serialize_track_json(payload)?;
        let snapshot_jpeg = decode_snapshot(payload)?;

        db_write!(self, |conn| {
            let target = object_tracks::table.find(track_id);
            let updated = if let Some(jpeg) = snapshot_jpeg {
                diesel::update(target)
                    .set((
                        object_tracks::state.eq(ObjectTrackState::Closed),
                        object_tracks::end_time_us.eq(payload.end_time_us),
                        object_tracks::detection_count.eq(detection_count),
                        object_tracks::max_confidence.eq(payload.max_confidence),
                        object_tracks::mean_confidence.eq(payload.mean_confidence),
                        object_tracks::best_frame_time_us.eq(payload.best_frame_time_us),
                        object_tracks::best_bbox_json.eq(best_bbox_json),
                        object_tracks::observations_json.eq(observations_json),
                        object_tracks::snapshot_jpeg.eq(Some(jpeg)),
                    ))
                    .execute(conn)?
            } else {
                diesel::update(target)
                    .set((
                        object_tracks::state.eq(ObjectTrackState::Closed),
                        object_tracks::end_time_us.eq(payload.end_time_us),
                        object_tracks::detection_count.eq(detection_count),
                        object_tracks::max_confidence.eq(payload.max_confidence),
                        object_tracks::mean_confidence.eq(payload.mean_confidence),
                        object_tracks::best_frame_time_us.eq(payload.best_frame_time_us),
                        object_tracks::best_bbox_json.eq(best_bbox_json),
                        object_tracks::observations_json.eq(observations_json),
                    ))
                    .execute(conn)?
            };

            if updated == 0 {
                return Err(Error::NotFound);
            }
            Ok(())
        })
    }

    /// Transition any `Confirmed` tracks to `Closed` (used on worker startup/restart/shutdown).
    pub fn close_all_confirmed_tracks(&self) -> Result<usize, Error> {
        db_write!(self, |conn| {
            let updated = diesel::update(
                object_tracks::table.filter(object_tracks::state.eq(ObjectTrackState::Confirmed)),
            )
            .set(object_tracks::state.eq(ObjectTrackState::Closed))
            .execute(conn)?;
            Ok(updated)
        })
    }

    /// Delete closed tracks older than each camera's oldest remaining video unit,
    /// falling back to `fallback_cutoff` for cameras with no video units.
    pub fn prune_old_object_tracks(&self, fallback_cutoff: DateTime<Utc>) -> Result<usize, Error> {
        let cutoff_us = datetime_to_micros(fallback_cutoff);
        db_write!(self, |conn| {
            let deleted = diesel::sql_query(
                "DELETE FROM object_tracks \
                 WHERE state = 'Closed' \
                   AND end_time_us < COALESCE(\
                       (SELECT MIN(begin_time_us) FROM video_units \
                        WHERE video_units.camera_name = object_tracks.camera_name \
                          AND video_units.state = 'Finalized'), \
                       ?\
                   )",
            )
            .bind::<BigInt, _>(cutoff_us)
            .execute(conn)?;
            Ok(deleted)
        })
    }

    /// Load a single track by ID (excluding soft-deleted cameras).
    pub fn fetch_object_track(&self, track_id: i64) -> Result<ObjectTrack, Error> {
        let row = db_read!(self, |conn| {
            Ok(object_tracks::table
                .inner_join(cameras::table)
                .filter(cameras::deletion_state.eq(ACTIVE))
                .filter(object_tracks::id.eq(track_id))
                .select(track_row_columns!())
                .first::<ObjectTrackRow>(conn)?)
        })?;
        row.try_into()
    }

    /// Load the raw JPEG snapshot bytes and state for a track (excluding soft-deleted cameras).
    pub fn fetch_object_track_snapshot(
        &self,
        track_id: i64,
    ) -> Result<(ObjectTrackState, Vec<u8>), Error> {
        let (state, blob) = db_read!(self, |conn| {
            Ok(object_tracks::table
                .inner_join(cameras::table)
                .filter(cameras::deletion_state.eq(ACTIVE))
                .filter(object_tracks::id.eq(track_id))
                .select((object_tracks::state, object_tracks::snapshot_jpeg))
                .first::<(ObjectTrackState, Option<Vec<u8>>)>(conn)?)
        })?;
        blob.map(|bytes| (state, bytes)).ok_or(Error::NotFound)
    }

    /// Fetch tracks overlapping the half-open window `[begin_time, end_time)`.
    ///
    /// Optionally filters by `camera_name` and/or `label`. Excludes soft-deleted cameras.
    pub fn fetch_object_tracks_in_range(
        &self,
        camera_name: Option<&str>,
        label: Option<&str>,
        begin_time: DateTime<Utc>,
        end_time: DateTime<Utc>,
    ) -> Result<Vec<ObjectTrack>, Error> {
        let begin_us = datetime_to_micros(begin_time);
        let end_us = datetime_to_micros(end_time);
        if begin_us >= end_us {
            return Ok(Vec::new());
        }

        let rows = db_read!(self, |conn| {
            let mut query = object_tracks::table
                .inner_join(cameras::table)
                .filter(cameras::deletion_state.eq(ACTIVE))
                .filter(object_tracks::start_time_us.lt(end_us))
                .filter(
                    object_tracks::end_time_us
                        .gt(begin_us)
                        .or(object_tracks::start_time_us
                            .eq(object_tracks::end_time_us)
                            .and(object_tracks::start_time_us.ge(begin_us))),
                )
                .select(track_row_columns!())
                .into_boxed();

            if let Some(camera) = camera_name {
                query = query.filter(object_tracks::camera_name.eq(camera));
            }
            if let Some(lbl) = label {
                query = query.filter(object_tracks::label.eq(lbl));
            }

            let rows = query
                .order((object_tracks::start_time_us.asc(), object_tracks::id.asc()))
                .load::<ObjectTrackRow>(conn)?;
            Ok(rows)
        })?;

        rows.into_iter().map(ObjectTrack::try_from).collect()
    }
}
