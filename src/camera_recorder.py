from __future__ import annotations

import json
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

import cv2


@dataclass
class CameraConfig:
    """Configuration for a single camera source.

    Attributes:
        name: Human-readable camera name, e.g. "PitCam", "DriverCam".
        source: OpenCV VideoCapture source — an integer index for USB cameras
            (e.g. 0) or a URL string for IP cameras (e.g. "rtsp://...").
        resolution: Desired capture resolution as (width, height).
        fps: Desired capture frame rate.
    """

    name: str
    source: int | str
    resolution: tuple[int, int]
    fps: int


@dataclass
class _CameraState:
    """Internal per-camera runtime state during a recording session."""

    config: CameraConfig
    capture: cv2.VideoCapture
    writer: cv2.VideoWriter
    thread: threading.Thread
    stop_event: threading.Event
    video_path: Path


class CameraRecorder:
    """Records video from cameras, triggered by robot match state.

    Each camera gets its own capture thread to maintain frame rate.
    Recording start/stop is signaled from the main event loop.
    Produces .mp4 video files with .sync.json sidecar files.
    """

    def __init__(self, cameras: list[CameraConfig], output_dir: Path) -> None:
        self._cameras = cameras
        self._output_dir = output_dir
        self._active: list[_CameraState] = []
        self._lock = threading.Lock()
        self._robot_timestamp_us: int = 0
        self._wall_clock_start: datetime | None = None

    def start_recording(self, robot_timestamp_us: int) -> None:
        """Begin recording all cameras. Called on robot enable.

        Args:
            robot_timestamp_us: NT4 server time at recording start (microseconds).
                Used to create the sync offset between video and log data.
        """
        with self._lock:
            if self._active:
                print("[CameraRecorder] WARNING: start_recording called while already recording")
                return

            self._output_dir.mkdir(parents=True, exist_ok=True)

            now = datetime.now(tz=timezone.utc)
            self._wall_clock_start = now
            self._robot_timestamp_us = robot_timestamp_us
            timestamp_str = now.strftime("%Y%m%d_%H%M%S")

            for cam in self._cameras:
                state = self._open_camera(cam, timestamp_str)
                if state is not None:
                    self._active.append(state)

            if not self._active:
                print("[CameraRecorder] WARNING: No cameras could be opened")

    def stop_recording(self) -> None:
        """Stop recording all cameras. Called on robot disable (after delay).

        Releases all VideoCapture/VideoWriter objects.
        Writes .sync.json sidecar files.
        """
        with self._lock:
            if not self._active:
                return

            # Signal all capture threads to stop
            for state in self._active:
                state.stop_event.set()

            # Wait for all threads to finish
            for state in self._active:
                state.thread.join(timeout=5.0)
                if state.thread.is_alive():
                    print(
                        f"[CameraRecorder] WARNING: Capture thread for "
                        f"'{state.config.name}' did not exit cleanly"
                    )

            # Release resources and write sidecar files
            for state in self._active:
                state.writer.release()
                state.capture.release()
                self._write_sync_file(state)

            self._active.clear()

    @property
    def is_recording(self) -> bool:
        """Whether any cameras are currently recording."""
        with self._lock:
            return len(self._active) > 0

    def _open_camera(self, cam: CameraConfig, timestamp_str: str) -> _CameraState | None:
        """Open a camera for capture and create its VideoWriter.

        Returns a _CameraState if successful, or None if the camera could not
        be opened.
        """
        capture = cv2.VideoCapture(cam.source)
        if not capture.isOpened():
            print(
                f"[CameraRecorder] WARNING: Failed to open camera "
                f"'{cam.name}' (source={cam.source})"
            )
            capture.release()
            return None

        # Apply requested resolution
        width, height = cam.resolution
        capture.set(cv2.CAP_PROP_FRAME_WIDTH, width)
        capture.set(cv2.CAP_PROP_FRAME_HEIGHT, height)
        capture.set(cv2.CAP_PROP_FPS, cam.fps)

        filename = f"{cam.name}_{timestamp_str}.mp4"
        video_path = self._output_dir / filename

        fourcc = cv2.VideoWriter_fourcc(*"mp4v")
        writer = cv2.VideoWriter(str(video_path), fourcc, cam.fps, (width, height))
        if not writer.isOpened():
            print(
                f"[CameraRecorder] WARNING: Failed to create VideoWriter for "
                f"'{cam.name}' at {video_path}"
            )
            capture.release()
            writer.release()
            return None

        stop_event = threading.Event()
        thread = threading.Thread(
            target=self._capture_loop,
            args=(capture, writer, stop_event, cam),
            name=f"CameraCapture-{cam.name}",
            daemon=True,
        )
        thread.start()

        print(f"[CameraRecorder] Recording '{cam.name}' -> {video_path}")

        return _CameraState(
            config=cam,
            capture=capture,
            writer=writer,
            thread=thread,
            stop_event=stop_event,
            video_path=video_path,
        )

    @staticmethod
    def _capture_loop(
        capture: cv2.VideoCapture,
        writer: cv2.VideoWriter,
        stop_event: threading.Event,
        cam: CameraConfig,
    ) -> None:
        """Capture frames in a tight loop until stop_event is set.

        Runs in a dedicated daemon thread per camera.
        """
        if cam.fps <= 0:
            return
        frame_interval = 1.0 / cam.fps

        while not stop_event.is_set():
            loop_start = time.monotonic()

            ret, frame = capture.read()
            if not ret:
                if not stop_event.is_set():
                    print(
                        f"[CameraRecorder] WARNING: Frame read failed for "
                        f"'{cam.name}', retrying..."
                    )
                    # Brief pause before retry to avoid busy-spinning on a
                    # broken camera
                    stop_event.wait(timeout=0.1)
                continue

            writer.write(frame)

            # Pace the loop to approximate the target frame rate, accounting
            # for time already spent capturing and writing.
            elapsed = time.monotonic() - loop_start
            sleep_time = frame_interval - elapsed
            if sleep_time > 0:
                stop_event.wait(timeout=sleep_time)

    def _write_sync_file(self, state: _CameraState) -> None:
        """Write the .sync.json sidecar file for a completed recording.

        Must be called while self._lock is held (from stop_recording).
        """
        sync_path = state.video_path.parent / (state.video_path.name + ".sync.json")
        width, height = state.config.resolution

        # These are safe to read because the caller holds self._lock.
        robot_ts = self._robot_timestamp_us
        wall_start = self._wall_clock_start

        sync_data = {
            "camera": state.config.name,
            "video_file": state.video_path.name,
            "fps": state.config.fps,
            "robot_timestamp_us": robot_ts,
            "wall_clock_start": (
                wall_start.isoformat() if wall_start else None
            ),
            "resolution": [width, height],
        }

        try:
            with open(sync_path, "w") as f:
                json.dump(sync_data, f, indent=2)
                f.write("\n")
            print(f"[CameraRecorder] Wrote sync file: {sync_path}")
        except OSError as e:
            print(f"[CameraRecorder] WARNING: Failed to write sync file {sync_path}: {e}")
