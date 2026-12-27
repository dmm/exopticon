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

use std::{sync::Arc, time::Duration};

use tokio::{
    sync::mpsc,
    task::{JoinError, JoinHandle},
    time::sleep,
};

use crate::{
    analysis_actor::{self, AnalysisActor, AnalysisWorkerSpec},
    metrics::record_analysis_restart,
    video_router::VideoRouter,
};

const DEFAULT_RESTART_DELAY: Duration = Duration::from_secs(5);

#[allow(dead_code)] // Restart and CameraRemoved will be wired into camera lifecycle routes.
pub enum Command {
    Restart,
    CameraRemoved(String),
    Shutdown,
}

pub struct AnalysisSupervisor {
    db: crate::db::Service,
    video_router: Arc<VideoRouter>,
    spec: AnalysisWorkerSpec,
    restart_delay: Duration,
    command_sender: mpsc::Sender<Command>,
    command_receiver: mpsc::Receiver<Command>,
    actor_channel: Option<mpsc::Sender<analysis_actor::Command>>,
    actor_handle: Option<JoinHandle<anyhow::Result<()>>>,
}

impl AnalysisSupervisor {
    pub fn new(
        db: crate::db::Service,
        video_router: Arc<VideoRouter>,
        spec: AnalysisWorkerSpec,
    ) -> Self {
        let (command_sender, command_receiver) = mpsc::channel(8);
        Self {
            db,
            video_router,
            spec,
            restart_delay: DEFAULT_RESTART_DELAY,
            command_sender,
            command_receiver,
            actor_channel: None,
            actor_handle: None,
        }
    }

    #[cfg(test)]
    pub const fn with_restart_delay(mut self, delay: Duration) -> Self {
        self.restart_delay = delay;
        self
    }

    pub fn get_command_channel(&self) -> mpsc::Sender<Command> {
        self.command_sender.clone()
    }

    fn spawn_actor(&mut self) {
        let (tx, rx) = mpsc::channel(8);
        let actor = AnalysisActor::new(
            self.db.clone(),
            Arc::clone(&self.video_router),
            self.spec.clone(),
            rx,
        );
        self.actor_channel = Some(tx);
        self.actor_handle = Some(tokio::spawn(actor.run()));
    }

    async fn stop_actor(&mut self) {
        if let Some(tx) = self.actor_channel.take() {
            let _ = tx.send(analysis_actor::Command::Stop).await;
        }
        if let Some(handle) = self.actor_handle.take() {
            match handle.await {
                Ok(Ok(())) => {}
                Ok(Err(err)) => {
                    warn!("Analysis actor returned error during stop: {err}");
                }
                Err(err) => {
                    error!("Analysis actor task failed during stop: {err}");
                }
            }
        }
    }

    fn log_unexpected_exit(outcome: Result<anyhow::Result<()>, JoinError>) {
        match outcome {
            Ok(Ok(())) => warn!("Analysis actor exited unexpectedly without error"),
            Ok(Err(err)) => error!("Analysis actor exited unexpectedly: {err}"),
            Err(err) => error!("Analysis actor task panicked: {err}"),
        }
    }

    pub async fn supervise(mut self) -> anyhow::Result<()> {
        // Check if Shutdown was already queued before spawning the worker.
        if matches!(self.command_receiver.try_recv(), Ok(Command::Shutdown)) {
            info!("Analysis supervisor received shutdown before startup");
            return Ok(());
        }

        self.spawn_actor();

        loop {
            if let Some(handle) = self.actor_handle.as_mut() {
                tokio::select! {
                    biased;
                    cmd = self.command_receiver.recv() => match cmd {
                        Some(Command::Restart) => {
                            info!("Restarting analysis worker by command...");
                            self.stop_actor().await;
                            self.spawn_actor();
                        }
                        Some(Command::CameraRemoved(camera_name)) => {
                            if let Some(tx) = &self.actor_channel {
                                let _ = tx.send(analysis_actor::Command::CameraRemoved(camera_name)).await;
                            }
                        }
                        Some(Command::Shutdown) | None => {
                            info!("Shutting down analysis supervisor...");
                            self.command_receiver.close();
                            self.stop_actor().await;
                            return Ok(());
                        }
                    },
                    outcome = handle => {
                        self.actor_handle = None;
                        self.actor_channel = None;
                        Self::log_unexpected_exit(outcome);
                        record_analysis_restart();
                    }
                }
            } else {
                // Wait for restart backoff, interruptible by Shutdown or Restart.
                tokio::select! {
                    biased;
                    cmd = self.command_receiver.recv() => match cmd {
                        Some(Command::Restart) => {
                            self.spawn_actor();
                        }
                        Some(Command::CameraRemoved(_)) => {}
                        Some(Command::Shutdown) | None => {
                            info!("Shutting down analysis supervisor during restart backoff...");
                            self.command_receiver.close();
                            return Ok(());
                        }
                    },
                    () = sleep(self.restart_delay) => {
                        info!("Restarting analysis actor after backoff...");
                        self.spawn_actor();
                    }
                }
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use tokio::time::timeout;

    #[tokio::test]
    async fn shutdown_before_startup_exits_without_spawning_worker() {
        let (_dir, db) = crate::db::tests::configured_service();
        let supervisor = AnalysisSupervisor::new(
            db,
            Arc::new(VideoRouter::new()),
            AnalysisWorkerSpec {
                program: "nonexistent-binary-that-must-not-run".to_string(),
                args: Vec::new(),
            },
        );
        let cmd_tx = supervisor.get_command_channel();
        cmd_tx.send(Command::Shutdown).await.expect("send shutdown");

        timeout(Duration::from_secs(2), supervisor.supervise())
            .await
            .expect("supervisor exited promptly")
            .expect("supervisor succeeded");
    }

    #[tokio::test]
    async fn supervisor_restarts_crashing_worker_and_shuts_down_cleanly() {
        let (dir, db) = crate::db::tests::configured_service();
        let marker = dir.path().join("starts.log");
        let script = format!("echo started >> '{}'; exit 1", marker.display());
        let supervisor = AnalysisSupervisor::new(
            db,
            Arc::new(VideoRouter::new()),
            AnalysisWorkerSpec {
                program: "sh".to_string(),
                args: vec!["-c".to_string(), script],
            },
        )
        .with_restart_delay(Duration::from_millis(30));

        let cmd_tx = supervisor.get_command_channel();
        let handle = tokio::spawn(supervisor.supervise());

        // Wait until the worker has been spawned at least twice (initial + restart).
        timeout(Duration::from_secs(3), async {
            loop {
                if let Ok(content) = std::fs::read_to_string(&marker)
                    && content.lines().count() >= 2
                {
                    break;
                }
                sleep(Duration::from_millis(15)).await;
            }
        })
        .await
        .expect("worker should restart after crash");

        cmd_tx.send(Command::Shutdown).await.expect("send shutdown");
        timeout(Duration::from_secs(3), handle)
            .await
            .expect("supervisor task joined")
            .expect("supervisor task did not panic")
            .expect("supervisor returned ok");
    }

    #[tokio::test]
    async fn end_to_end_packets_flow_through_video_router_and_skeleton_worker_into_sqlite() {
        use std::path::PathBuf;

        use chrono::{Duration as ChronoDuration, Utc};
        use exserial::models::PacketEncoding;

        use crate::{capture_actor::VideoPacket, db::object_tracks::ObjectTrackState};

        let (_dir, db) = crate::db::tests::configured_service();
        let router = Arc::new(VideoRouter::new());
        let analysis_src = PathBuf::from(env!("CARGO_MANIFEST_DIR"))
            .join("..")
            .join("analysis")
            .join("src");
        let bootstrap = format!(
            "import sys; sys.path.insert(0, {:?}); \
             from exopticon_analysis.worker import run_worker_cli; \
             raise SystemExit(run_worker_cli(['--skeleton', '--synthetic-track-packets', '2', '--metrics-interval-packets', '2']))",
            analysis_src.display().to_string()
        );
        let supervisor = AnalysisSupervisor::new(
            db.clone(),
            Arc::clone(&router),
            AnalysisWorkerSpec {
                program: "python3".to_string(),
                args: vec!["-c".to_string(), bootstrap],
            },
        );
        let cmd_tx = supervisor.get_command_channel();
        let handle = tokio::spawn(supervisor.supervise());

        // Wait until the actor registers its VideoRouter tap.
        timeout(Duration::from_secs(5), async {
            while !router.has_video_tap().await {
                sleep(Duration::from_millis(10)).await;
            }
        })
        .await
        .expect("analysis video tap registered");

        let window_begin = Utc::now() - ChronoDuration::seconds(5);
        let h264_pkt = |camera: &str, pts: i64, byte: u8| VideoPacket {
            camera_name: camera.to_string(),
            encoding: PacketEncoding::H264,
            data: vec![0x00, 0x00, 0x00, 0x01, byte],
            timestamp: pts,
            duration: 66_667,
        };

        // Send 3 H.264 packets for "front" (confirm at #2, update at #3) plus an audio packet
        // for "back" that must be ignored by the video-only tap.
        router.send_video(h264_pkt("front", 90_000, 0x67)).await;
        router.send_video(h264_pkt("front", 96_000, 0x65)).await;
        router.send_video(h264_pkt("front", 102_000, 0x41)).await;
        router
            .send_video(VideoPacket {
                camera_name: "back".to_string(),
                encoding: PacketEncoding::PCMU,
                data: vec![0x7f; 160],
                timestamp: 90_000,
                duration: 20_000,
            })
            .await;

        timeout(Duration::from_secs(5), async {
            loop {
                let tracks = db
                    .fetch_object_tracks_in_range(
                        Some("front"),
                        Some("person"),
                        window_begin,
                        Utc::now() + ChronoDuration::seconds(5),
                    )
                    .expect("query front tracks");
                if tracks.len() == 1
                    && tracks[0].state == ObjectTrackState::Confirmed
                    && tracks[0].detection_count == 3
                {
                    break;
                }
                sleep(Duration::from_millis(15)).await;
            }
        })
        .await
        .expect("front confirmed track persisted and updated");

        // CameraRemoved closes "front"'s active track cleanly.
        cmd_tx
            .send(Command::CameraRemoved("front".to_string()))
            .await
            .expect("send camera removed");
        timeout(Duration::from_secs(5), async {
            loop {
                let tracks = db
                    .fetch_object_tracks_in_range(
                        Some("front"),
                        None,
                        window_begin,
                        Utc::now() + ChronoDuration::seconds(5),
                    )
                    .expect("query closed front track");
                if tracks.len() == 1 && tracks[0].state == ObjectTrackState::Closed {
                    break;
                }
                sleep(Duration::from_millis(15)).await;
            }
        })
        .await
        .expect("front track closed on CameraRemoved");

        // Confirm a track on "back", then verify Shutdown drains its final TrackClosed event.
        router.send_video(h264_pkt("back", 90_000, 0x67)).await;
        router.send_video(h264_pkt("back", 96_000, 0x65)).await;
        timeout(Duration::from_secs(5), async {
            loop {
                let tracks = db
                    .fetch_object_tracks_in_range(
                        Some("back"),
                        Some("person"),
                        window_begin,
                        Utc::now() + ChronoDuration::seconds(5),
                    )
                    .expect("query back tracks");
                if tracks.len() == 1 && tracks[0].state == ObjectTrackState::Confirmed {
                    break;
                }
                sleep(Duration::from_millis(15)).await;
            }
        })
        .await
        .expect("back track confirmed");

        cmd_tx.send(Command::Shutdown).await.expect("send shutdown");
        timeout(Duration::from_secs(5), handle)
            .await
            .expect("supervisor exited")
            .expect("supervisor task ok")
            .expect("supervisor returned ok");

        let back_tracks = db
            .fetch_object_tracks_in_range(
                Some("back"),
                None,
                window_begin,
                Utc::now() + ChronoDuration::seconds(5),
            )
            .expect("query final back tracks");
        assert_eq!(back_tracks.len(), 1);
        assert_eq!(back_tracks[0].state, ObjectTrackState::Closed);
        assert_eq!(back_tracks[0].detection_count, 2);
    }
}
