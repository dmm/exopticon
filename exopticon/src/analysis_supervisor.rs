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
}
