/*
 * Exopticon - A free video surveillance system.
 * Copyright (C) 2021-2026 David Matthew Mattli <dmm@mattli.us>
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

import { DatePipe } from "@angular/common";
import {
  ChangeDetectionStrategy,
  ChangeDetectorRef,
  Component,
  OnDestroy,
  OnInit,
} from "@angular/core";
import { FormsModule } from "@angular/forms";
import { ActivatedRoute, Router, RouterLink } from "@angular/router";
import { Subscription } from "rxjs";
import { Camera } from "../camera";
import { CameraService } from "../camera.service";
import { EventService, ObjectTrackSummary } from "../event.service";

@Component({
  selector: "app-event-list",
  templateUrl: "./event-list.component.html",
  styleUrls: ["./event-list.component.css"],
  changeDetection: ChangeDetectionStrategy.OnPush,
  imports: [DatePipe, FormsModule, RouterLink],
})
export class EventListComponent implements OnInit, OnDestroy {
  loading = true;
  error = false;
  offset = 0;
  selectedCamera = "";
  selectedDay = new Date();
  tracks: ObjectTrackSummary[] = [];
  cameras: Camera[] = [];
  private cameraNames = new Map<string, string>();
  private routeSubscription?: Subscription;
  private camerasSubscription?: Subscription;
  private tracksRequest?: Subscription;

  constructor(
    private route: ActivatedRoute,
    private router: Router,
    private eventService: EventService,
    private cameraService: CameraService,
    private changeDetector: ChangeDetectorRef,
  ) {}

  ngOnInit(): void {
    this.camerasSubscription = this.cameraService.getCameras().subscribe({
      next: (cameras) => {
        this.cameras = cameras;
        this.cameraNames = new Map(
          cameras.map((c) => [c.metadata.name, c.metadata.displayName]),
        );
        this.changeDetector.markForCheck();
      },
      error: () => {
        // Camera display names fall back to raw camera_name if camera list fails.
      },
    });

    this.routeSubscription = this.route.queryParamMap.subscribe((params) => {
      const rawOffset = Number.parseInt(params.get("offset") ?? "0", 10);
      this.offset =
        Number.isFinite(rawOffset) && rawOffset >= 0 ? rawOffset : 0;
      this.selectedCamera = params.get("camera") ?? "";
      this.refreshTracks();
    });
  }

  ngOnDestroy(): void {
    this.routeSubscription?.unsubscribe();
    this.camerasSubscription?.unsubscribe();
    this.tracksRequest?.unsubscribe();
  }

  refreshTracks(): void {
    this.tracksRequest?.unsubscribe();
    this.loading = true;
    this.error = false;
    this.selectedDay = this.computeSelectedDay(this.offset);
    const begin = new Date(
      this.selectedDay.getFullYear(),
      this.selectedDay.getMonth(),
      this.selectedDay.getDate(),
      0,
      0,
      0,
      0,
    );
    const end = new Date(
      this.selectedDay.getFullYear(),
      this.selectedDay.getMonth(),
      this.selectedDay.getDate() + 1,
      0,
      0,
      0,
      0,
    );
    this.changeDetector.markForCheck();

    this.tracksRequest = this.eventService
      .getTracks(begin, end, this.selectedCamera || undefined)
      .subscribe({
        next: (tracks) => {
          this.tracks = tracks;
          this.loading = false;
          this.changeDetector.markForCheck();
        },
        error: () => {
          this.tracks = [];
          this.loading = false;
          this.error = true;
          this.changeDetector.markForCheck();
        },
      });
  }

  addDuration(delta: number): void {
    const nextOffset = Math.max(0, this.offset + delta);
    if (nextOffset === this.offset) {
      return;
    }
    this.updateQueryParams(nextOffset, this.selectedCamera);
  }

  resetDuration(): void {
    this.updateQueryParams(0, this.selectedCamera);
  }

  onCameraFilterChange(cameraName: string): void {
    this.updateQueryParams(this.offset, cameraName);
  }

  cameraDisplayName(cameraName: string): string {
    return this.cameraNames.get(cameraName) ?? cameraName;
  }

  durationSeconds(track: ObjectTrackSummary): string {
    const ms = Math.max(
      0,
      Date.parse(track.endTime) - Date.parse(track.startTime),
    );
    return `${(ms / 1000).toFixed(1)}s`;
  }

  confidencePercent(track: ObjectTrackSummary): string {
    return `${Math.round(track.maxConfidence * 100)}%`;
  }

  snapshotUrl(track: ObjectTrackSummary): string {
    return this.eventService.snapshotUrl(track.id);
  }

  private computeSelectedDay(offsetDays: number): Date {
    const day = new Date();
    day.setHours(0, 0, 0, 0);
    day.setDate(day.getDate() - offsetDays);
    return day;
  }

  private updateQueryParams(offset: number, camera: string): void {
    this.router.navigate([], {
      relativeTo: this.route,
      queryParams: {
        offset: offset > 0 ? offset : null,
        camera: camera || null,
      },
      queryParamsHandling: "merge",
    });
  }
}
