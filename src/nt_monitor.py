from __future__ import annotations

import threading
from collections.abc import Callable
from enum import Enum, auto

import ntcore


class RobotState(Enum):
    DISCONNECTED = auto()
    CONNECTED_DISABLED = auto()
    CONNECTED_ENABLED = auto()


class RobotStateMonitor:
    """Monitors robot state via NetworkTables and fires callbacks on transitions."""

    def __init__(self, team_number: int, roborio_address: str, enabled_key: str) -> None:
        self._team_number = team_number
        self._address = roborio_address
        self._enabled_key = enabled_key
        self._state = RobotState.DISCONNECTED
        self._on_disabled_callbacks: list[Callable[[], None]] = []
        self._on_state_change_callbacks: list[Callable[[RobotState], None]] = []
        self._lock = threading.Lock()

        self._inst = ntcore.NetworkTableInstance.create()
        self._subscriber: ntcore.BooleanSubscriber | None = None
        self._listener_handle: int | None = None
        self._conn_listener_handle: int | None = None

    def start(self) -> None:
        """Start the NT4 client and begin monitoring.

        Raises RuntimeError if the NT4 client cannot be initialised.
        """
        try:
            self._inst.startClient4("logDownloader")
            self._inst.setServer(self._address)

            # Subscribe to the enabled key
            topic = self._inst.getBooleanTopic(self._enabled_key)
            self._subscriber = topic.subscribe(False)

            # Listen for value changes
            self._listener_handle = self._inst.addListener(
                self._subscriber,
                ntcore.EventFlags.kValueAll,
                self._on_value_event,
            )

            # Listen for connection changes (use prefix-based overload)
            self._conn_listener_handle = self._inst.addListener(
                [""],
                ntcore.EventFlags.kConnection,
                self._on_connection_event,
            )
        except Exception as e:
            self.stop()
            raise RuntimeError(f"Failed to start NT4 monitor: {e}") from e

    def stop(self) -> None:
        """Stop monitoring and clean up."""
        if self._listener_handle is not None:
            self._inst.removeListener(self._listener_handle)
            self._listener_handle = None
        if self._conn_listener_handle is not None:
            self._inst.removeListener(self._conn_listener_handle)
            self._conn_listener_handle = None
        if self._subscriber is not None:
            self._subscriber.close()
            self._subscriber = None
        self._inst.stopClient()
        ntcore.NetworkTableInstance.destroy(self._inst)

    def _on_connection_event(self, event: ntcore.Event) -> None:
        """Handle NT connection/disconnection events."""
        if event.is_(ntcore.EventFlags.kConnected):
            # Connected — read current state
            if self._subscriber is not None:
                enabled = self._subscriber.get()
                with self._lock:
                    new_state = (
                        RobotState.CONNECTED_ENABLED if enabled else RobotState.CONNECTED_DISABLED
                    )
                    self._transition(new_state)
        elif event.is_(ntcore.EventFlags.kDisconnected):
            with self._lock:
                self._transition(RobotState.DISCONNECTED)

    def _on_value_event(self, event: ntcore.Event) -> None:
        """Handle changes to the enabled key."""
        value = event.data
        if not hasattr(value, "value"):
            return
        enabled = value.value.getBoolean()
        with self._lock:
            if not self.is_connected():
                # If we're getting values, we must be connected
                new_state = (
                    RobotState.CONNECTED_ENABLED if enabled else RobotState.CONNECTED_DISABLED
                )
                self._transition(new_state)
            elif enabled:
                self._transition(RobotState.CONNECTED_ENABLED)
            else:
                self._transition(RobotState.CONNECTED_DISABLED)

    def _transition(self, new_state: RobotState) -> None:
        """Handle a state transition, firing callbacks as needed.

        Must be called with self._lock held.  Callbacks are invoked after
        releasing the lock to avoid potential deadlocks.
        """
        old_state = self._state
        if old_state == new_state:
            return
        self._state = new_state

        # Snapshot callback lists while holding the lock, then release
        # the lock before invoking them to avoid holding it during
        # potentially long-running user code.
        state_cbs = list(self._on_state_change_callbacks)
        fire_disabled = (
            old_state == RobotState.CONNECTED_ENABLED
            and new_state == RobotState.CONNECTED_DISABLED
        )
        disabled_cbs = list(self._on_disabled_callbacks) if fire_disabled else []

        # Release lock (caller's `with self._lock` will release at scope end,
        # so we explicitly release here and re-acquire to keep the context
        # manager contract).  Instead, we just call outside below.
        self._lock.release()
        try:
            for cb in state_cbs:
                cb(new_state)
            for cb in disabled_cbs:
                cb()
        finally:
            self._lock.acquire()

    def is_connected(self) -> bool:
        """Whether the NT client is connected to the roboRIO."""
        return self._state in (RobotState.CONNECTED_DISABLED, RobotState.CONNECTED_ENABLED)

    def is_robot_enabled(self) -> bool:
        """Whether the robot is currently enabled."""
        return self._state == RobotState.CONNECTED_ENABLED

    @property
    def state(self) -> RobotState:
        return self._state

    def on_disabled(self, callback: Callable[[], None]) -> None:
        """Register a callback for enabled → disabled transitions."""
        self._on_disabled_callbacks.append(callback)

    def on_state_change(self, callback: Callable[[RobotState], None]) -> None:
        """Register a callback for any state change."""
        self._on_state_change_callbacks.append(callback)
