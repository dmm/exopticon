import { ComponentFixture, TestBed } from "@angular/core/testing";
import {
  ActivatedRoute,
  convertToParamMap,
  provideRouter,
} from "@angular/router";
import { of } from "rxjs";
import { CameraService } from "../camera.service";
import { EventService, ObjectTrackSummary } from "../event.service";
import { EventListComponent } from "./event-list.component";

describe("EventListComponent", () => {
  let component: EventListComponent;
  let fixture: ComponentFixture<EventListComponent>;
  let eventService: jasmine.SpyObj<EventService>;
  let cameraService: jasmine.SpyObj<CameraService>;

  const sampleTrack: ObjectTrackSummary = {
    id: 7,
    cameraName: "front",
    label: "person",
    state: "Closed",
    startTime: "2026-12-27T14:30:00.000Z",
    confirmedTime: "2026-12-27T14:30:00.400Z",
    endTime: "2026-12-27T14:30:05.000Z",
    detectionCount: 12,
    maxConfidence: 0.91,
    meanConfidence: 0.84,
    bestFrameTime: "2026-12-27T14:30:02.000Z",
    bestBbox: { x1: 10, y1: 20, x2: 110, y2: 220 },
    hasSnapshot: true,
  };

  beforeEach(async () => {
    eventService = jasmine.createSpyObj("EventService", [
      "getTracks",
      "snapshotUrl",
    ]);
    eventService.getTracks.and.returnValue(of([sampleTrack]));
    eventService.snapshotUrl.and.callFake((id) => `/v1/tracks/${id}/snapshot`);

    cameraService = jasmine.createSpyObj("CameraService", ["getCameras"]);
    cameraService.getCameras.and.returnValue(
      of([
        {
          metadata: { name: "front", displayName: "Front Door" },
          spec: {
            storageGroupName: "primary",
            streamSource: {
              type: "staticRtsp",
              url: "rtsp://example/front",
            },
            ptz: null,
            enabled: true,
            analysisEnabled: true,
          },
          status: { phase: "running" },
        },
      ]),
    );

    await TestBed.configureTestingModule({
      imports: [EventListComponent],
      providers: [
        provideRouter([]),
        {
          provide: ActivatedRoute,
          useValue: { queryParamMap: of(convertToParamMap({})) },
        },
        { provide: EventService, useValue: eventService },
        { provide: CameraService, useValue: cameraService },
      ],
    }).compileComponents();

    fixture = TestBed.createComponent(EventListComponent);
    component = fixture.componentInstance;
    fixture.detectChanges();
  });

  it("loads tracks for the selected day and renders preview cards linking to playback", () => {
    expect(component.tracks.length).toBe(1);
    expect(eventService.getTracks).toHaveBeenCalled();
    const img = fixture.nativeElement.querySelector(
      "img",
    ) as HTMLImageElement | null;
    expect(img?.getAttribute("src")).toBe("/v1/tracks/7/snapshot");
    const link = fixture.nativeElement.querySelector(
      "a.event",
    ) as HTMLAnchorElement | null;
    expect(link?.getAttribute("href")).toContain("/playback/front");
    expect(link?.getAttribute("href")).toContain("time=");
  });
});
