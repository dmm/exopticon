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

import { HttpClient, HttpParams } from "@angular/common/http";
import { Injectable } from "@angular/core";
import { Observable } from "rxjs";

export interface TrackBoundingBox {
  x1: number;
  y1: number;
  x2: number;
  y2: number;
}

export interface ObjectTrackSummary {
  id: number;
  cameraName: string;
  label: string;
  state: "Confirmed" | "Closed";
  startTime: string;
  confirmedTime: string;
  endTime: string;
  detectionCount: number;
  maxConfidence: number;
  meanConfidence: number;
  bestFrameTime: string;
  bestBbox: TrackBoundingBox;
  hasSnapshot: boolean;
}

@Injectable({
  providedIn: "root",
})
export class EventService {
  constructor(private http: HttpClient) {}

  getTracks(
    beginTime: Date,
    endTime: Date,
    cameraName?: string,
  ): Observable<ObjectTrackSummary[]> {
    let params = new HttpParams()
      .set("begin_time", beginTime.toISOString())
      .set("end_time", endTime.toISOString());
    if (cameraName) {
      params = params.set("camera_name", cameraName);
    }
    return this.http.get<ObjectTrackSummary[]>("/v1/tracks", { params });
  }

  snapshotUrl(trackId: number): string {
    return `/v1/tracks/${trackId}/snapshot`;
  }
}
