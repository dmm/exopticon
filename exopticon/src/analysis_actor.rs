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

use std::{
    collections::{HashMap, HashSet},
    env,
    process::Stdio,
    sync::Arc,
    time::Duration,
};

use anyhow::Context;
use chrono::Utc;
use futures::stream::StreamExt;
use tokio::{
    io::{AsyncBufReadExt, AsyncWriteExt, BufReader},
    process::{self, Child, ChildStdin, ChildStdout},
    sync::mpsc,
    task::spawn_blocking,
    time::{self, timeout, timeout_at},
};
use tokio_util::codec::{FramedRead, LengthDelimitedCodec, length_delimited};

use crate::{
    analysis_protocol::{
        InboundHeader, MAX_FRAME_BYTES, TrackPayload, WorkerEvent, decode_worker_event_body,
        encode_inbound_frame,
    },
    capture_actor::VideoPacket,
    metrics::{record_analysis_track_confirmed, record_analysis_worker_metrics},
    video_router::VideoRouter,
};

pub const ANALYSIS_CMD_ENV: &str = "EXOPTICON_ANALYSIS_CMD";
const ANALYSIS_PACKET_CHANNEL_CAPACITY: usize = 256;
const ANALYSIS_WRITE_TIMEOUT: Duration = Duration::from_secs(5);
const ANALYSIS_SHUTDOWN_TIMEOUT: Duration = Duration::from_secs(5);

#[derive(Clone, Debug, Eq, PartialEq)]
pub struct AnalysisWorkerSpec {
    pub program: String,
    pub args: Vec<String>,
}

impl AnalysisWorkerSpec {
    pub fn parse_command_line(command: &str) -> Option<Self> {
        let mut parts = command.split_whitespace();
        let program = parts.next()?.to_string();
        let args = parts.map(ToOwned::to_owned).collect();
        Some(Self { program, args })
    }

    pub fn from_env() -> Option<Self> {
        let raw = env::var(ANALYSIS_CMD_ENV).ok()?;
        Self::parse_command_line(&raw)
    }
}

pub enum Command {
    ReloadCameras,
    Stop,
}

async fn write_inbound_to_stdin(
    stdin: &mut ChildStdin,
    header: &InboundHeader,
    payload: &[u8],
) -> anyhow::Result<()> {
    let frame = encode_inbound_frame(header, payload).context("encoding inbound analysis frame")?;
    timeout(ANALYSIS_WRITE_TIMEOUT, async {
        stdin.write_all(&frame).await?;
        stdin.flush().await
    })
    .await
    .context("timed out writing frame to analysis worker stdin")?
    .context("writing frame to analysis worker stdin")
}

async fn wait_for_analysis_worker(
    child: &mut Child,
    deadline: time::Instant,
) -> anyhow::Result<()> {
    if let Ok(result) = timeout_at(deadline, child.wait()).await {
        result.context("waiting for analysis worker exit")?;
        return Ok(());
    }

    child
        .kill()
        .await
        .context("killing and reaping analysis worker after shutdown timed out")?;
    anyhow::bail!("analysis worker exceeded its shutdown deadline and was killed");
}

pub struct AnalysisActor {
    db: crate::db::Service,
    video_router: Arc<VideoRouter>,
    spec: AnalysisWorkerSpec,
    command_receiver: mpsc::Receiver<Command>,
    active_tracks: HashMap<(String, u64), i64>,
    enabled_cameras: HashSet<String>,
    shutdown_timeout: Duration,
}

impl AnalysisActor {
    pub fn new(
        db: crate::db::Service,
        video_router: Arc<VideoRouter>,
        spec: AnalysisWorkerSpec,
        command_receiver: mpsc::Receiver<Command>,
    ) -> Self {
        Self {
            db,
            video_router,
            spec,
            command_receiver,
            active_tracks: HashMap::new(),
            enabled_cameras: HashSet::new(),
            shutdown_timeout: ANALYSIS_SHUTDOWN_TIMEOUT,
        }
    }

    async fn load_enabled_cameras(&self) -> HashSet<String> {
        let db = self.db.clone();
        match spawn_blocking(move || db.fetch_analysis_enabled_cameras()).await {
            Ok(Ok(cameras)) => cameras,
            Ok(Err(err)) => {
                error!("Failed to load analysis-enabled cameras: {err}");
                self.enabled_cameras.clone()
            }
            Err(err) => {
                error!("Load analysis-enabled cameras task failed: {err}");
                self.enabled_cameras.clone()
            }
        }
    }

    fn spawn_worker(
        &self,
    ) -> anyhow::Result<(
        Child,
        ChildStdin,
        FramedRead<ChildStdout, LengthDelimitedCodec>,
    )> {
        info!(
            "Starting analysis worker: {} {:?}",
            self.spec.program, self.spec.args
        );
        let mut cmd = process::Command::new(&self.spec.program);
        cmd.args(&self.spec.args);
        cmd.stdin(Stdio::piped());
        cmd.stdout(Stdio::piped());
        cmd.stderr(Stdio::piped());
        cmd.kill_on_drop(true);
        // Keep terminal Ctrl-C from killing the worker before Shutdown is sent.
        cmd.process_group(0);

        let mut child = cmd
            .spawn()
            .with_context(|| format!("spawning analysis worker '{}'", self.spec.program))?;
        let stdin = child
            .stdin
            .take()
            .expect("Failed to open stdin on analysis worker child");
        let stdout = child
            .stdout
            .take()
            .expect("Failed to open stdout on analysis worker child");
        if let Some(stderr) = child.stderr.take() {
            tokio::spawn(async move {
                let mut lines = BufReader::new(stderr).lines();
                while let Ok(Some(line)) = lines.next_line().await {
                    warn!("analysis worker stderr: {line}");
                }
            });
        }

        let framed_stdout = length_delimited::Builder::new()
            .max_frame_length(MAX_FRAME_BYTES)
            .new_read(stdout);
        Ok((child, stdin, framed_stdout))
    }

    async fn close_orphaned_tracks(&self) {
        let db = self.db.clone();
        match spawn_blocking(move || db.close_all_confirmed_tracks()).await {
            Ok(Ok(count)) if count > 0 => {
                info!("Closed {count} orphaned confirmed object track(s)");
            }
            Ok(Ok(_)) => {}
            Ok(Err(err)) => {
                error!("Failed to close orphaned object tracks: {err}");
            }
            Err(err) => {
                error!("Orphaned track cleanup task failed: {err}");
            }
        }
    }

    async fn persist_track_confirmed(&mut self, payload: TrackPayload) {
        let key = (payload.camera_name.clone(), payload.worker_track_id);
        let camera_name = payload.camera_name.clone();
        let label = payload.label.clone();
        let db = self.db.clone();
        match spawn_blocking(move || db.insert_confirmed_track(&payload)).await {
            Ok(Ok(track_id)) => {
                self.active_tracks.insert(key, track_id);
                record_analysis_track_confirmed(&camera_name, &label);
            }
            Ok(Err(err)) => {
                error!(
                    "Failed to persist confirmed track {} for camera {}: {}",
                    key.1, key.0, err
                );
            }
            Err(err) => {
                error!("Track insert task failed: {err}");
            }
        }
    }

    async fn persist_track_updated(&mut self, payload: TrackPayload) {
        let key = (payload.camera_name.clone(), payload.worker_track_id);
        let Some(&track_id) = self.active_tracks.get(&key) else {
            self.persist_track_confirmed(payload).await;
            return;
        };

        let db = self.db.clone();
        match spawn_blocking(move || db.update_object_track(track_id, &payload)).await {
            Ok(Ok(())) => {}
            Ok(Err(err)) => {
                error!("Failed to update object track {track_id}: {err}");
            }
            Err(err) => {
                error!("Track update task failed: {err}");
            }
        }
    }

    async fn persist_track_closed(&mut self, payload: TrackPayload) {
        let key = (payload.camera_name.clone(), payload.worker_track_id);
        if let Some(track_id) = self.active_tracks.remove(&key) {
            let db = self.db.clone();
            match spawn_blocking(move || db.close_object_track(track_id, &payload)).await {
                Ok(Ok(())) => {}
                Ok(Err(err)) => {
                    error!("Failed to close object track {track_id}: {err}");
                }
                Err(err) => {
                    error!("Track close task failed: {err}");
                }
            }
            return;
        }

        // If the worker closed a track without a prior confirmed event, still persist it closed.
        let camera_name = payload.camera_name.clone();
        let label = payload.label.clone();
        let db = self.db.clone();
        match spawn_blocking(move || {
            let id = db.insert_confirmed_track(&payload)?;
            db.close_object_track(id, &payload)
        })
        .await
        {
            Ok(Ok(())) => {
                record_analysis_track_confirmed(&camera_name, &label);
            }
            Ok(Err(err)) => {
                error!(
                    "Failed to persist closed track {} for camera {}: {}",
                    key.1, key.0, err
                );
            }
            Err(err) => {
                error!("Track close fallback task failed: {err}");
            }
        }
    }

    async fn handle_worker_event(&mut self, event: WorkerEvent) {
        match event {
            WorkerEvent::Ready {
                protocol_version,
                model,
            } => {
                info!("Analysis worker ready (protocol v{protocol_version}, model={model})");
            }
            WorkerEvent::TrackConfirmed(payload) => {
                self.persist_track_confirmed(payload).await;
            }
            WorkerEvent::TrackUpdated(payload) => {
                self.persist_track_updated(payload).await;
            }
            WorkerEvent::TrackClosed(payload) => {
                self.persist_track_closed(payload).await;
            }
            WorkerEvent::Metrics {
                decoded_frames,
                analyzed_frames,
                dropped_frames,
                active_tracks,
                inference_latency_p50_ms,
                inference_latency_p95_ms,
            } => {
                debug!(
                    "Analysis worker metrics: decoded={decoded_frames} analyzed={analyzed_frames} \
                     dropped={dropped_frames} active_tracks={active_tracks} \
                     p50={inference_latency_p50_ms:.1}ms p95={inference_latency_p95_ms:.1}ms"
                );
                record_analysis_worker_metrics(
                    active_tracks,
                    inference_latency_p50_ms,
                    inference_latency_p95_ms,
                );
            }
            WorkerEvent::Log { level, message } => match level.to_ascii_lowercase().as_str() {
                "error" => error!("analysis worker: {message}"),
                "warn" | "warning" => warn!("analysis worker: {message}"),
                "debug" => debug!("analysis worker: {message}"),
                "trace" => trace!("analysis worker: {message}"),
                _ => info!("analysis worker: {message}"),
            },
        }
    }

    async fn shutdown_worker(
        &mut self,
        child: &mut Child,
        stdin: Option<ChildStdin>,
        framed_stdout: &mut FramedRead<ChildStdout, LengthDelimitedCodec>,
    ) -> anyhow::Result<()> {
        if let Some(mut stdin) = stdin {
            if let Err(err) =
                write_inbound_to_stdin(&mut stdin, &InboundHeader::Shutdown, &[]).await
            {
                debug!("Ignoring error writing shutdown to analysis worker stdin: {err}");
            }
            drop(stdin);
        }

        let deadline = time::Instant::now() + self.shutdown_timeout;
        // Drain any final TrackClosed events emitted by the worker before EOF.
        while let Ok(Some(frame)) = timeout_at(deadline, framed_stdout.next()).await {
            match frame {
                Ok(bytes) => match decode_worker_event_body(&bytes) {
                    Ok(event) => self.handle_worker_event(event).await,
                    Err(err) => {
                        warn!("Ignoring invalid analysis event during shutdown: {err}");
                    }
                },
                Err(err) => {
                    debug!("Analysis worker stdout ended during shutdown: {err}");
                    break;
                }
            }
        }

        wait_for_analysis_worker(child, deadline).await
    }

    pub async fn run(mut self) -> anyhow::Result<()> {
        self.close_orphaned_tracks().await;
        self.enabled_cameras = self.load_enabled_cameras().await;
        let (mut child, mut child_stdin, mut framed_stdout) = self.spawn_worker()?;
        let (packet_tx, mut packet_rx) =
            mpsc::channel::<VideoPacket>(ANALYSIS_PACKET_CHANNEL_CAPACITY);
        self.video_router
            .register_video_tap(packet_tx, self.enabled_cameras.clone())
            .await;

        let mut graceful_stop = false;
        let run_result: anyhow::Result<()> = 'run: loop {
            tokio::select! {
                biased;
                cmd = self.command_receiver.recv() => match cmd {
                    Some(Command::Stop) | None => {
                        info!("Stopping analysis actor...");
                        graceful_stop = true;
                        break Ok(());
                    }
                    Some(Command::ReloadCameras) => {
                        let next_enabled = self.load_enabled_cameras().await;
                        self.video_router
                            .set_video_tap_cameras(next_enabled.clone())
                            .await;
                        let removed: Vec<String> = self
                            .enabled_cameras
                            .difference(&next_enabled)
                            .cloned()
                            .collect();
                        self.enabled_cameras = next_enabled;
                        for camera_name in removed {
                            let header = InboundHeader::CameraRemoved { camera_name };
                            if let Err(err) = write_inbound_to_stdin(&mut child_stdin, &header, &[]).await {
                                break 'run Err(err);
                            }
                        }
                    }
                },
                msg = framed_stdout.next() => match msg {
                    Some(Ok(bytes)) => {
                        let event = decode_worker_event_body(&bytes)
                            .context("decoding analysis worker event")?;
                        self.handle_worker_event(event).await;
                    }
                    Some(Err(err)) => {
                        break Err(anyhow::anyhow!("analysis worker stdout error: {err}"));
                    }
                    None => {
                        break Err(anyhow::anyhow!("analysis worker closed its stdout"));
                    }
                },
                Some(packet) = packet_rx.recv() => {
                    let header = InboundHeader::Packet {
                        camera_name: packet.camera_name,
                        codec: packet.encoding.codec_name().to_string(),
                        pts_90k: packet.timestamp,
                        duration_us: packet.duration,
                        utc_us: Utc::now().timestamp_micros(),
                    };
                    if let Err(err) = write_inbound_to_stdin(&mut child_stdin, &header, &packet.data).await {
                        break Err(err);
                    }
                },
                status = child.wait() => {
                    match status {
                        Ok(exit) => break Err(anyhow::anyhow!("analysis worker exited unexpectedly: {exit}")),
                        Err(err) => break Err(anyhow::anyhow!("waiting on analysis worker failed: {err}")),
                    }
                }
            }
        };

        self.video_router.clear_video_tap().await;

        let shutdown_result = if graceful_stop {
            self.shutdown_worker(&mut child, Some(child_stdin), &mut framed_stdout)
                .await
        } else {
            drop(child_stdin);
            let deadline = time::Instant::now() + self.shutdown_timeout;
            wait_for_analysis_worker(&mut child, deadline).await
        };

        if !self.active_tracks.is_empty() {
            self.close_orphaned_tracks().await;
            self.active_tracks.clear();
        }

        if let Err(err) = run_result {
            if let Err(stop_err) = shutdown_result {
                warn!("Additional error cleaning up analysis worker: {stop_err}");
            }
            return Err(err);
        }
        shutdown_result
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn analysis_worker_spec_parses_command_and_ignores_blank_input() {
        assert_eq!(AnalysisWorkerSpec::parse_command_line(""), None);
        assert_eq!(AnalysisWorkerSpec::parse_command_line("   \t\n  "), None);
        assert_eq!(
            AnalysisWorkerSpec::parse_command_line(
                "uv run --directory analysis exopticon-analysis worker --model yolo11s.pt"
            ),
            Some(AnalysisWorkerSpec {
                program: "uv".to_string(),
                args: vec![
                    "run".to_string(),
                    "--directory".to_string(),
                    "analysis".to_string(),
                    "exopticon-analysis".to_string(),
                    "worker".to_string(),
                    "--model".to_string(),
                    "yolo11s.pt".to_string(),
                ],
            })
        );
    }

    #[tokio::test]
    async fn worker_past_shutdown_deadline_is_killed_and_reaped() {
        let mut child = process::Command::new("sh")
            .arg("-c")
            .arg("trap '' TERM INT; sleep 60")
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .process_group(0)
            .spawn()
            .expect("spawn stubborn child");

        let deadline = time::Instant::now() + Duration::from_millis(50);
        let err = wait_for_analysis_worker(&mut child, deadline)
            .await
            .expect_err("stubborn worker should time out and be killed");
        assert!(err.to_string().contains("shutdown deadline"));
        assert!(child.try_wait().expect("try_wait").is_some());
    }
}
