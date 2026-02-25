"""
Example robot code snippet for publishing the enabled state to NetworkTables
and flushing the data log on disable.

Teams should integrate this into their robot code so the logDownloader tool
can detect when the robot transitions from enabled to disabled.

Add to your robot's robotInit(), robotPeriodic(), and disabledInit() methods.
"""

# --- In robotInit() ---

from ntcore import NetworkTableInstance

nt = NetworkTableInstance.getDefault()
# Publish a boolean topic that the log downloader monitors
self.enabled_pub = nt.getBooleanTopic("/Robot/Enabled").publish()

# --- In robotPeriodic() ---

from wpilib import DriverStation

self.enabled_pub.set(DriverStation.isEnabled())

# --- In disabledInit() ---

from wpilib import DataLogManager

# Flush buffered log data to disk so the log downloader gets a complete file
DataLogManager.getLog().flush()
