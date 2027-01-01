"""Remootio API Client — single source of truth for device communication."""
from __future__ import annotations

import asyncio
import contextlib
import hashlib
import hmac
import json
import logging
import secrets
from base64 import b64decode, b64encode
from collections.abc import Awaitable, Callable

import websockets
from cryptography.hazmat.backends import default_backend
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from .const import DEFAULT_PORT

_LOGGER = logging.getLogger(__name__)


class CannotConnect(Exception):
    """Error to indicate we cannot connect."""


class InvalidAuth(Exception):
    """Error to indicate there is invalid auth."""


def encrypt_frame(
    payload: dict, encryption_key: str, mac_key: str | None = None
) -> dict:
    """Encrypt a frame using AES-CBC with HMAC-SHA256 MAC."""
    encryption_key_bytes = bytes.fromhex(encryption_key)
    mac_key_bytes = bytes.fromhex(mac_key if mac_key else encryption_key)

    iv = secrets.token_bytes(16)

    payload_bytes = json.dumps(payload, separators=(",", ":")).encode("utf-8")

    padding_length = 16 - (len(payload_bytes) % 16)
    padded_payload = payload_bytes + bytes([padding_length] * padding_length)

    cipher = Cipher(
        algorithms.AES(encryption_key_bytes), modes.CBC(iv), backend=default_backend()
    )
    encryptor = cipher.encryptor()
    ciphertext = encryptor.update(padded_payload) + encryptor.finalize()

    iv_b64 = b64encode(iv).decode("utf-8")
    payload_b64 = b64encode(ciphertext).decode("utf-8")

    data_obj = {"iv": iv_b64, "payload": payload_b64}

    data_str = json.dumps(data_obj, separators=(",", ":"))
    mac = hmac.new(mac_key_bytes, data_str.encode("utf-8"), hashlib.sha256).digest()

    return {"iv": iv_b64, "payload": payload_b64, "mac": b64encode(mac).decode("utf-8")}


def build_encrypted_message(
    payload: dict, session_key_hex: str, auth_key: str
) -> str:
    """Encrypt *payload* and wrap it in the ENCRYPTED frame the device expects."""
    encrypted = encrypt_frame(payload, session_key_hex, auth_key)
    return json.dumps(
        {
            "type": "ENCRYPTED",
            "data": {"iv": encrypted["iv"], "payload": encrypted["payload"]},
            "mac": encrypted["mac"],
        }
    )


def decrypt_frame(encrypted_frame: dict, key: str) -> dict | None:
    """Decrypt a frame using AES-CBC."""
    try:
        key_bytes = bytes.fromhex(key)

        iv = b64decode(encrypted_frame["iv"])
        ciphertext = b64decode(encrypted_frame["payload"])

        cipher = Cipher(
            algorithms.AES(key_bytes), modes.CBC(iv), backend=default_backend()
        )
        decryptor = cipher.decryptor()
        padded_plaintext = decryptor.update(ciphertext) + decryptor.finalize()

        padding_length = padded_plaintext[-1]
        plaintext = padded_plaintext[:-padding_length]

        return json.loads(plaintext.decode("utf-8"))
    except Exception as err:
        _LOGGER.error("Decryption error: %s", err)
        return None


class RemootioEventListener:
    """Persistent WebSocket listener that delivers real-time StateChange events.

    Maintains an authenticated connection and calls *on_state_change* whenever
    a StateChange event arrives.  Reconnects automatically with exponential
    backoff.  Tracks event counters across reconnections to skip replayed
    events from the device's 100-event buffer.

    The Remootio device does not answer WebSocket protocol-level ping frames,
    so ``ping_interval`` is disabled (enabling it makes the ``websockets``
    library declare a perfectly healthy connection dead every ping_timeout
    seconds).  Instead the listener sends an encrypted ``QUERY`` every
    ``_PING_INTERVAL`` seconds as its keepalive, and a watchdog force-closes
    the connection if nothing at all — not even a reply — has been heard for
    too long, so a silently-dropped TCP connection (e.g. a Wi-Fi blip) can't
    block the read loop forever.

    A QUERY (rather than the device's app-level ``PING``) is used because
    its response carries the current door state, which the read loop passes
    to *on_state_change*.  So every keepalive also re-syncs state, bounding
    how long a lost/dropped ``StateChange`` event can leave HA stale to about
    ``_PING_INTERVAL`` seconds.  (A PING's PONG kept the connection looking
    healthy while never re-checking the door — see the 2026-12-24 incident
    where HA showed "open" for ~9 hours after the door closed.)

    On every (re)connect the listener also sends a QUERY so state changes
    that happened while disconnected are picked up immediately.  Action ids
    follow the device rule of ``lastActionId + 1`` (mod 0x7FFFFFFF), starting
    from the auth handshake's ``initialActionId``.
    """

    _BACKOFF_INITIAL = 5
    _BACKOFF_MAX = 60
    _PING_INTERVAL = 45
    _ACTIVITY_TIMEOUT = 90
    _IO_TIMEOUT = 10

    def __init__(
        self,
        api: RemootioAPI,
        on_state_change: Callable[[str], Awaitable[None]],
    ) -> None:
        self._api = api
        self._on_state_change = on_state_change
        self._task: asyncio.Task | None = None
        self._stop_event = asyncio.Event()
        self._last_event_cnt: int = -1
        self._connected = False
        self._last_activity: float = 0.0
        # Live-session state, set while connected and cleared in
        # _connect_and_listen's `finally` — lets async_request_query send on
        # the existing connection (the device only accepts one at a time).
        self._websocket = None
        self._session_key_hex: str | None = None
        self._last_action_id: int = 0

    @property
    def connected(self) -> bool:
        """Return True while the listener holds an authenticated connection."""
        return self._connected

    @property
    def seconds_idle(self) -> float:
        """Return seconds since the last inbound frame from the device.

        The coordinator uses this alongside ``connected`` — a connection can
        go half-open (the local socket accepts writes but the peer is gone)
        without ``connected`` ever flipping False, so callers that need to
        know whether the listener is *actually* live, not just nominally
        connected, should check this too.
        """
        return asyncio.get_running_loop().time() - self._last_activity

    async def async_request_query(self) -> bool:
        """Send a QUERY on the live connection to re-sync the door state.

        The response is delivered to *on_state_change* by the read loop.
        Returns True if the QUERY was sent, False (without raising) if there
        is no live connection or the send failed — callers should fall back
        to another way of refreshing state in that case.
        """
        websocket = self._websocket
        if not self._connected or websocket is None or self._session_key_hex is None:
            return False
        try:
            await self._async_send_query(websocket)
        except Exception as err:  # noqa: BLE001 — must never raise to caller
            _LOGGER.debug(
                "On-demand QUERY to %s failed: %s", self._api.host, err
            )
            return False
        return True

    async def _async_send_query(self, websocket) -> None:
        """Send an encrypted QUERY with the next action id, bounded by _IO_TIMEOUT.

        Remootio requires each action id to be ``lastActionId + 1`` (mod
        0x7FFFFFFF); ``_last_action_id`` starts at the auth handshake's
        ``initialActionId`` and is advanced here for every QUERY.
        """
        self._last_action_id = (self._last_action_id + 1) % 0x7FFFFFFF
        query_payload = {"action": {"type": "QUERY", "id": self._last_action_id}}
        await asyncio.wait_for(
            websocket.send(
                build_encrypted_message(
                    query_payload, self._session_key_hex, self._api._api_auth_key
                )
            ),
            timeout=self._IO_TIMEOUT,
        )

    async def async_start(self) -> None:
        """Start the background listener task.

        No-op if a task is already running — guards against a caller
        restarting the listener while a previous start is still live,
        which would otherwise leave the first task orphaned.
        """
        if self._task is not None and not self._task.done():
            return
        self._stop_event.clear()
        self._task = asyncio.ensure_future(self._listen_loop())

    async def async_stop(self) -> None:
        """Stop the background listener task and wait for it to exit."""
        self._stop_event.set()
        if self._task:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None

    async def _listen_loop(self) -> None:
        """Reconnect loop with exponential backoff."""
        backoff = self._BACKOFF_INITIAL
        while not self._stop_event.is_set():
            try:
                await self._connect_and_listen()
                backoff = self._BACKOFF_INITIAL
            except asyncio.CancelledError:
                return
            except Exception as err:
                _LOGGER.warning(
                    "Remootio event listener error (%s): %s — retrying in %ss",
                    self._api.host,
                    err,
                    backoff,
                )

            if self._stop_event.is_set():
                return
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=backoff)
                return
            except asyncio.TimeoutError:
                backoff = min(backoff * 2, self._BACKOFF_MAX)

    async def _connect_and_listen(self) -> None:
        """Authenticate then consume events until the connection drops."""
        uri = f"ws://{self._api._host}:{self._api._port}"
        async with websockets.connect(uri, ping_interval=None) as websocket:
            session_key_hex, initial_action_id = await self._api._async_authenticate(
                websocket
            )
            _LOGGER.debug("Event listener authenticated to %s", self._api.host)
            self._session_key_hex = session_key_hex
            self._last_action_id = initial_action_id
            self._websocket = websocket

            watchdog_task: asyncio.Task | None = None
            try:
                # Query current state so changes that happened while the
                # listener was disconnected (e.g. during a TRIGGER command)
                # are not missed.  No watchdog is running yet at this point
                # (it starts below), so this send relies on _IO_TIMEOUT alone
                # — a half-open connection here would otherwise wedge the
                # reconnect loop before it even gets a chance to run one.
                await self._async_send_query(websocket)

                loop = asyncio.get_running_loop()
                self._last_activity = loop.time()
                watchdog_task = asyncio.ensure_future(
                    self._keepalive_watchdog(websocket)
                )
                self._connected = True
                async for raw in websocket:
                    self._last_activity = loop.time()
                    frame = json.loads(raw)
                    if frame.get("type") != "ENCRYPTED":
                        continue

                    decrypted = decrypt_frame(frame.get("data", frame), session_key_hex)
                    if not decrypted:
                        continue

                    response = decrypted.get("response")
                    if response is not None:
                        state = response.get("state")
                        _LOGGER.debug(
                            "Remootio %s %s response: state=%s success=%s",
                            self._api.host,
                            response.get("type"),
                            state,
                            response.get("success"),
                        )
                        if state and state != "no sensor":
                            await self._on_state_change(state)
                        continue

                    event = decrypted.get("event", {})
                    # Registry hook: every device event, before any filtering
                    # (replays included; dedup is the consumer's job).
                    self._api._emit_frame(decrypted, "listener")
                    if event.get("type") != "StateChange":
                        continue

                    state = event.get("state")
                    if not state or state == "no sensor":
                        continue

                    cnt = event.get("cnt", -1)
                    # Skip replayed events; large backward jump means device restarted.
                    if cnt <= self._last_event_cnt and (self._last_event_cnt - cnt) < 50:
                        _LOGGER.debug(
                            "Remootio %s skipped StateChange state=%s cnt=%s "
                            "(last seen cnt=%s)",
                            self._api.host,
                            state,
                            cnt,
                            self._last_event_cnt,
                        )
                        continue

                    _LOGGER.debug(
                        "Remootio %s accepted StateChange state=%s cnt=%s "
                        "(last seen cnt=%s)",
                        self._api.host,
                        state,
                        cnt,
                        self._last_event_cnt,
                    )
                    self._last_event_cnt = cnt
                    await self._on_state_change(state)
            finally:
                self._connected = False
                self._websocket = None
                self._session_key_hex = None
                if watchdog_task is not None:
                    watchdog_task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await watchdog_task

    async def _keepalive_watchdog(self, websocket) -> None:
        """Send keepalive QUERYs and force-close a silently-dead connection.

        The device doesn't answer protocol-level WebSocket pings, so this is
        the only way to detect a connection that has died without a clean
        TCP close (e.g. the network dropped out from under it).  Any inbound
        traffic — including the QUERY response — resets the activity clock
        via ``_connect_and_listen``'s read loop, and the QUERY response's
        state is passed to *on_state_change*, so each keepalive also re-syncs
        the door state (max staleness ≈ ``_PING_INTERVAL``).
        """
        loop = asyncio.get_running_loop()
        while True:
            await asyncio.sleep(self._PING_INTERVAL)
            idle = loop.time() - self._last_activity
            if idle >= self._ACTIVITY_TIMEOUT:
                _LOGGER.warning(
                    "No response from Remootio at %s for %.0fs — closing stale connection",
                    self._api.host,
                    idle,
                )
                await self._force_close(websocket)
                return
            try:
                await self._async_send_query(websocket)
            except Exception:
                # Failed OR stuck QUERY send means the connection is broken —
                # force it closed so the read loop unblocks and the
                # reconnect loop takes over.
                await self._force_close(websocket)
                return

    async def _force_close(self, websocket) -> None:
        """Guarantee the connection actually terminates.

        A half-open TCP connection — the local socket keeps accepting writes
        into its send buffer even though nothing ever reaches or comes back
        from the peer — can make a graceful ``close()`` hang exactly the way
        ``send()`` does, since closing writes a frame too and waits for the
        peer's reply.  Bound it with the same timeout as the keepalive QUERY, and if even
        that doesn't return in time, abort the transport directly — a local,
        synchronous operation that can't block on the network — rather than
        leave the watchdog (and the read loop it exists to unblock) stuck
        forever.
        """
        try:
            await asyncio.wait_for(websocket.close(), timeout=self._IO_TIMEOUT)
        except Exception:
            transport = getattr(websocket, "transport", None)
            if transport is not None:
                with contextlib.suppress(Exception):
                    transport.abort()


class RemootioAPI:
    """Remootio device API client.

    Handles WebSocket connection, authentication, encryption, and command
    execution.  Each call opens a fresh WebSocket — the Remootio hardware is a
    limited embedded system where persistent connections add complexity for
    marginal benefit.
    """

    # Bounds for every send/recv in the auth and command exchange. A bare
    # ``send()`` can hang as easily as ``recv()`` on a half-open TCP
    # connection (the local socket accepts the write; nothing ever reaches
    # or comes back from the peer), so both directions get the same timeout
    # around each step — see RemootioEventListener for the same pattern.
    _AUTH_TIMEOUT = 10
    _COMMAND_TIMEOUT = 5
    # How long the command connection keeps listening for extra event frames
    # after the reply (only when the registry hook is enabled).
    _DRAIN_TIMEOUT = 3
    # When the caller says which StateChange it expects (the door opening after an
    # OPEN/TRIGGER), the command connection stays open until that event arrives, up to
    # _EXPECT_TIMEOUT. Otherwise the event can fall in the short gap between closing this
    # connection and the listener being authenticated again, and the device never resends it.
    _EXPECT_TIMEOUT = 8
    # Silence tolerated after the expected event has been seen.
    _DRAIN_GRACE = 0.5

    def __init__(
        self,
        host: str,
        api_secret_key: str,
        api_auth_key: str,
        port: int = DEFAULT_PORT,
    ) -> None:
        """Initialize the API client."""
        self._host = host
        self._api_secret_key = api_secret_key
        self._api_auth_key = api_auth_key
        self._port = port
        # Registry hook: called as on_event(event, source) for every device
        # event, source in {"listener", "command"}.  None = disabled (inert).
        self.on_event: Callable[[dict, str], None] | None = None

    @property
    def host(self) -> str:
        """Return the device host."""
        return self._host

    def _emit_event(self, event: dict, source: str) -> None:
        """Pass a raw device event to the registry hook; never raises."""
        hook = self.on_event
        if hook is None:
            return
        try:
            hook(event, source)
        except Exception:  # the hook must never break listener or commands
            _LOGGER.exception("Remootio on_event hook failed")

    def _emit_frame(self, frame: dict | None, source: str) -> None:
        """Emit the event carried by a decrypted frame, if it carries one."""
        if isinstance(frame, dict) and isinstance(frame.get("event"), dict):
            self._emit_event(frame["event"], source)

    async def _async_authenticate(
        self, websocket
    ) -> tuple[str, int]:
        """Perform the auth handshake and return (session_key_hex, initial_action_id).

        Raises CannotConnect or InvalidAuth on failure.
        """
        auth_payload = {"type": "AUTH"}
        await asyncio.wait_for(
            websocket.send(json.dumps(auth_payload)), timeout=self._AUTH_TIMEOUT
        )
        _LOGGER.debug("Sent AUTH frame")

        response = await asyncio.wait_for(websocket.recv(), timeout=self._AUTH_TIMEOUT)
        auth_response = json.loads(response)
        _LOGGER.debug("Received auth response type: %s", auth_response.get("type"))

        if auth_response.get("type") != "ENCRYPTED":
            raise CannotConnect("Unexpected response from device")

        encrypted_data = auth_response.get("data")
        received_mac = auth_response.get("mac")

        if not encrypted_data or not received_mac:
            raise CannotConnect("Invalid response structure")

        # Validate MAC
        data_str = json.dumps(encrypted_data, separators=(",", ":"))
        key_bytes = bytes.fromhex(self._api_auth_key)
        calc_mac = hmac.new(
            key_bytes, data_str.encode("utf-8"), hashlib.sha256
        ).digest()
        calc_mac_b64 = b64encode(calc_mac).decode("utf-8")

        if calc_mac_b64 != received_mac:
            raise InvalidAuth("MAC verification failed - invalid API keys")

        _LOGGER.debug("MAC Verification SUCCESS for Auth Response")

        # Decrypt challenge
        challenge = decrypt_frame(encrypted_data, self._api_secret_key)
        if not challenge or not isinstance(challenge.get("challenge"), dict):
            raise InvalidAuth("Failed to decrypt challenge - invalid API keys")

        challenge_data = challenge["challenge"]
        if "sessionKey" not in challenge_data:
            raise InvalidAuth("Missing sessionKey in challenge response")

        session_key_b64 = challenge_data["sessionKey"]
        session_key_hex = b64decode(session_key_b64).hex()
        initial_action_id = challenge_data.get("initialActionId", 0)

        return session_key_hex, initial_action_id

    async def _drain(
        self, websocket, session_key_hex: str, expect_state: str | None
    ) -> None:
        """Read the extra event frames that follow a command and emit them.

        Without ``expect_state``: until _DRAIN_TIMEOUT seconds of silence (as before).
        With it: until a StateChange to that state arrives (then a short grace period)
        or _EXPECT_TIMEOUT seconds have passed since the reply.
        """
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self._EXPECT_TIMEOUT
        seen = False
        try:
            while True:
                if expect_state is None:
                    timeout = self._DRAIN_TIMEOUT
                elif seen:
                    timeout = self._DRAIN_GRACE
                else:
                    timeout = deadline - loop.time()
                    if timeout <= 0:
                        return
                extra = json.loads(await asyncio.wait_for(websocket.recv(), timeout=timeout))
                if extra.get("type") != "ENCRYPTED":
                    continue
                frame = decrypt_frame(extra.get("data", extra), session_key_hex)
                self._emit_frame(frame, "command")
                event = frame.get("event") if isinstance(frame, dict) else None
                if (
                    expect_state is not None
                    and isinstance(event, dict)
                    and event.get("type") == "StateChange"
                    and event.get("state") == expect_state
                ):
                    seen = True
        except Exception:  # timeout or closed: nothing more to read
            pass

    async def async_send_command(
        self, command_type: str, relay_number: int, expect_state: str | None = None
    ) -> dict | None:
        """Open WS, authenticate, send command, return decrypted response dict.

        ``expect_state`` is the StateChange the command should cause ("open" after an
        OPEN on a closed door); see _drain. Returns the decrypted response payload, or
        None on communication failure.
        """
        uri = f"ws://{self._host}:{self._port}"

        try:
            async with websockets.connect(uri) as websocket:
                session_key_hex, initial_action_id = await self._async_authenticate(
                    websocket
                )
                action_id = (initial_action_id + 1) % 0x7FFFFFFF

                # Remootio API uses separate action types per output.
                # relay 1 → TRIGGER / QUERY; relay 2 → TRIGGER_SECONDARY (no QUERY variant).
                api_action_type = (
                    "TRIGGER_SECONDARY"
                    if relay_number == 2 and command_type == "TRIGGER"
                    else command_type
                )

                command_payload = {
                    "action": {
                        "type": api_action_type,
                        "id": action_id,
                    }
                }

                _LOGGER.debug(
                    "Command payload for relay %d: %s",
                    relay_number,
                    command_payload,
                )

                await asyncio.wait_for(
                    websocket.send(
                        build_encrypted_message(
                            command_payload, session_key_hex, self._api_auth_key
                        )
                    ),
                    timeout=self._COMMAND_TIMEOUT,
                )
                _LOGGER.debug(
                    "Sent %s command (relay %d)", api_action_type, relay_number
                )

                response = await asyncio.wait_for(
                    websocket.recv(), timeout=self._COMMAND_TIMEOUT
                )
                result = json.loads(response)
                _LOGGER.debug("Command response: %s", result)

                if result.get("type") == "ENCRYPTED":
                    encrypted_data = result.get("data", result)
                    decrypted_result = decrypt_frame(encrypted_data, session_key_hex)
                    _LOGGER.debug("Command result: %s", decrypted_result)
                    if self.on_event is not None:
                        # Registry hook enabled: keep reading this connection
                        # briefly so the events caused by our own command
                        # (RelayTrigger, StateChange) are captured too.
                        self._emit_frame(decrypted_result, "command")
                        await self._drain(websocket, session_key_hex, expect_state)
                    return decrypted_result

                return None

        except (CannotConnect, InvalidAuth):
            raise
        except asyncio.TimeoutError:
            _LOGGER.error("Timeout communicating with Remootio at %s", self._host)
            return None
        except Exception as err:
            _LOGGER.error("Error sending command: %s", err, exc_info=True)
            return None

    async def async_validate_connection(self) -> bool:
        """Open WS, authenticate only (no command). Used by config_flow.

        Raises CannotConnect or InvalidAuth on failure.
        Returns True on success.
        """
        uri = f"ws://{self._host}:{self._port}"

        try:
            async with websockets.connect(uri, close_timeout=5) as websocket:
                await self._async_authenticate(websocket)
                _LOGGER.debug(
                    "Successfully validated connection to Remootio at %s", self._host
                )
                return True
        except (CannotConnect, InvalidAuth):
            raise
        except websockets.exceptions.WebSocketException as err:
            _LOGGER.debug("WebSocket error: %s", err)
            raise CannotConnect(f"WebSocket connection failed: {err}") from err
        except asyncio.TimeoutError as err:
            raise CannotConnect("Connection timed out") from err
        except Exception as err:
            _LOGGER.debug("Unexpected error: %s", err)
            raise CannotConnect(f"Unexpected error: {err}") from err
