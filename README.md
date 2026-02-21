# logDownloader

Automatically download log files from an FRC roboRIO after each match. Runs on a separate PC connected to the robot network, monitors the robot's enabled state via NetworkTables, and pulls new `.wpilog` files over SFTP whenever the robot is disabled.

## How It Works

```
Monitor PC (this tool)          roboRIO (10.TE.AM.2)
┌──────────────────┐            ┌──────────────┐
│  NT4 client      │◄──────────►│  NT4 server  │
│  watches         │            │  publishes   │
│  /Robot/Enabled  │            │  enabled key │
│                  │            │              │
│  SFTP client     │───────────►│  SSH server  │
│  downloads logs  │            │  /home/lvuser│
└──────────────────┘            └──────────────┘
```

1. Connects to the roboRIO via NetworkTables (NT4)
2. Watches for the robot to transition from **enabled → disabled**
3. Waits a few seconds for log files to flush
4. Downloads new `.wpilog` files via SFTP
5. Tracks what's already been downloaded to avoid duplicates
6. Repeats for the next match

## Requirements

- Python 3.10+
- Your robot code must publish an enabled state key to NetworkTables (see [Robot Setup](#robot-setup))
- PC must be on the same network as the roboRIO

## Installation

```bash
pip install -e .
```

This installs the `logdownloader` command and all dependencies (`pyntcore`, `paramiko`, `pyyaml`, `rich`).

## Configuration

Edit `config.yaml` to match your team:

```yaml
team_number: 1756

roborio:
  address: null       # Auto-derived from team number (10.17.56.2)
  username: lvuser
  password: ""

networktables:
  enabled_key: "/Robot/Enabled"
  download_delay: 3.0   # Seconds to wait after disable before downloading

download:
  local_dir: "./logs"
  remote_paths:
    - "/home/lvuser/logs"
    - "/U/logs"            # USB stick
  file_extensions:
    - ".wpilog"
  tracker_file: ".downloaded_logs.json"
```

The roboRIO address is automatically derived from `team_number` using the standard formula `10.TE.AM.2`. Set `address` explicitly to override.

## Usage

### Monitor mode (default)

Continuously watches the robot and downloads logs after each disable:

```bash
logdownloader
```

Output:

```
[logDownloader] Team 1756 | roboRIO: 10.17.56.2
[14:32:01] Connecting to roboRIO...
[14:32:02] Robot state: Disabled
[14:32:15] Robot state: Enabled
[14:35:42] Robot state: Disabled
[14:35:45] Downloading logs...
           ├─ FRC_20260221_193215.wpilog  [2.3 MB] ████████████ 100%
           └─ FRC_20260221_193542.wpilog  [1.1 MB] ████████████ 100%
[14:35:48] Downloaded 2 files (3.4 MB) → ./logs/
[14:35:48] Monitoring for next enable/disable cycle...
```

Press `Ctrl+C` to stop.

### One-shot download

Download any new logs and exit:

```bash
logdownloader --once
```

### List remote files

See what log files exist on the roboRIO without downloading:

```bash
logdownloader --list
```

### Re-download everything

Ignore the download tracker and pull all files:

```bash
logdownloader --download-all
```

### Custom config path

```bash
logdownloader --config /path/to/config.yaml
```

## Robot Setup

Your robot code needs to publish a boolean NetworkTables key so this tool can detect enable/disable transitions. Add the following to your robot:

**In `robotInit()`:**

```python
from ntcore import NetworkTableInstance

nt = NetworkTableInstance.getDefault()
self.enabled_pub = nt.getBooleanTopic("/Robot/Enabled").publish()
```

**In `robotPeriodic()`:**

```python
from wpilib import DriverStation

self.enabled_pub.set(DriverStation.isEnabled())
```

See `robot_snippet/log_state_publisher.py` for the complete example.

## Project Structure

```
logDownloader/
├── pyproject.toml            # Project metadata & dependencies
├── config.yaml               # User configuration
├── src/
│   ├── config.py             # Config loader & CLI arg parser
│   ├── nt_monitor.py         # NetworkTables state monitor
│   ├── sftp_downloader.py    # SFTP download client
│   ├── download_tracker.py   # Tracks already-downloaded files
│   └── main.py               # Entry point & main loop
└── robot_snippet/
    └── log_state_publisher.py
```
