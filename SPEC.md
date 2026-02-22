# SuperLogger Feature Specification

## Context

The three workspace projects — **AdvantageScope** (TypeScript/Electron telemetry viewer), **logDownloader** (Python log retrieval), and **2026-Robot_superlogger** (C++ FRC robot code) — currently operate independently. The robot's logging/publishing is controlled by compile-time constants (`feature_flags.h`), requiring redeployment to change what data is captured. Log files must be manually opened in AdvantageScope. There is no unified workflow for configuring telemetry, downloading logs, and viewing them.

This spec defines a **SuperLogger** system that:
- Enables runtime configuration of all robot telemetry over the network from AdvantageScope
- Provides integrated log browsing with automatic download visibility
- Records camera streams from the logDownloader PC, synchronized with match data
- Establishes logDownloader as a **hub/proxy** so multiple clients can view data without any direct robot traffic

---

## Architecture Overview

```
  Client AdvantageScope(s)            logDownloader Hub PC            roboRIO (C++)
  ┌─────────────────────┐          ┌─────────────────────┐        ┌──────────────────┐
  │ SuperLogger Tab     │  NT4     │  NT4 Proxy Server   │  NT4   │  Logger singleton │
  │ LogBrowser Tab      │◄═══════►│  (port 5811)        │◄═════►│  ├ RegisterGroup() │
  │ Video Tab           │          │                     │        │  ├ Publish(group)  │
  │                     │  HTTP    │  HTTP File Server   │  SFTP  │  └ UpdateFromNT()  │
  │ (connect to hub IP) │◄═══════►│  (port 5812)        │◄═════►│                    │
  └─────────────────────┘          │                     │        │  Profiler           │
                                   │  Camera Recorder    │        │  ├ runtime toggle   │
  ┌─────────────────────┐          │  ├ OpenCV capture   │        │  └ per-section      │
  │ Primary AS instance │  NT4     │  ├ match-triggered  │        └──────────────────┘
  │ (on hub PC itself)  │◄═══════►│  └ synced timestamps│
  │ - direct robot conn │  local   │                     │
  │   OR via proxy      │          │  Log Downloader     │
  └─────────────────────┘          │  ├ SFTP download    │
                                   │  ├ NT4 monitor      │
                                   │  └ writes ./logs/   │
                                   └─────────────────────┘

  DATA FLOW:
  ═══════════════════════════════════════════════════════════
  Robot → Hub PC:   NT4 topics (subscribed by proxy client)
                    .wpilog files (SFTP after each match)
  Hub PC → Clients: NT4 topics (re-published by proxy server)
                    .wpilog + .mp4 files (HTTP file server)
                    Camera streams NOT proxied live (too much
                    bandwidth); only recorded files served
  Hub PC locally:   Camera capture → .mp4 + .sync.json
  ═══════════════════════════════════════════════════════════
```

---

## 1. Robot-Side: Runtime Publish Groups (C++)

### 1.1 Problem

Current `Publish<publish::kVision>(key, value)` uses `if constexpr` for zero-cost disabled paths but requires recompilation to change modes. The user needs runtime control while preserving near-zero overhead when disabled.

### 1.2 New `PublishGroup` Struct

**New file: `src/main/include/utils/PublishGroup.h`**

```cpp
struct PublishGroup {
  std::string name;
  std::atomic<uint8_t> mode;       // runtime mode (relaxed atomic)
  PublishMode compileDefault;      // compile-time floor

  [[nodiscard]] inline PublishMode GetEffectiveMode() const {
    if (compileDefault == PublishMode::kDisabled)
      return PublishMode::kDisabled;  // compile-time kill switch preserved
    return static_cast<PublishMode>(mode.load(std::memory_order_relaxed));
  }
};
```

**Performance when disabled:** `atomic load` (1 cycle) + `compare+branch` (1-2 cycles) = **2-4 cycles per call**. For 200 calls/loop: ~0.5 microseconds — 0.003% of the 20ms budget.

### 1.3 Logger API Changes

**Modified file: `src/main/include/utils/Logger.h`**

Add alongside existing interface:

```cpp
// Group registration (called during init)
PublishGroup& RegisterGroup(std::string_view name, PublishMode defaultMode);

// New runtime API (hot path — group ref cached by caller)
void Publish(const PublishGroup& group, std::string_view key, double value);
void Publish(const PublishGroup& group, std::string_view key, int64_t value);
void Publish(const PublishGroup& group, std::string_view key, bool value);
void Publish(const PublishGroup& group, std::string_view key, std::string_view value);
void PublishPose2d(const PublishGroup& group, std::string_view key, const frc::Pose2d& pose);

// Existing template API becomes a forwarding shim:
template <PublishMode CompileDefault>
void Publish(std::string_view key, double value) {
  if constexpr (CompileDefault == PublishMode::kDisabled) return; // compile kill switch
  Publish(GetDefaultGroup(CompileDefault), key, value);
}

// NT configuration interface
void InitializeSuperLoggerConfig();  // call in Robot() constructor
void UpdateConfigFromNT();           // call in RobotPeriodic()
```

The existing template API continues working unchanged — **no subsystem files need modification in Phase 1**.

### 1.4 NT Configuration Protocol

**Robot publishes (discovery):**
- `/SuperLogger/Groups` — `string[]` — all registered group names
- `/SuperLogger/GroupDefaults` — `string[]` — `"GroupName:ModeInt"` pairs
- `/SuperLogger/GroupTopics/{GroupName}` — `string[]` — topic prefixes for this group

**Robot subscribes to (configuration from AS):**
- `/SuperLogger/Config/{GroupName}` — `int` — 0=disabled, 1=logOnly, 2=ntOnly, 3=logAndNT

`UpdateConfigFromNT()` polls subscribers once per loop and updates atomic modes. If no config topic exists for a group, the compile-time default applies.

### 1.5 Profiler Runtime Configuration

**Modified file: `src/main/include/utils/Profiler.h`**

- Replace `constexpr bool kProfilingEnabled` with `std::atomic<bool> m_runtimeEnabled{false}`
- Keep a `constexpr bool kProfilingCompileEnabled = true` as compile-time floor
- Subscribe to `/SuperLogger/Profile/Enabled` (global toggle) and `/SuperLogger/Profile/Config/{Section}` (per-section)
- Publish `/SuperLogger/Profile/Sections` — `string[]` — registered section names

`ScopedProfile` checks the atomic bool at construction instead of `if constexpr`.

### 1.6 Feature Flags Migration

**Modified file: `src/main/include/constants/feature_flags.h`**

Existing `namespace publish` constexpr values become **compile-time defaults that seed runtime groups**:
- When `kNukeAllTelemetry = true` → compileDefault = `kDisabled` → runtime cannot override (kill switch preserved)
- When `kMinimalTelemetry = true` → compileDefault = `kLogOnly` → runtime can upgrade to `kLogAndNT` or downgrade to `kDisabled`
- When both false → compileDefault = `kLogAndNT` → full runtime flexibility

### 1.7 Robot File Changes

| File | Change |
|------|--------|
| `src/main/include/utils/PublishGroup.h` | **NEW** — PublishGroup struct |
| `src/main/include/utils/Logger.h` | **MODIFY** — Add group registry, runtime Publish(), NT config |
| `src/main/cpp/utils/Logger.cpp` | **MODIFY** — Implement group registration, NT config polling |
| `src/main/include/utils/Profiler.h` | **MODIFY** — Runtime atomic toggle, NT config |
| `src/main/include/constants/feature_flags.h` | **MODIFY** — Document as compile-time floors |
| `src/main/cpp/Robot.cpp` | **MODIFY** — Call InitializeSuperLoggerConfig() and UpdateConfigFromNT() |
| `src/main/include/RobotContainer.h` | **MODIFY** — RegisterGroup() calls for each group |

---

## 2. AdvantageScope: SuperLogger Tab

### 2.1 New Tab Type

**Modified file: `src/shared/TabType.ts`**

Add `SuperLogger` and `LogBrowser` to the `TabType` enum, plus entries in `getDefaultTabTitle()`, `getTabIcon()`, etc.

### 2.2 SuperLogger Controller

**New file: `src/hub/controllers/SuperLoggerController.ts`**

Reads from live NT4 data:
- Discovers groups from `/SuperLogger/Groups`
- Reads current modes from `/SuperLogger/Config/{Group}`
- Reads profiling sections and live timing data from `/Profiling/`

Writes configuration changes via a `SuperLoggerPublisher`:
- `setGroupMode(groupName, mode)` → publishes to `/SuperLogger/Config/{Group}`
- `setProfilingEnabled(enabled)` → publishes to `/SuperLogger/Profile/Enabled`
- `setSectionEnabled(section, enabled)` → publishes to `/SuperLogger/Profile/Config/{Section}`

Manages layout presets (persisted in tab state):
- Each preset has a `name`, `topicPrefixes: string[]`, and `mode: number`
- "Apply" sets all groups whose topics match the preset's prefixes

### 2.3 SuperLogger Renderer

**New file: `src/shared/renderers/SuperLoggerRenderer.ts`**

```
┌──────────────────────────────────────────────────────┐
│  SUPERLOGGER CONFIGURATION                           │
├──────────────────────────────────────────────────────┤
│  Connection: ● Connected to 10.17.56.2               │
│                                                       │
│  PUBLISH GROUPS                                       │
│  ┌────────────────┬──────────────┬──────────────┐    │
│  │ Group          │ Mode         │ Default      │    │
│  ├────────────────┼──────────────┼──────────────┤    │
│  │ Default        │ [Log+NT   ▼] │ LogAndNT     │    │
│  │ Vision         │ [Log Only ▼] │ LogOnly      │    │
│  │ SystemMonitor  │ [Log Only ▼] │ LogOnly      │    │
│  │ SOTM           │ [NT Only  ▼] │ NTOnly       │    │
│  └────────────────┴──────────────┴──────────────┘    │
│  [All: Disabled] [All: Log] [All: NT] [All: Both]   │
│  [Reset to Defaults]                                  │
│                                                       │
│  LAYOUT PRESETS                                       │
│  ┌──────────────────────────────────────────────┐    │
│  │ Match Diagnostics    [Apply: Log+NT] [Edit]  │    │
│  │ Practice Debug       [Apply: NT]     [Edit]  │    │
│  │ [+ New Preset]                               │    │
│  └──────────────────────────────────────────────┘    │
│                                                       │
│  PROFILING                    Global: [●] Enabled     │
│  ┌────────────────┬───────┬───────┬───────┬───────┐  │
│  │ Section        │ Last  │ Avg   │ Max   │ Count │  │
│  ├────────────────┼───────┼───────┼───────┼───────┤  │
│  │ RobotPeriodic  │ 18.2  │ 12.4  │ 22.1  │ 5432  │  │
│  │ CommandSched.  │  8.3  │  7.1  │ 14.2  │ 5432  │  │
│  │ Vision         │  4.1  │  3.8  │  8.9  │ 5432  │  │
│  └────────────────┴───────┴───────┴───────┴───────┘  │
│                                                       │
│  DOWNLOAD STATUS: Idle (12 files downloaded today)    │
└──────────────────────────────────────────────────────┘
```

### 2.4 SuperLoggerPublisher

**New file: `src/hub/dataSources/nt4/SuperLoggerPublisher.ts`**

Wraps `NT4_Client` to publish configuration topics. Separate from NT4Tuner because:
- Publishes integer types (tuner only handles number/boolean for field values)
- Manages the `/SuperLogger/Config/` namespace specifically
- Re-publishes all config on reconnection via `onConnected` callback

---

## 3. AdvantageScope: LogBrowser Tab

### 3.1 LogBrowser Controller

**New file: `src/hub/controllers/LogBrowserController.ts`**

- Configurable `watchDirectory` (defaults to logDownloader's output dir, configurable in preferences)
- Requests file listing from main process via IPC (`log-browser-scan` message)
- Groups files by day, extracting date from WPILib filename pattern `FRC_YYYYMMDD_HHMMSS.wpilog` or file mtime
- Opens selected files via existing `open-files` IPC message
- Auto-refreshes via file system watcher in main process

### 3.2 LogBrowser Renderer

**New file: `src/shared/renderers/LogBrowserRenderer.ts`**

Supports both **local mode** (watches a directory) and **remote mode** (fetches file list from hub's HTTP server at `http://<hub-ip>:5812/files`). In remote mode, clicking "Open" downloads the file to a temp directory first.

Files are grouped by day, and within each day, log files are grouped with their associated camera recordings using timestamp matching:

```
┌──────────────────────────────────────────────────────┐
│  LOG BROWSER                                          │
├──────────────────────────────────────────────────────┤
│  Source: (●) Local  ( ) Remote                        │
│  Directory: [/home/user/logs         ] [Browse]       │
│  Hub URL:   [http://10.17.56.50:5812 ] (grayed out)  │
│  [Refresh] [Open Folder]                              │
│                                                       │
│  ▼ 2026-02-22 (Saturday) — 3 matches                 │
│    ▼ Match @ 14:30:25                                 │
│      ├─ FRC_20260222_143025.wpilog  (12.4 MB) [Open] │
│      ├─ DriverCam_20260222_143025.mp4  (45 MB) [▶]   │
│      └─ PitCam_20260222_143025.mp4  (38 MB)    [▶]   │
│    ▼ Match @ 12:15:30                                 │
│      └─ FRC_20260222_121530.wpilog  (8.7 MB)  [Open] │
│    ▼ Match @ 10:02:15                                 │
│      ├─ FRC_20260222_100215.wpilog  (15.2 MB) [Open] │
│      └─ DriverCam_20260222_100215.mp4  (52 MB) [▶]   │
│                                                       │
│  ▶ 2026-02-21 (Friday) — 5 matches                   │
│  ▶ 2026-02-20 (Thursday) — 8 matches                 │
└──────────────────────────────────────────────────────┘
```

Clicking [▶] on a video file opens a Video tab with the sync offset pre-applied from the `.sync.json` sidecar, providing zero-configuration timestamp alignment.

### 3.3 Main Process Handlers

**Modified file: `src/main/electron/main.ts`**

Add IPC message handlers:
- `log-browser-scan` — scan directory, return file list with name/path/size/mtime
- `log-browser-watch` — set up `fs.watch` on directory, send `log-browser-changed` on changes
- Files opened via existing `open-files` pathway (reuse current log-opening infrastructure)

### 3.4 Preferences Extension

**Modified file: `src/shared/Preferences.ts`**

Add `logBrowserDirectory: string` — default download directory for the LogBrowser tab.

### 3.5 AdvantageScope File Changes

| File | Change |
|------|--------|
| `src/shared/TabType.ts` | **MODIFY** — Add SuperLogger, LogBrowser |
| `src/shared/Preferences.ts` | **MODIFY** — Add logBrowserDirectory, hubUrl |
| `src/hub/controllers/SuperLoggerController.ts` | **NEW** |
| `src/hub/controllers/LogBrowserController.ts` | **NEW** — Local + remote mode, match grouping with video |
| `src/shared/renderers/SuperLoggerRenderer.ts` | **NEW** |
| `src/shared/renderers/LogBrowserRenderer.ts` | **NEW** — Day/match tree with video associations |
| `src/hub/dataSources/nt4/SuperLoggerPublisher.ts` | **NEW** |
| `src/hub/dataSources/nt4/NT4Source.ts` | **MODIFY** — Expose client for SuperLoggerPublisher |
| `src/hub/controllers/VideoController.ts` | **MODIFY** — Accept external sync offset from LogBrowser |
| `src/hub/Tabs.ts` | **MODIFY** — Wire SuperLogger and LogBrowser into addTab() |
| `src/hub/hub.ts` | **MODIFY** — Handle log-browser IPC messages, store SuperLoggerPublisher |
| `src/main/electron/main.ts` | **MODIFY** — Add log-browser-scan/watch handlers, HTTP fetch for remote mode, add new tabs to menu |
| `www/hub.html` | **MODIFY** — Add DOM templates for new tabs |

---

## 4. logDownloader: Hub Services

logDownloader evolves from a simple download tool into a **hub server** that is the single point of contact between the robot and all client machines.

### 4.1 NT4 Proxy Server

**New file: `src/nt4_proxy.py`**

logDownloader runs a second `NetworkTableInstance` configured as a **server** (port 5811, avoiding collision with a robot on the same machine in sim). The proxy:

1. **Client-side** (existing `nt_monitor.py` instance): Subscribes to all robot topics with prefix `""` (everything)
2. **Server-side** (new instance): Re-publishes every topic received from the robot
3. **Bidirectional config forwarding**: When a client AS publishes `/SuperLogger/Config/{Group}`, the proxy forwards it to the robot

```python
class NT4Proxy:
    def __init__(self, robot_address: str, server_port: int = 5811):
        # Client instance — connects to robot
        self._robot_inst = ntcore.NetworkTableInstance.create()
        self._robot_inst.startClient4("SuperLogger-proxy")
        self._robot_inst.setServer(robot_address, ntcore.NetworkTableInstance.kDefaultPort4)

        # Server instance — accepts client connections
        self._server_inst = ntcore.NetworkTableInstance.create()
        self._server_inst.startServer(listen_address="", port3=0, port4=server_port)

        # Topic mirroring
        self._robot_sub = self._robot_inst.getMultiSubscriber(["/"])  # subscribe to everything
        self._mirrored_pubs: dict[str, ntcore.GenericPublisher] = {}

    def poll(self):
        """Called periodically (e.g., every 20ms). Mirrors robot topics to server."""
        for event in self._robot_sub.readQueue():
            topic_name = event.data.topic.getName()
            if topic_name not in self._mirrored_pubs:
                # Create matching publisher on server instance
                server_topic = self._server_inst.getTopic(topic_name)
                self._mirrored_pubs[topic_name] = server_topic.genericPublish(
                    event.data.topic.getTypeString()
                )
            self._mirrored_pubs[topic_name].setRaw(event.data.value.getRaw())
```

**Why port 5811?** Port 5810 is the NT4 default. Using 5811 avoids conflicts when running simulation on the same machine as the hub. Client AdvantageScope instances configure `robotAddress` to point at the hub PC's IP with port 5811.

**SuperLogger config forwarding:** The proxy subscribes to `/SuperLogger/Config/` on the server instance (client-published values) and re-publishes them to the robot instance. This means clients configure the robot transparently through the proxy.

### 4.2 HTTP File Server

**New file: `src/file_server.py`**

A lightweight HTTP server serves the log download directory so remote AdvantageScope clients can browse and open files without network shares.

```python
class LogFileServer:
    """Serves log files over HTTP for remote AdvantageScope LogBrowser tabs."""

    def __init__(self, directory: Path, port: int = 5812):
        self._directory = directory
        self._port = port

    def start(self):
        """Start HTTP server in a daemon thread."""
        # GET /files  → JSON file listing [{name, size, mtime}, ...]
        # GET /file/{name} → file download (streaming)
        # GET /status → server status + connected client count
```

AdvantageScope's LogBrowser tab gains a **remote mode**: instead of watching a local directory, it can point at `http://<hub-ip>:5812/files` and fetch the file list over HTTP. When a user clicks "Open", the file is downloaded to a temp directory and opened.

### 4.3 Camera Stream Recording

**New file: `src/camera_recorder.py`**

Records video from one or more USB/IP cameras connected to the logDownloader PC, triggered by robot match state.

```python
@dataclass
class CameraConfig:
    name: str                    # e.g., "PitCam", "DriverCam"
    source: int | str            # OpenCV source: 0 (USB index) or "rtsp://..." URL
    resolution: tuple[int, int]  # e.g., (1920, 1080)
    fps: int                     # e.g., 30

class CameraRecorder:
    def __init__(self, cameras: list[CameraConfig], output_dir: Path):
        self._cameras = cameras
        self._output_dir = output_dir
        self._captures: dict[str, cv2.VideoCapture] = {}
        self._writers: dict[str, cv2.VideoWriter] = {}
        self._recording = False
        self._sync_data: dict[str, dict] = {}

    def start_recording(self, robot_timestamp_us: int):
        """Begin recording all cameras. Called on robot enable."""
        timestamp_str = datetime.now().strftime("%Y%m%d_%H%M%S")
        for cam in self._cameras:
            filename = f"{cam.name}_{timestamp_str}.mp4"
            filepath = self._output_dir / filename
            cap = cv2.VideoCapture(cam.source)
            cap.set(cv2.CAP_PROP_FRAME_WIDTH, cam.resolution[0])
            cap.set(cv2.CAP_PROP_FRAME_HEIGHT, cam.resolution[1])
            fourcc = cv2.VideoWriter.fourcc(*'mp4v')
            writer = cv2.VideoWriter(str(filepath), fourcc, cam.fps, cam.resolution)
            self._captures[cam.name] = cap
            self._writers[cam.name] = writer

            # Sync data: maps video time to robot time
            self._sync_data[cam.name] = {
                "camera": cam.name,
                "video_file": filename,
                "fps": cam.fps,
                "robot_timestamp_us": robot_timestamp_us,  # NT4 server time at recording start
                "wall_clock_start": datetime.now(timezone.utc).isoformat(),
                "resolution": list(cam.resolution)
            }
        self._recording = True

    def capture_frames(self):
        """Called in a tight loop (separate thread per camera).
        Each camera runs its own capture thread to avoid frame drops."""
        for cam_name, cap in self._captures.items():
            ret, frame = cap.read()
            if ret:
                self._writers[cam_name].write(frame)

    def stop_recording(self):
        """Stop recording all cameras. Called on robot disable (after delay)."""
        self._recording = False
        for cam_name in list(self._writers.keys()):
            self._writers[cam_name].release()
            self._captures[cam_name].release()
            # Write sync sidecar file
            sync_path = self._output_dir / f"{self._sync_data[cam_name]['video_file']}.sync.json"
            with open(sync_path, 'w') as f:
                json.dump(self._sync_data[cam_name], f, indent=2)
        self._writers.clear()
        self._captures.clear()
        self._sync_data.clear()
```

**Sync sidecar file format** (`CamName_YYYYMMDD_HHMMSS.mp4.sync.json`):
```json
{
  "camera": "DriverCam",
  "video_file": "DriverCam_20260222_143025.mp4",
  "fps": 30,
  "robot_timestamp_us": 1234567890,
  "wall_clock_start": "2026-02-22T14:30:25.123+00:00",
  "resolution": [1920, 1080]
}
```

**Recording trigger:** Same enabled→disabled transition used for log downloads. On enable: `start_recording(server_time)`. On disable: `stop_recording()` after the same configurable delay. The `robot_timestamp_us` is obtained from the NT4 connection's server time at the moment recording starts, providing the exact offset between video frame 0 and the robot's time base.

**Threading model:** Each camera gets its own capture thread to maintain frame rate. The main event loop signals start/stop; capture threads handle frame writing independently.

### 4.4 AdvantageScope Video Sync Integration

AdvantageScope's existing Video tab already supports **locked mode** where video playback is synchronized to log timestamps. The sync mechanism:

1. Video tab has a `lockedStartLog` value: the log timestamp corresponding to video frame 0
2. Frame calculation: `frame = (currentLogTime - lockedStartLog) * fps + 1`

**Enhancement to LogBrowser tab:** When a `.wpilog` file has associated `.mp4` + `.sync.json` files (same directory, matching timestamp pattern), the LogBrowser shows them as a group:

```
▼ 2026-02-22 (Saturday) — 3 matches
  ▼ Match @ 14:30:25
    ├─ FRC_20260222_143025.wpilog  (12.4 MB)   [Open]
    ├─ DriverCam_20260222_143025.mp4 (45 MB)    [Video]
    └─ PitCam_20260222_143025.mp4 (38 MB)       [Video]
  ▼ Match @ 12:15:30
    └─ FRC_20260222_121530.wpilog  (8.7 MB)    [Open]
```

Clicking "Open" on a wpilog opens it normally. Clicking "Video" opens a Video tab with the video file pre-loaded, and automatically sets `lockedStartLog` from the sync.json's `robot_timestamp_us`, converting from microseconds to the log's time base. This provides **zero-configuration sync** between video and log data.

**Modified file: `src/hub/controllers/VideoController.ts`** — Add ability to accept a sync offset from an external source (the LogBrowser), bypassing the manual OCR-based match start detection.

### 4.5 Configuration Extension

**Modified file: `config.yaml`**

```yaml
team_number: 1756

# ... existing roborio/networktables/download sections ...

hub:
  proxy_port: 5811           # NT4 proxy server port for client connections
  file_server_port: 5812     # HTTP file server port
  enable_proxy: true         # Enable NT4 proxy for multi-client access
  enable_file_server: true   # Enable HTTP file serving

cameras:
  - name: DriverCam
    source: 0                # USB camera index
    resolution: [1920, 1080]
    fps: 30
  - name: PitCam
    source: "rtsp://10.17.56.100/stream"  # IP camera URL
    resolution: [1280, 720]
    fps: 15
```

### 4.6 logDownloader File Changes

| File | Change |
|------|--------|
| `src/nt4_proxy.py` | **NEW** — NT4 proxy server (robot→clients, config forwarding) |
| `src/file_server.py` | **NEW** — HTTP file server for remote log/video access |
| `src/camera_recorder.py` | **NEW** — OpenCV camera capture with sync metadata |
| `src/nt_monitor.py` | **MODIFY** — Add status NT4 publishers, expose server time for camera sync |
| `src/main.py` | **MODIFY** — Orchestrate proxy, file server, camera recorder alongside existing download loop |
| `src/config.py` | **MODIFY** — Add hub, cameras config sections |
| `config.yaml` | **MODIFY** — Add hub and cameras configuration |
| `pyproject.toml` | **MODIFY** — Add `opencv-python` dependency |

---

## 5. Multi-Client Access Model

### 5.1 Client Connection Modes

AdvantageScope supports three connection modes (user selects in preferences or SuperLogger tab):

| Mode | robotAddress | LogBrowser | Use Case |
|------|-------------|------------|----------|
| **Direct** | Robot IP (10.TE.AM.2) | Local directory | Single user, pit testing |
| **Hub** | Hub PC IP:5811 | Remote HTTP (hub:5812) | Multi-user at competition |
| **Replay** | (not connected) | Local or remote | Post-match analysis only |

In **Hub mode**, the client AdvantageScope never contacts the robot. All NT4 traffic goes to the hub's proxy on port 5811. All file access goes to the hub's HTTP server on port 5812. SuperLogger configuration changes made by any client propagate through the proxy to the robot.

### 5.2 Client Isolation Guarantee

The proxy enforces that clients cannot accidentally overwhelm the robot's NT4 server with subscriptions. The proxy maintains a single subscription to the robot and fans out to all clients. Robot-side bandwidth is fixed regardless of client count.

---

## 6. Layout-Aware Topic Configuration

### 6.1 Approach: Explicit Presets with Robot-Side Group-Topic Mapping

Layouts are configured via **presets** in the SuperLogger tab. Each preset declares:
- `name: string` — e.g., "Match Diagnostics"
- `topicPrefixes: string[]` — e.g., `["/Vision/", "/DriveState/"]`
- `defaultMode: PublishMode` — what mode to apply

The robot optionally publishes `/SuperLogger/GroupTopics/{GroupName}` mapping groups to their topic prefixes. When this exists, "Apply" can automatically determine which groups to enable for a preset. Without it, users map groups to presets manually.

### 6.2 Workflow

1. User opens SuperLogger tab while connected to robot
2. Groups auto-populate from robot's `/SuperLogger/Groups`
3. User creates a "Match Diagnostics" preset, associates it with topic prefixes `/Vision/`, `/DriveState/`, `/SOTM/`
4. User clicks "Apply: Log+NT" → all groups covering those prefixes switch to `kLogAndNT`
5. After the match, user clicks "Apply: Disabled" or switches to a minimal preset
6. Preset definitions are saved in tab state and persist across sessions

---

## 7. Implementation Phases

| Phase | Scope | Projects |
|-------|-------|----------|
| **1** | Runtime publish groups + NT config | Robot |
| **2** | SuperLogger tab (groups + config UI) | AdvantageScope |
| **3** | Profiler runtime toggle | Robot + AdvantageScope |
| **4** | LogBrowser tab (local mode) | AdvantageScope |
| **5** | logDownloader status publishing + NT4 proxy | logDownloader |
| **6** | Camera recording with sync | logDownloader |
| **7** | HTTP file server + LogBrowser remote mode | logDownloader + AdvantageScope |
| **8** | Video sync integration (LogBrowser → Video tab) | AdvantageScope |
| **9** | Layout presets + group-topic mapping | AdvantageScope + Robot |

---

## 8. Verification

### Robot
- Deploy with `kNukeAllTelemetry = false`, connect OutlineViewer
- Verify `/SuperLogger/Groups` appears with all registered groups
- Manually set `/SuperLogger/Config/Vision` to 0, verify vision NT topics stop publishing
- Set back to 3, verify they resume
- Profile: toggle `/SuperLogger/Profile/Enabled`, verify profiling data appears/disappears

### AdvantageScope — Direct Connection
- Connect to robot, open SuperLogger tab
- Verify group list populates automatically
- Change a group mode via dropdown, verify robot behavior changes within 1 loop cycle
- Toggle profiling, verify live timing data appears in profiling table
- Open LogBrowser tab (local mode), point to a directory with .wpilog files
- Verify files appear grouped by day
- Click a file, verify it opens in a new AdvantageScope tab
- Drop a new file into the directory, verify it appears automatically

### AdvantageScope — Via Hub Proxy
- Start logDownloader with `enable_proxy: true` on hub PC
- On a separate client PC, set AdvantageScope's robotAddress to `<hub-ip>:5811`
- Verify live NT4 data appears (proxied from robot through hub)
- Open SuperLogger tab on client, change a group mode → verify it propagates through proxy to robot
- Open LogBrowser in remote mode, point to `http://<hub-ip>:5812`
- Verify remote file list loads, click a file, verify it downloads and opens

### Camera Recording
- Configure a USB camera in config.yaml
- Enable robot → verify recording starts (check for .mp4 file appearing in logs dir)
- Disable robot → verify recording stops, .sync.json sidecar file written
- Open the .wpilog in AdvantageScope, then click [▶] on the associated .mp4
- Verify Video tab opens with correct sync — scrubbing the log timeline moves the video in sync

### logDownloader Hub
- Run logDownloader with proxy + file server + cameras enabled
- Trigger enable/disable cycle
- Verify: logs downloaded via SFTP, camera video saved, all files served over HTTP
- Verify: `/SuperLogger/Download/Status` updates visible to clients via proxy
- From remote client: browse files, open log, open synced video — all without direct robot traffic
