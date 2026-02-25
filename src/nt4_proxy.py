from __future__ import annotations

import logging
import threading

import ntcore

logger = logging.getLogger(__name__)

# NT4 topic prefix that clients publish to configure the robot.
_CONFIG_PREFIX = "/SuperLogger/"


class NT4Proxy:
    """NT4 proxy: connects to robot as client, serves topics to AdvantageScope clients.

    The proxy runs two independent :class:`ntcore.NetworkTableInstance` objects:

    * **Client instance** -- connects to the robot (default NT4 port) and
      subscribes to every topic the robot publishes.
    * **Server instance** -- listens on *server_port* (default 5811) so that
      AdvantageScope or other NT4 clients can connect.

    Data flows in two directions:

    * **Robot -> Clients**: every value update received from the robot is
      re-published on the server instance so that connected clients see the
      same topics.
    * **Clients -> Robot**: any topic under ``/SuperLogger/`` that a client
      publishes on the server instance is forwarded to the robot, allowing
      remote configuration of SuperLogger groups and profiling.

    The :meth:`poll` method must be called periodically (every ~20 ms) from
    the application's main loop.
    """

    def __init__(self, robot_address: str, server_port: int = 5811) -> None:
        self._lock = threading.Lock()

        # ------------------------------------------------------------------
        # Client side -- connects to the robot
        # ------------------------------------------------------------------
        self._robot_inst = ntcore.NetworkTableInstance.create()
        self._robot_inst.startClient4("SuperLogger-proxy")
        self._robot_inst.setServer(
            robot_address, ntcore.NetworkTableInstance.kDefaultPort4
        )

        # Subscribe to *all* topics from the robot using an empty-string
        # prefix so that every published topic is captured.
        self._robot_sub = ntcore.MultiSubscriber(self._robot_inst, [""])

        # Poller for robot -> server value events.
        self._robot_poller = ntcore.NetworkTableListenerPoller(self._robot_inst)
        self._robot_poller.addListener(
            self._robot_sub, ntcore.EventFlags.kValueAll
        )

        # topic handle (int) -> (name, type_str) cache for fast lookup.
        self._robot_topic_cache: dict[int, tuple[str, str]] = {}

        # topic name -> GenericPublisher on the *server* instance.
        self._mirrored_pubs: dict[str, ntcore.GenericPublisher] = {}

        # ------------------------------------------------------------------
        # Server side -- serves data to AdvantageScope / other clients
        # ------------------------------------------------------------------
        self._server_inst = ntcore.NetworkTableInstance.create()
        self._server_inst.startServer(
            listen_address="", port3=0, port4=server_port
        )

        # Subscribe to ``/SuperLogger/`` topics published by clients on the
        # server instance so we can forward configuration to the robot.
        self._config_sub = ntcore.MultiSubscriber(
            self._server_inst, [_CONFIG_PREFIX]
        )

        # Poller for server -> robot config events.
        self._config_poller = ntcore.NetworkTableListenerPoller(self._server_inst)
        self._config_poller.addListener(
            self._config_sub, ntcore.EventFlags.kValueAll
        )

        # topic handle (int) -> (name, type_str) cache for server-side topics.
        self._server_topic_cache: dict[int, tuple[str, str]] = {}

        # topic name -> GenericPublisher on the *robot* instance (for config
        # values forwarded from clients).
        self._config_fwd_pubs: dict[str, ntcore.GenericPublisher] = {}

        logger.info(
            "NT4Proxy: client -> %s:%d, server listening on port %d",
            robot_address,
            ntcore.NetworkTableInstance.kDefaultPort4,
            server_port,
        )

    # ------------------------------------------------------------------
    # Public interface
    # ------------------------------------------------------------------

    def poll(self) -> None:
        """Mirror topics in both directions.

        Must be called periodically from the main loop (every ~20 ms is
        typical).
        """
        self._forward_robot_to_server()
        self._forward_config_to_robot()

    def is_robot_connected(self) -> bool:
        """Return ``True`` if the proxy is connected to the robot."""
        return self._robot_inst.isConnected()

    def get_client_count(self) -> int:
        """Return the number of clients connected to the proxy server."""
        return len(self._server_inst.getConnections())

    def stop(self) -> None:
        """Tear down both NT instances and release resources."""
        logger.info("NT4Proxy: shutting down")

        # Clean up pollers first (removes listener registrations).
        self._robot_poller.close()
        self._config_poller.close()

        # Close subscribers.
        self._robot_sub.close()
        self._config_sub.close()

        # Close all publishers.
        with self._lock:
            for pub in self._mirrored_pubs.values():
                pub.close()
            self._mirrored_pubs.clear()

            for pub in self._config_fwd_pubs.values():
                pub.close()
            self._config_fwd_pubs.clear()

        # Shut down networking and destroy instances.
        self._robot_inst.stopClient()
        ntcore.NetworkTableInstance.destroy(self._robot_inst)

        self._server_inst.stopServer()
        ntcore.NetworkTableInstance.destroy(self._server_inst)

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _resolve_topic(
        self,
        inst: ntcore.NetworkTableInstance,
        cache: dict[int, tuple[str, str]],
        topic_handle: int,
    ) -> tuple[str, str] | None:
        """Return ``(name, type_str)`` for *topic_handle*, using a cache.

        On a cache miss the full topic list is re-fetched from *inst*
        and the cache is rebuilt.  Returns ``None`` if the handle cannot
        be resolved (e.g. the topic was removed).
        """
        cached = cache.get(topic_handle)
        if cached is not None:
            return cached

        # Rebuild cache from the instance's current topic set.
        for info in inst.getTopicInfo():
            cache[info.handle] = (info.name, info.type_str)

        return cache.get(topic_handle)

    def _get_or_create_publisher(
        self,
        target_inst: ntcore.NetworkTableInstance,
        pub_map: dict[str, ntcore.GenericPublisher],
        name: str,
        type_str: str,
    ) -> ntcore.GenericPublisher:
        """Return an existing publisher for *name*, or create one on *target_inst*."""
        pub = pub_map.get(name)
        if pub is None:
            topic = target_inst.getTopic(name)
            pub = topic.genericPublish(type_str)
            pub_map[name] = pub
        return pub

    def _forward_robot_to_server(self) -> None:
        """Read value events from the robot and re-publish on the server."""
        events = self._robot_poller.readQueue()
        for event in events:
            value_data = event.data
            if value_data is None:
                continue

            with self._lock:
                resolved = self._resolve_topic(
                    self._robot_inst,
                    self._robot_topic_cache,
                    value_data.topic,
                )
                if resolved is None:
                    continue
                name, type_str = resolved

                is_new = name not in self._mirrored_pubs
                pub = self._get_or_create_publisher(
                    self._server_inst, self._mirrored_pubs, name, type_str
                )

            if is_new:
                logger.debug(
                    "NT4Proxy: mirroring topic %s (%s)", name, type_str
                )

            # Forward the value, preserving the original timestamp.
            pub.set(value_data.value)

    def _forward_config_to_robot(self) -> None:
        """Read config values from server clients and publish to the robot."""
        events = self._config_poller.readQueue()
        for event in events:
            value_data = event.data
            if value_data is None:
                continue

            with self._lock:
                resolved = self._resolve_topic(
                    self._server_inst,
                    self._server_topic_cache,
                    value_data.topic,
                )
                if resolved is None:
                    continue
                name, type_str = resolved

                if not name.startswith(_CONFIG_PREFIX):
                    continue

                is_new = name not in self._config_fwd_pubs
                pub = self._get_or_create_publisher(
                    self._robot_inst, self._config_fwd_pubs, name, type_str
                )

            if is_new:
                logger.debug(
                    "NT4Proxy: forwarding config topic %s (%s) to robot",
                    name,
                    type_str,
                )

            # Forward the value, preserving the original timestamp.
            pub.set(value_data.value)
