"""Persistent MQTT connection with LWT and a retained-topic publish helper.

Shared boilerplate across every renewvan/driver-* repo (see
driver-tank/driver_tank/publisher.py): connect with retry/backoff, an LWT on a
health topic so downstream consumers can detect a dead driver, and a
long-lived connection -- this driver is the source of truth, not a
re-publisher.
"""

from __future__ import annotations

import logging
import time
from typing import Callable

import paho.mqtt.client as mqtt

from driver_wattcycle.config import MqttConfig

logger = logging.getLogger(__name__)

# An unchanged value is resent this often, so history keeps a point and a lost message heals.
HEARTBEAT_S = 300.0

# The Driver key (hub ADR-0008: named for the source, not the entity). Equals
# manifest.json `driver`; the entity topics are renewvan/entity/battery/<id>/...
DRIVER_KEY = "wattcycle"
INFO_TOPIC = f"renewvan/driver/{DRIVER_KEY}/info"
HEALTH_TOPIC = f"renewvan/driver/{DRIVER_KEY}/health"


class Publisher:
    def __init__(
        self, config: MqttConfig, info: str, identity: dict[str, str] | None = None
    ) -> None:
        self._config = config
        self._info = info
        # Retained entity-identity topics (driver, name), republished on every (re)connect.
        self._identity = identity or {}
        self._client = mqtt.Client(client_id=config.client_id, clean_session=False)
        if config.username:
            self._client.username_pw_set(config.username, config.password)
        self._client.will_set(HEALTH_TOPIC, payload="offline", qos=1, retain=True)
        self._client.reconnect_delay_set(
            min_delay=config.reconnect_min_delay, max_delay=config.reconnect_max_delay
        )
        self._client.on_connect = self._on_connect
        self._client.on_disconnect = self._on_disconnect
        self._client.on_message = self._on_message
        self._subscriptions: dict[str, Callable[[str], None]] = {}
        self._sent: dict[str, tuple[str, float]] = {}  # topic -> (payload, monotonic sent-at)

    def _on_connect(self, client, userdata, flags, rc):  # noqa: ANN001
        if rc == 0:
            self._sent.clear()  # a new connection resends every value once
            logger.info("Connected to MQTT broker %s:%s", self._config.host, self._config.port)
            # Info first, then online: a consumer that sees online always finds info
            # already retained (hub ADR-0011).
            client.publish(INFO_TOPIC, payload=self._info, qos=1, retain=True)
            for topic, payload in self._identity.items():
                client.publish(topic, payload=payload, qos=1, retain=True)
            client.publish(HEALTH_TOPIC, payload="online", qos=1, retain=True)
            for topic in self._subscriptions:
                client.subscribe(topic, qos=1)
        else:
            logger.error("MQTT connect failed with rc=%s", rc)

    def _on_disconnect(self, client, userdata, rc):  # noqa: ANN001
        if rc != 0:
            logger.warning("Unexpected MQTT disconnect (rc=%s); paho will auto-reconnect", rc)

    def _on_message(self, client, userdata, msg):  # noqa: ANN001
        topic = msg.topic
        payload = msg.payload.decode("utf-8", errors="replace")
        if topic in self._subscriptions:
            try:
                self._subscriptions[topic](payload)
            except Exception:
                logger.exception(f"Error handling message on topic {topic}")
        else:
            logger.debug(f"Ignoring message on unsubscribed topic {topic}")

    def connect(self) -> None:
        self._client.connect(self._config.host, self._config.port)
        self._client.loop_start()

    def publish(self, topic: str, payload: str) -> None:
        """Publish a retained value, skipping one the bus already holds (resent every
        HEARTBEAT_S): most readings repeat, and every message costs the mobile uplink."""
        now = time.monotonic()
        last = self._sent.get(topic)
        if last is not None and last[0] == payload and now - last[1] < HEARTBEAT_S:
            return
        self._sent[topic] = (payload, now)
        self._client.publish(topic, payload=payload, qos=1, retain=True)

    def clear(self, topic: str) -> None:
        """Retract a retained topic (empty retained payload), so a reading
        that stopped being valid does not linger on the bus. Same convention
        as driver-venus's publish(None)."""
        self._sent.pop(topic, None)
        self._client.publish(topic, payload=None, qos=1, retain=True)

    def subscribe(self, topic: str, callback: Callable[[str], None]) -> None:
        self._subscriptions[topic] = callback
        self._client.subscribe(topic, qos=1)
        logger.info(f"Subscribed to {topic}")

    def disconnect(self) -> None:
        self._client.publish(HEALTH_TOPIC, payload="offline", qos=1, retain=True)
        self._client.loop_stop()
        self._client.disconnect()
