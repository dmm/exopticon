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

import { provideHttpClient } from "@angular/common/http";
import {
  HttpTestingController,
  provideHttpClientTesting,
} from "@angular/common/http/testing";
import { TestBed } from "@angular/core/testing";
import { EventService } from "./event.service";

describe("EventService", () => {
  let service: EventService;
  let httpMock: HttpTestingController;

  beforeEach(() => {
    TestBed.configureTestingModule({
      providers: [provideHttpClient(), provideHttpClientTesting()],
    });
    service = TestBed.inject(EventService);
    httpMock = TestBed.inject(HttpTestingController);
  });

  afterEach(() => {
    httpMock.verify();
  });

  it("queries /v1/tracks with ISO timestamps and optional camera filter", () => {
    const begin = new Date("2026-12-27T00:00:00.000Z");
    const end = new Date("2026-12-28T00:00:00.000Z");

    service.getTracks(begin, end, "front").subscribe((tracks) => {
      expect(tracks).toEqual([]);
    });

    const req = httpMock.expectOne(
      (r) =>
        r.url === "/v1/tracks" &&
        r.params.get("begin_time") === begin.toISOString() &&
        r.params.get("end_time") === end.toISOString() &&
        r.params.get("camera_name") === "front",
    );
    expect(req.request.method).toBe("GET");
    req.flush([]);
  });

  it("builds snapshot URLs", () => {
    expect(service.snapshotUrl(42)).toBe("/v1/tracks/42/snapshot");
  });
});
