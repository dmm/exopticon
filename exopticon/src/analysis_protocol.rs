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

use std::io;
#[cfg(test)]
use std::io::{Read, Write};

use serde::{Deserialize, Serialize};

#[cfg(test)]
pub const PROTOCOL_VERSION: u32 = 1;
pub const MAX_FRAME_BYTES: usize = 16 * 1024 * 1024;

#[derive(Clone, Debug, Deserialize, PartialEq, Serialize)]
pub struct BoundingBox {
    pub x1: f64,
    pub y1: f64,
    pub x2: f64,
    pub y2: f64,
}

#[derive(Clone, Debug, Deserialize, PartialEq, Serialize)]
pub struct TrackObservation {
    pub time_us: i64,
    pub confidence: f64,
    pub bbox: BoundingBox,
}

#[derive(Clone, Debug, Deserialize, PartialEq, Serialize)]
pub struct TrackPayload {
    pub camera_name: String,
    pub worker_track_id: u64,
    pub label: String,
    pub start_time_us: i64,
    pub confirmed_time_us: i64,
    pub end_time_us: i64,
    pub detection_count: u32,
    pub max_confidence: f64,
    pub mean_confidence: f64,
    pub best_frame_time_us: i64,
    pub best_bbox: BoundingBox,
    #[serde(default)]
    pub observations: Vec<TrackObservation>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub snapshot_jpeg_b64: Option<String>,
}

/// JSON header for messages sent from EXOPTICON to the analysis worker on `stdin`.
///
/// Framed on the wire as:
/// `[u32 BE total_len][u32 BE header_json_len][utf8 header JSON][binary payload]`
/// where `total_len = 4 + header_json_len + binary_payload.len()`.
#[derive(Clone, Debug, Deserialize, Eq, PartialEq, Serialize)]
#[serde(tag = "type", rename_all = "snake_case")]
pub enum InboundHeader {
    Packet {
        camera_name: String,
        codec: String,
        pts_90k: i64,
        duration_us: i64,
        utc_us: i64,
    },
    CameraRemoved {
        camera_name: String,
    },
    Shutdown,
}

/// Decoded inbound message pairing its structured header with any raw packet bytes.
#[cfg(test)]
#[derive(Clone, Debug, Eq, PartialEq)]
pub struct InboundMessage {
    pub header: InboundHeader,
    pub payload: Vec<u8>,
}

/// Messages sent from the analysis worker to EXOPTICON on `stdout`.
///
/// Framed on the wire as `[u32 BE payload_len][utf8 JSON]`.
#[derive(Clone, Debug, Deserialize, PartialEq, Serialize)]
#[serde(tag = "type", rename_all = "snake_case")]
pub enum WorkerEvent {
    Ready {
        protocol_version: u32,
        model: String,
    },
    TrackConfirmed(TrackPayload),
    TrackUpdated(TrackPayload),
    TrackClosed(TrackPayload),
    Metrics {
        decoded_frames: u64,
        analyzed_frames: u64,
        dropped_frames: u64,
        active_tracks: u32,
        inference_latency_p50_ms: f64,
        inference_latency_p95_ms: f64,
    },
    Log {
        level: String,
        message: String,
    },
}

/// Encode an inbound message body (without the outer 4-byte `total_len` prefix),
/// suitable for passing directly to `tokio_util::codec::LengthDelimitedCodec`.
pub fn encode_inbound_body(header: &InboundHeader, payload: &[u8]) -> io::Result<Vec<u8>> {
    let header_json = serde_json::to_vec(header)
        .map_err(|err| io::Error::new(io::ErrorKind::InvalidData, err))?;
    let total_len = 4usize
        .checked_add(header_json.len())
        .and_then(|len| len.checked_add(payload.len()))
        .ok_or_else(|| {
            io::Error::new(io::ErrorKind::InvalidInput, "inbound frame length overflow")
        })?;
    if total_len > MAX_FRAME_BYTES {
        return Err(io::Error::new(
            io::ErrorKind::InvalidInput,
            format!("inbound frame exceeds max size ({total_len} > {MAX_FRAME_BYTES})"),
        ));
    }
    let header_len = u32::try_from(header_json.len())
        .map_err(|_| io::Error::new(io::ErrorKind::InvalidInput, "header JSON too large"))?;

    let mut body = Vec::with_capacity(total_len);
    body.extend_from_slice(&header_len.to_be_bytes());
    body.extend_from_slice(&header_json);
    body.extend_from_slice(payload);
    Ok(body)
}

/// Encode a complete length-prefixed inbound frame (`[total_len][header_len][header][payload]`).
pub fn encode_inbound_frame(header: &InboundHeader, payload: &[u8]) -> io::Result<Vec<u8>> {
    let body = encode_inbound_body(header, payload)?;
    let total_len = u32::try_from(body.len())
        .map_err(|_| io::Error::new(io::ErrorKind::InvalidInput, "frame body too large"))?;

    let mut frame = Vec::with_capacity(4 + body.len());
    frame.extend_from_slice(&total_len.to_be_bytes());
    frame.extend_from_slice(&body);
    Ok(frame)
}

/// Decode an inbound body (after stripping the outer 4-byte `total_len` prefix).
#[cfg(test)]
pub fn decode_inbound_body(body: &[u8]) -> io::Result<InboundMessage> {
    if body.len() > MAX_FRAME_BYTES {
        return Err(io::Error::new(
            io::ErrorKind::InvalidData,
            format!(
                "inbound frame exceeds max size ({} > {MAX_FRAME_BYTES})",
                body.len()
            ),
        ));
    }
    if body.len() < 4 {
        return Err(io::Error::new(
            io::ErrorKind::InvalidData,
            "inbound frame shorter than 4-byte header length",
        ));
    }
    let header_len = u32::from_be_bytes([body[0], body[1], body[2], body[3]]) as usize;
    let payload_offset = 4usize
        .checked_add(header_len)
        .ok_or_else(|| io::Error::new(io::ErrorKind::InvalidData, "header length overflow"))?;
    if payload_offset > body.len() {
        return Err(io::Error::new(
            io::ErrorKind::InvalidData,
            format!(
                "inbound header length {header_len} exceeds frame body length {}",
                body.len() - 4
            ),
        ));
    }
    let header: InboundHeader = serde_json::from_slice(&body[4..payload_offset])
        .map_err(|err| io::Error::new(io::ErrorKind::InvalidData, err))?;
    let payload = body[payload_offset..].to_vec();
    Ok(InboundMessage { header, payload })
}

/// Write a complete length-prefixed inbound frame to a synchronous writer.
#[cfg(test)]
pub fn write_inbound_frame<W: Write>(
    writer: &mut W,
    header: &InboundHeader,
    payload: &[u8],
) -> io::Result<()> {
    let frame = encode_inbound_frame(header, payload)?;
    writer.write_all(&frame)?;
    writer.flush()
}

/// Read a complete length-prefixed inbound frame from a synchronous reader.
#[cfg(test)]
pub fn read_inbound_frame<R: Read>(reader: &mut R) -> io::Result<InboundMessage> {
    let mut len_buf = [0u8; 4];
    reader.read_exact(&mut len_buf)?;
    let total_len = u32::from_be_bytes(len_buf) as usize;
    if total_len > MAX_FRAME_BYTES {
        return Err(io::Error::new(
            io::ErrorKind::InvalidData,
            format!("inbound frame exceeds max size ({total_len} > {MAX_FRAME_BYTES})"),
        ));
    }
    let mut body = vec![0u8; total_len];
    reader.read_exact(&mut body)?;
    decode_inbound_body(&body)
}

/// Encode a `WorkerEvent` body (UTF-8 JSON, without the outer 4-byte length prefix).
#[cfg(test)]
pub fn encode_worker_event_body(event: &WorkerEvent) -> io::Result<Vec<u8>> {
    let body =
        serde_json::to_vec(event).map_err(|err| io::Error::new(io::ErrorKind::InvalidData, err))?;
    if body.len() > MAX_FRAME_BYTES {
        return Err(io::Error::new(
            io::ErrorKind::InvalidInput,
            format!(
                "worker event exceeds max size ({} > {MAX_FRAME_BYTES})",
                body.len()
            ),
        ));
    }
    Ok(body)
}

/// Encode a complete length-prefixed worker event frame (`[len][utf8 JSON]`).
#[cfg(test)]
pub fn encode_worker_event_frame(event: &WorkerEvent) -> io::Result<Vec<u8>> {
    let body = encode_worker_event_body(event)?;
    let len = u32::try_from(body.len())
        .map_err(|_| io::Error::new(io::ErrorKind::InvalidInput, "event body too large"))?;
    let mut frame = Vec::with_capacity(4 + body.len());
    frame.extend_from_slice(&len.to_be_bytes());
    frame.extend_from_slice(&body);
    Ok(frame)
}

/// Decode a `WorkerEvent` from the JSON payload supplied by `LengthDelimitedCodec`.
pub fn decode_worker_event_body(body: &[u8]) -> io::Result<WorkerEvent> {
    if body.len() > MAX_FRAME_BYTES {
        return Err(io::Error::new(
            io::ErrorKind::InvalidData,
            format!(
                "worker event exceeds max size ({} > {MAX_FRAME_BYTES})",
                body.len()
            ),
        ));
    }
    serde_json::from_slice(body).map_err(|err| io::Error::new(io::ErrorKind::InvalidData, err))
}

/// Read a complete length-prefixed `WorkerEvent` frame from a synchronous reader.
#[cfg(test)]
pub fn read_worker_event_frame<R: Read>(reader: &mut R) -> io::Result<WorkerEvent> {
    let mut len_buf = [0u8; 4];
    reader.read_exact(&mut len_buf)?;
    let len = u32::from_be_bytes(len_buf) as usize;
    if len > MAX_FRAME_BYTES {
        return Err(io::Error::new(
            io::ErrorKind::InvalidData,
            format!("worker event exceeds max size ({len} > {MAX_FRAME_BYTES})"),
        ));
    }
    let mut body = vec![0u8; len];
    reader.read_exact(&mut body)?;
    decode_worker_event_body(&body)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn sample_track_payload() -> TrackPayload {
        TrackPayload {
            camera_name: "backyard".to_string(),
            worker_track_id: 42,
            label: "person".to_string(),
            start_time_us: 1_766_500_000_000_000,
            confirmed_time_us: 1_766_500_000_400_000,
            end_time_us: 1_766_500_005_000_000,
            detection_count: 15,
            max_confidence: 0.91,
            mean_confidence: 0.84,
            best_frame_time_us: 1_766_500_002_000_000,
            best_bbox: BoundingBox {
                x1: 120.5,
                y1: 240.0,
                x2: 310.25,
                y2: 680.75,
            },
            observations: vec![TrackObservation {
                time_us: 1_766_500_000_000_000,
                confidence: 0.78,
                bbox: BoundingBox {
                    x1: 100.0,
                    y1: 230.0,
                    x2: 290.0,
                    y2: 660.0,
                },
            }],
            snapshot_jpeg_b64: Some("/9j/4AAQ".to_string()),
        }
    }

    #[test]
    fn all_inbound_messages_round_trip_with_raw_payload_bytes() {
        let cases = [
            InboundMessage {
                header: InboundHeader::Packet {
                    camera_name: "backyard".to_string(),
                    codec: "h264".to_string(),
                    pts_90k: 270_000,
                    duration_us: 66_667,
                    utc_us: 1_766_500_000_123_456,
                },
                payload: vec![0x00, 0x00, 0x00, 0x01, 0x67, 0x64, 0xff],
            },
            InboundMessage {
                header: InboundHeader::CameraRemoved {
                    camera_name: "frontdoor".to_string(),
                },
                payload: Vec::new(),
            },
            InboundMessage {
                header: InboundHeader::Shutdown,
                payload: Vec::new(),
            },
        ];

        for expected in cases {
            let mut buf = Vec::new();
            write_inbound_frame(&mut buf, &expected.header, &expected.payload)
                .expect("write inbound frame");

            let outer_len = u32::from_be_bytes(buf[..4].try_into().unwrap()) as usize;
            assert_eq!(outer_len, buf.len() - 4);

            let from_body = decode_inbound_body(&buf[4..]).expect("decode inbound body");
            assert_eq!(from_body, expected);

            let from_reader = read_inbound_frame(&mut buf.as_slice()).expect("read inbound frame");
            assert_eq!(from_reader, expected);
        }
    }

    #[test]
    fn all_worker_events_round_trip_and_preserve_type_tags() {
        let track = sample_track_payload();
        let events = [
            (
                "ready",
                WorkerEvent::Ready {
                    protocol_version: PROTOCOL_VERSION,
                    model: "yolo11s_960_b16_fp16.engine".to_string(),
                },
            ),
            (
                "track_confirmed",
                WorkerEvent::TrackConfirmed(track.clone()),
            ),
            ("track_updated", WorkerEvent::TrackUpdated(track.clone())),
            ("track_closed", WorkerEvent::TrackClosed(track)),
            (
                "metrics",
                WorkerEvent::Metrics {
                    decoded_frames: 300,
                    analyzed_frames: 100,
                    dropped_frames: 1,
                    active_tracks: 2,
                    inference_latency_p50_ms: 19.3,
                    inference_latency_p95_ms: 32.7,
                },
            ),
            (
                "log",
                WorkerEvent::Log {
                    level: "info".to_string(),
                    message: "worker ready".to_string(),
                },
            ),
        ];

        for (expected_tag, event) in events {
            let frame = encode_worker_event_frame(&event).expect("encode worker event");
            let outer_len = u32::from_be_bytes(frame[..4].try_into().unwrap()) as usize;
            assert_eq!(outer_len, frame.len() - 4);

            let raw_json: serde_json::Value =
                serde_json::from_slice(&frame[4..]).expect("valid JSON");
            assert_eq!(raw_json["type"], expected_tag);

            let from_body =
                decode_worker_event_body(&frame[4..]).expect("decode worker event body");
            assert_eq!(from_body, event);

            let from_reader =
                read_worker_event_frame(&mut frame.as_slice()).expect("read worker event frame");
            assert_eq!(from_reader, event);
        }
    }

    #[test]
    fn inbound_frame_with_truncated_header_length_is_rejected() {
        let short = [0u8, 1u8];
        let err = decode_inbound_body(&short).unwrap_err();
        assert_eq!(err.kind(), io::ErrorKind::InvalidData);

        // Claims header length 50 bytes when only 2 bytes follow.
        let overflow = [0u8, 0u8, 0u8, 50u8, b'{', b'}'];
        let err = decode_inbound_body(&overflow).unwrap_err();
        assert_eq!(err.kind(), io::ErrorKind::InvalidData);
    }

    #[test]
    fn oversize_inbound_frame_is_rejected_without_allocating() {
        let too_large = u32::try_from(MAX_FRAME_BYTES + 1).unwrap().to_be_bytes();
        let err = read_inbound_frame(&mut too_large.as_slice()).unwrap_err();
        assert_eq!(err.kind(), io::ErrorKind::InvalidData);
    }

    #[test]
    fn invalid_worker_event_json_returns_invalid_data() {
        let err = decode_worker_event_body(br#"{"type":"unknown_event"}"#).unwrap_err();
        assert_eq!(err.kind(), io::ErrorKind::InvalidData);
    }
}
