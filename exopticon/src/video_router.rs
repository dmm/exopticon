/*
 * Exopticon - A free video surveillance system.
 * Copyright (C) 2025 David Matthew Mattli <dmm@mattli.us>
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
    sync::Arc,
};

use crate::onvif_actor::KeyframeRequestGate;
use exserial::models::PacketEncoding;
use tokio::sync::{RwLock, mpsc};

use crate::{
    capture_actor::VideoPacket, metrics::record_analysis_packet_dropped, webrtc_client::ClientId,
};

type VideoPacketVec = Vec<(ClientId, mpsc::Sender<VideoPacket>)>;

struct VideoTap {
    sender: mpsc::Sender<VideoPacket>,
    enabled_cameras: HashSet<String>,
}

pub struct VideoRouter {
    // camera name → list of (client_id, sender) pairs
    subscriptions: Arc<RwLock<HashMap<String, VideoPacketVec>>>,
    keyframe_requests: RwLock<HashMap<String, Arc<KeyframeRequestGate>>>,
    video_tap: RwLock<Option<VideoTap>>,
}

impl VideoRouter {
    pub fn new() -> Self {
        Self {
            subscriptions: Arc::new(RwLock::new(HashMap::new())),
            keyframe_requests: RwLock::new(HashMap::new()),
            video_tap: RwLock::new(None),
        }
    }

    pub async fn register_video_tap(
        &self,
        sender: mpsc::Sender<VideoPacket>,
        enabled_cameras: HashSet<String>,
    ) {
        *self.video_tap.write().await = Some(VideoTap {
            sender,
            enabled_cameras,
        });
    }

    pub async fn set_video_tap_cameras(&self, enabled_cameras: HashSet<String>) {
        if let Some(tap) = self.video_tap.write().await.as_mut() {
            tap.enabled_cameras = enabled_cameras;
        }
    }

    pub async fn clear_video_tap(&self) {
        *self.video_tap.write().await = None;
    }

    pub async fn register_keyframe_requests(
        &self,
        camera_name: String,
        requests: Arc<KeyframeRequestGate>,
    ) {
        self.keyframe_requests
            .write()
            .await
            .insert(camera_name, requests);
    }

    pub async fn unregister_keyframe_requests(&self, camera_name: &str) {
        self.keyframe_requests.write().await.remove(camera_name);
    }

    pub async fn request_keyframe(&self, client_id: ClientId, camera_name: &str) {
        let subscribed = self
            .subscriptions
            .read()
            .await
            .get(camera_name)
            .is_some_and(|clients| clients.iter().any(|(id, _)| *id == client_id));
        if subscribed && let Some(requests) = self.keyframe_requests.read().await.get(camera_name) {
            requests.request();
        }
    }

    pub async fn update_subscriptions(
        &self,
        client_id: ClientId,
        camera_names: Vec<String>,
        sender: mpsc::Sender<VideoPacket>,
    ) {
        let mut subs = self.subscriptions.write().await;

        // Remove this client from ALL cameras first
        for clients in subs.values_mut() {
            clients.retain(|(id, _)| *id != client_id);
        }

        // Add this client to subscribed cameras
        for camera_name in camera_names {
            subs.entry(camera_name)
                .or_insert_with(Vec::new)
                .push((client_id, sender.clone()));
        }
    }

    pub async fn unsubscribe(&self, client_id: ClientId) {
        let mut subs = self.subscriptions.write().await;
        for clients in subs.values_mut() {
            clients.retain(|(id, _)| *id != client_id);
        }
    }

    pub async fn send_video(&self, packet: VideoPacket) {
        if matches!(packet.encoding, PacketEncoding::H264)
            && let Some(tap) = self.video_tap.read().await.as_ref()
            && tap.enabled_cameras.contains(&packet.camera_name)
            && matches!(
                tap.sender.try_send(packet.clone()),
                Err(mpsc::error::TrySendError::Full(_))
            )
        {
            record_analysis_packet_dropped(&packet.camera_name);
        }

        let subs = self.subscriptions.read().await;

        if let Some(clients) = subs.get(&packet.camera_name) {
            for (_, tx) in clients {
                // try_send to avoid blocking if client is slow
                let _ = tx.try_send(packet.clone());
            }
        }
    }
}

impl Default for VideoRouter {
    fn default() -> Self {
        Self::new()
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use futures::FutureExt;
    use uuid::Uuid;

    #[tokio::test(start_paused = true)]
    async fn viewers_share_camera_notifications_and_lifecycle_is_respected() {
        let router = VideoRouter::new();
        let first = Arc::new(KeyframeRequestGate::new());
        let second = Arc::new(KeyframeRequestGate::new());
        router
            .register_keyframe_requests("front".to_string(), Arc::clone(&first))
            .await;
        router
            .register_keyframe_requests("back".to_string(), Arc::clone(&second))
            .await;
        let a = Uuid::new_v4();
        let b = Uuid::new_v4();
        let (tx, _rx) = mpsc::channel(1);
        router
            .update_subscriptions(a, vec!["front".to_string(), "back".to_string()], tx.clone())
            .await;
        router
            .update_subscriptions(b, vec!["front".to_string()], tx)
            .await;
        for client in [a, b, a, b] {
            router.request_keyframe(client, "front").await;
        }
        assert!(first.wait().now_or_never().is_some());
        assert!(first.wait().now_or_never().is_none());
        assert!(second.wait().now_or_never().is_none());
        router.request_keyframe(b, "back").await;
        assert!(second.wait().now_or_never().is_none());
        router.request_keyframe(a, "back").await;
        assert!(second.wait().now_or_never().is_some());
        first.finish();
        tokio::time::advance(std::time::Duration::from_secs(1)).await;
        router.unsubscribe(a).await;
        router.request_keyframe(a, "front").await;
        assert!(first.wait().now_or_never().is_none());
        router.unregister_keyframe_requests("front").await;
        router.request_keyframe(b, "front").await;
        assert!(first.wait().now_or_never().is_none());
        let replacement = Arc::new(KeyframeRequestGate::new());
        router
            .register_keyframe_requests("front".to_string(), Arc::clone(&replacement))
            .await;
        router.request_keyframe(b, "front").await;
        assert!(replacement.wait().now_or_never().is_some());
        assert!(first.wait().now_or_never().is_none());
    }

    #[tokio::test]
    async fn video_tap_receives_only_enabled_h264_and_never_blocks_when_full() {
        let router = VideoRouter::new();
        let (tap_tx, mut tap_rx) = mpsc::channel(1);
        router
            .register_video_tap(tap_tx, HashSet::from(["front".to_string()]))
            .await;

        let make_pkt = |camera: &str, encoding: PacketEncoding, data: Vec<u8>| VideoPacket {
            camera_name: camera.to_string(),
            encoding,
            data,
            timestamp: 90_000,
            duration: 66_667,
        };

        // Audio packet and non-enabled camera packets are filtered out before hitting the tap.
        router
            .send_video(make_pkt("front", PacketEncoding::PCMU, vec![1, 2, 3]))
            .await;
        router
            .send_video(make_pkt("back", PacketEncoding::H264, vec![0, 0, 1, 0x65]))
            .await;
        assert!(tap_rx.try_recv().is_err());

        // First H.264 for enabled camera fills the 1-slot channel; second drops cleanly without blocking.
        router
            .send_video(make_pkt("front", PacketEncoding::H264, vec![0, 0, 1, 0x65]))
            .await;
        router
            .send_video(make_pkt("front", PacketEncoding::H264, vec![0, 0, 1, 0x41]))
            .await;

        let received = tap_rx.try_recv().expect("first H.264 packet delivered");
        assert_eq!(received.camera_name, "front");
        assert_eq!(received.data, vec![0, 0, 1, 0x65]);
        assert!(tap_rx.try_recv().is_err());

        // Live camera filter update enables "back" and disables "front".
        router
            .set_video_tap_cameras(HashSet::from(["back".to_string()]))
            .await;
        router
            .send_video(make_pkt("front", PacketEncoding::H264, vec![7]))
            .await;
        router
            .send_video(make_pkt("back", PacketEncoding::H264, vec![8]))
            .await;
        let received = tap_rx.try_recv().expect("back H.264 packet delivered");
        assert_eq!(received.camera_name, "back");
        assert_eq!(received.data, vec![8]);

        router.clear_video_tap().await;
        router
            .send_video(make_pkt("back", PacketEncoding::H264, vec![9]))
            .await;
        assert!(tap_rx.try_recv().is_err());
    }
}
