"""Tests for custom_components.remootio.api."""
from __future__ import annotations

import asyncio
import contextlib
import json
from base64 import b64decode, b64encode
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from custom_components.remootio.api import (
    CannotConnect,
    InvalidAuth,
    RemootioAPI,
    decrypt_frame,
    encrypt_frame,
)
from tests.conftest import TEST_AUTH_KEY, TEST_HOST, TEST_SECRET_KEY


# ── encrypt / decrypt ──────────────────────────────────────────────────────

class TestEncryptDecrypt:
    """Round-trip and error tests for encrypt_frame / decrypt_frame."""

    def test_encrypt_decrypt_roundtrip(self):
        """Encrypting then decrypting with the same key yields the original payload."""
        payload = {"action": {"type": "QUERY", "id": 1, "relayNumber": 1}}
        encrypted = encrypt_frame(payload, TEST_SECRET_KEY, TEST_AUTH_KEY)

        assert "iv" in encrypted
        assert "payload" in encrypted
        assert "mac" in encrypted

        decrypted = decrypt_frame(encrypted, TEST_SECRET_KEY)
        assert decrypted == payload

    def test_decrypt_invalid_key_returns_none(self):
        """Decrypting with the wrong key returns None."""
        payload = {"hello": "world"}
        encrypted = encrypt_frame(payload, TEST_SECRET_KEY, TEST_AUTH_KEY)
        wrong_key = "c" * 64
        assert decrypt_frame(encrypted, wrong_key) is None

    def test_decrypt_malformed_returns_none(self):
        """Malformed encrypted data returns None."""
        bad_frame = {"iv": "not-valid-base64!!!", "payload": "also-bad!!!"}
        assert decrypt_frame(bad_frame, TEST_SECRET_KEY) is None


# ── async_send_command ─────────────────────────────────────────────────────

class TestAsyncSendCommand:
    """Tests for RemootioAPI.async_send_command."""

    @pytest.mark.asyncio
    async def test_async_send_command_success(self):
        """Successful command returns decrypted response dict."""
        api = RemootioAPI(TEST_HOST, TEST_SECRET_KEY, TEST_AUTH_KEY)

        # Build a fake challenge response for authentication
        challenge_payload = {
            "challenge": {
                "sessionKey": b64encode(bytes.fromhex(TEST_SECRET_KEY)).decode(),
                "initialActionId": 100,
            }
        }
        encrypted_challenge = encrypt_frame(challenge_payload, TEST_SECRET_KEY, TEST_AUTH_KEY)
        auth_response = {
            "type": "ENCRYPTED",
            "data": {"iv": encrypted_challenge["iv"], "payload": encrypted_challenge["payload"]},
            "mac": encrypted_challenge["mac"],
        }

        # Build a fake command response
        command_result_payload = {"response": {"state": "open"}}
        session_key = TEST_SECRET_KEY  # we set sessionKey = TEST_SECRET_KEY above
        encrypted_cmd_response = encrypt_frame(command_result_payload, session_key, TEST_AUTH_KEY)
        cmd_response = {
            "type": "ENCRYPTED",
            "data": {
                "iv": encrypted_cmd_response["iv"],
                "payload": encrypted_cmd_response["payload"],
            },
            "mac": encrypted_cmd_response["mac"],
        }

        ws_mock = AsyncMock()
        ws_mock.recv = AsyncMock(side_effect=[
            json.dumps(auth_response),
            json.dumps(cmd_response),
        ])
        ws_mock.send = AsyncMock()

        mock_connect = AsyncMock()
        mock_connect.__aenter__ = AsyncMock(return_value=ws_mock)
        mock_connect.__aexit__ = AsyncMock(return_value=False)

        with patch("custom_components.remootio.api.websockets.connect", return_value=mock_connect):
            result = await api.async_send_command("QUERY", 1)

        assert result is not None
        assert result["response"]["state"] == "open"

    @pytest.mark.asyncio
    async def test_async_send_command_timeout(self):
        """Timeout during communication returns None."""
        api = RemootioAPI(TEST_HOST, TEST_SECRET_KEY, TEST_AUTH_KEY)

        mock_connect = AsyncMock()
        mock_connect.__aenter__ = AsyncMock(side_effect=asyncio.TimeoutError)
        mock_connect.__aexit__ = AsyncMock(return_value=False)

        with patch("custom_components.remootio.api.websockets.connect", return_value=mock_connect):
            result = await api.async_send_command("QUERY", 1)

        assert result is None

    @pytest.mark.asyncio
    async def test_async_send_command_auth_send_hang_returns_none(self):
        """A hung AUTH send (half-open TCP: the local socket accepts the
        write but nothing ever reaches the peer) must not wedge the command
        forever — it has to time out and return None like any other
        communication failure."""
        api = RemootioAPI(TEST_HOST, TEST_SECRET_KEY, TEST_AUTH_KEY)
        api._AUTH_TIMEOUT = 0.01

        async def _hang(*args, **kwargs):
            await asyncio.sleep(9999)

        ws_mock = AsyncMock()
        ws_mock.send = _hang

        mock_connect = AsyncMock()
        mock_connect.__aenter__ = AsyncMock(return_value=ws_mock)
        mock_connect.__aexit__ = AsyncMock(return_value=False)

        with patch("custom_components.remootio.api.websockets.connect", return_value=mock_connect):
            result = await asyncio.wait_for(api.async_send_command("QUERY", 1), timeout=2)

        assert result is None

    @pytest.mark.asyncio
    async def test_async_send_command_send_hang_returns_none(self):
        """A hung command send (after authentication already succeeded)
        must not wedge the command forever either."""
        api = RemootioAPI(TEST_HOST, TEST_SECRET_KEY, TEST_AUTH_KEY)
        api._COMMAND_TIMEOUT = 0.01

        challenge_payload = {
            "challenge": {
                "sessionKey": b64encode(bytes.fromhex(TEST_SECRET_KEY)).decode(),
                "initialActionId": 100,
            }
        }
        encrypted_challenge = encrypt_frame(challenge_payload, TEST_SECRET_KEY, TEST_AUTH_KEY)
        auth_response = {
            "type": "ENCRYPTED",
            "data": {"iv": encrypted_challenge["iv"], "payload": encrypted_challenge["payload"]},
            "mac": encrypted_challenge["mac"],
        }

        call_count = 0

        async def _send(*args, **kwargs):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                return  # AUTH frame send succeeds instantly.
            await asyncio.sleep(9999)  # Command payload send hangs.

        ws_mock = AsyncMock()
        ws_mock.send = _send
        ws_mock.recv = AsyncMock(return_value=json.dumps(auth_response))

        mock_connect = AsyncMock()
        mock_connect.__aenter__ = AsyncMock(return_value=ws_mock)
        mock_connect.__aexit__ = AsyncMock(return_value=False)

        with patch("custom_components.remootio.api.websockets.connect", return_value=mock_connect):
            result = await asyncio.wait_for(api.async_send_command("QUERY", 1), timeout=2)

        assert result is None


# ── async_validate_connection ──────────────────────────────────────────────

class TestAsyncValidateConnection:
    """Tests for RemootioAPI.async_validate_connection."""

    @pytest.mark.asyncio
    async def test_async_validate_connection_success(self):
        """Successful auth handshake returns True."""
        api = RemootioAPI(TEST_HOST, TEST_SECRET_KEY, TEST_AUTH_KEY)

        challenge_payload = {
            "challenge": {
                "sessionKey": b64encode(bytes.fromhex(TEST_SECRET_KEY)).decode(),
                "initialActionId": 100,
            }
        }
        encrypted_challenge = encrypt_frame(challenge_payload, TEST_SECRET_KEY, TEST_AUTH_KEY)
        auth_response = {
            "type": "ENCRYPTED",
            "data": {"iv": encrypted_challenge["iv"], "payload": encrypted_challenge["payload"]},
            "mac": encrypted_challenge["mac"],
        }

        ws_mock = AsyncMock()
        ws_mock.recv = AsyncMock(return_value=json.dumps(auth_response))
        ws_mock.send = AsyncMock()

        mock_connect = AsyncMock()
        mock_connect.__aenter__ = AsyncMock(return_value=ws_mock)
        mock_connect.__aexit__ = AsyncMock(return_value=False)

        with patch("custom_components.remootio.api.websockets.connect", return_value=mock_connect):
            result = await api.async_validate_connection()

        assert result is True

    @pytest.mark.asyncio
    async def test_async_validate_connection_invalid_auth(self):
        """Bad MAC in auth response raises InvalidAuth."""
        api = RemootioAPI(TEST_HOST, TEST_SECRET_KEY, TEST_AUTH_KEY)

        auth_response = {
            "type": "ENCRYPTED",
            "data": {"iv": b64encode(b"\x00" * 16).decode(), "payload": b64encode(b"\x00" * 16).decode()},
            "mac": b64encode(b"bad-mac-value-here!!12345678").decode(),
        }

        ws_mock = AsyncMock()
        ws_mock.recv = AsyncMock(return_value=json.dumps(auth_response))
        ws_mock.send = AsyncMock()

        mock_connect = AsyncMock()
        mock_connect.__aenter__ = AsyncMock(return_value=ws_mock)
        mock_connect.__aexit__ = AsyncMock(return_value=False)

        with patch("custom_components.remootio.api.websockets.connect", return_value=mock_connect):
            with pytest.raises(InvalidAuth):
                await api.async_validate_connection()

    @pytest.mark.asyncio
    async def test_async_validate_connection_ws_error(self):
        """WebSocketException during connection raises CannotConnect."""
        import websockets

        api = RemootioAPI(TEST_HOST, TEST_SECRET_KEY, TEST_AUTH_KEY)

        mock_connect = AsyncMock()
        mock_connect.__aenter__ = AsyncMock(
            side_effect=websockets.exceptions.WebSocketException("conn refused")
        )
        mock_connect.__aexit__ = AsyncMock(return_value=False)

        with patch("custom_components.remootio.api.websockets.connect", return_value=mock_connect):
            with pytest.raises(CannotConnect):
                await api.async_validate_connection()


# ── RemootioEventListener ──────────────────────────────────────────────────

class AsyncIterMock:
    """Async iterator mock for websocket message streams."""
    def __init__(self, items):
        self._items = iter(items)
    def __aiter__(self):
        return self
    async def __anext__(self):
        try:
            return next(self._items)
        except StopIteration:
            raise StopAsyncIteration


class TestRemootioEventListener:
    """Tests for RemootioEventListener."""

    def _make_listener(self, callback=None):
        from custom_components.remootio.api import RemootioEventListener
        api = RemootioAPI(TEST_HOST, TEST_SECRET_KEY, TEST_AUTH_KEY)
        cb = callback or AsyncMock()
        return RemootioEventListener(api, cb), cb

    def _make_auth_response(self):
        """Build the encrypted auth challenge frame the device sends."""
        challenge_payload = {
            "challenge": {
                "sessionKey": b64encode(bytes.fromhex(TEST_SECRET_KEY)).decode(),
                "initialActionId": 0,
            }
        }
        enc = encrypt_frame(challenge_payload, TEST_SECRET_KEY, TEST_AUTH_KEY)
        return json.dumps({
            "type": "ENCRYPTED",
            "data": {"iv": enc["iv"], "payload": enc["payload"]},
            "mac": enc["mac"],
        })

    def _make_state_change_frame(self, state: str, cnt: int, session_key: str = TEST_SECRET_KEY):
        """Build an encrypted StateChange event frame."""
        event_payload = {"event": {"cnt": cnt, "type": "StateChange", "state": state, "t100ms": 1000}}
        enc = encrypt_frame(event_payload, session_key, TEST_AUTH_KEY)
        return json.dumps({
            "type": "ENCRYPTED",
            "data": {"iv": enc["iv"], "payload": enc["payload"]},
            "mac": enc["mac"],
        })

    def _make_ws_mock(self, frames):
        """Build a websocket mock that yields the given frames on async iteration."""
        ws_mock = AsyncMock()
        ws_mock.send = AsyncMock()
        ws_mock.recv = AsyncMock(return_value=self._make_auth_response())
        ws_mock.__aiter__ = MagicMock(return_value=AsyncIterMock(frames))
        return ws_mock

    def _make_connect_ctx(self, ws_mock):
        """Wrap ws_mock in an async context manager."""
        connect_ctx = MagicMock()
        connect_ctx.__aenter__ = AsyncMock(return_value=ws_mock)
        connect_ctx.__aexit__ = AsyncMock(return_value=False)
        return connect_ctx

    def _make_query_response_frame(self, state: str):
        """Build an encrypted QUERY response frame."""
        response_payload = {"response": {"type": "QUERY", "id": 1, "success": True, "state": state}}
        enc = encrypt_frame(response_payload, TEST_SECRET_KEY, TEST_AUTH_KEY)
        return json.dumps({
            "type": "ENCRYPTED",
            "data": {"iv": enc["iv"], "payload": enc["payload"]},
            "mac": enc["mac"],
        })

    @pytest.mark.asyncio
    async def test_sends_query_on_connect(self):
        """The listener sends an encrypted QUERY right after authenticating."""
        from custom_components.remootio.api import decrypt_frame
        listener, callback = self._make_listener()
        ws_mock = self._make_ws_mock([])

        with patch("custom_components.remootio.api.websockets.connect", return_value=self._make_connect_ctx(ws_mock)):
            await listener._connect_and_listen()

        # send[0] is the AUTH frame; send[1] is the handshake QUERY.
        sent = json.loads(ws_mock.send.await_args_list[1].args[0])
        assert sent["type"] == "ENCRYPTED"
        decrypted = decrypt_frame(sent["data"], TEST_SECRET_KEY)
        assert decrypted == {"action": {"type": "QUERY", "id": 1}}

    @pytest.mark.asyncio
    async def test_delivers_query_response_state(self):
        """A QUERY response frame delivers its state to the callback."""
        listener, callback = self._make_listener()
        ws_mock = self._make_ws_mock([self._make_query_response_frame("closed")])

        with patch("custom_components.remootio.api.websockets.connect", return_value=self._make_connect_ctx(ws_mock)):
            await listener._connect_and_listen()

        callback.assert_awaited_once_with("closed")

    @pytest.mark.asyncio
    async def test_ignores_no_sensor_query_response(self):
        """A QUERY response with 'no sensor' state is not delivered."""
        listener, callback = self._make_listener()
        ws_mock = self._make_ws_mock([self._make_query_response_frame("no sensor")])

        with patch("custom_components.remootio.api.websockets.connect", return_value=self._make_connect_ctx(ws_mock)):
            await listener._connect_and_listen()

        callback.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_connected_flag_lifecycle(self):
        """connected is True while consuming events and False after disconnect."""
        listener, _ = self._make_listener()
        seen_connected = []

        async def _record(state):
            seen_connected.append(listener.connected)

        listener._on_state_change = _record
        ws_mock = self._make_ws_mock([self._make_state_change_frame("open", cnt=1)])

        assert listener.connected is False
        with patch("custom_components.remootio.api.websockets.connect", return_value=self._make_connect_ctx(ws_mock)):
            await listener._connect_and_listen()

        assert seen_connected == [True]
        assert listener.connected is False

    @pytest.mark.asyncio
    async def test_watchdog_sends_encrypted_query_keepalive(self):
        """The watchdog keepalive is an encrypted QUERY (not a PING), so each
        keepalive also re-syncs the door state."""
        listener, _ = self._make_listener()
        listener._PING_INTERVAL = 0
        listener._ACTIVITY_TIMEOUT = 9999
        listener._last_activity = asyncio.get_running_loop().time()
        listener._session_key_hex = TEST_SECRET_KEY
        listener._last_action_id = 0
        ws_mock = AsyncMock()

        task = asyncio.ensure_future(listener._keepalive_watchdog(ws_mock))
        await asyncio.sleep(0.01)
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task

        assert ws_mock.send.await_count >= 1
        for i, c in enumerate(ws_mock.send.await_args_list, start=1):
            sent = json.loads(c.args[0])
            assert sent["type"] == "ENCRYPTED"
            assert sent != {"type": "PING"}
            assert decrypt_frame(sent["data"], TEST_SECRET_KEY) == {
                "action": {"type": "QUERY", "id": i}
            }
        ws_mock.close.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_watchdog_closes_stale_connection(self):
        """No inbound traffic past the activity timeout closes the connection."""
        listener, _ = self._make_listener()
        listener._PING_INTERVAL = 0
        listener._ACTIVITY_TIMEOUT = 0
        listener._last_activity = 0.0
        ws_mock = AsyncMock()

        await listener._keepalive_watchdog(ws_mock)

        ws_mock.close.assert_awaited_once()
        ws_mock.send.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_watchdog_closes_connection_on_query_send_failure(self):
        """A failed keepalive QUERY send closes the connection instead of leaking the error."""
        listener, _ = self._make_listener()
        listener._PING_INTERVAL = 0
        listener._ACTIVITY_TIMEOUT = 9999
        listener._last_activity = asyncio.get_running_loop().time()
        listener._session_key_hex = TEST_SECRET_KEY
        ws_mock = AsyncMock()
        ws_mock.send = AsyncMock(side_effect=OSError("broken pipe"))

        await listener._keepalive_watchdog(ws_mock)

        ws_mock.close.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_watchdog_query_send_hang_is_bounded_and_aborts(self):
        """A keepalive QUERY send that never returns (half-open TCP: the local socket
        accepts the write but the peer is gone) must not wedge the watchdog
        forever. It has to time out and force the connection closed so the
        read loop it guards can't be left hanging indefinitely too."""
        listener, _ = self._make_listener()
        listener._PING_INTERVAL = 0
        listener._ACTIVITY_TIMEOUT = 9999
        listener._IO_TIMEOUT = 0.01
        listener._last_activity = asyncio.get_running_loop().time()
        listener._session_key_hex = TEST_SECRET_KEY

        async def _hang(*args, **kwargs):
            await asyncio.sleep(9999)

        ws_mock = AsyncMock()
        ws_mock.send = _hang
        ws_mock.transport = MagicMock()

        await asyncio.wait_for(listener._keepalive_watchdog(ws_mock), timeout=2)

        ws_mock.close.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_watchdog_close_hang_falls_back_to_transport_abort(self):
        """If the graceful close of a stale connection also hangs (same
        half-open socket — closing writes a frame too), the watchdog must
        fall back to aborting the transport directly instead of waiting
        forever for a close handshake reply that will never arrive."""
        listener, _ = self._make_listener()
        listener._PING_INTERVAL = 0
        listener._ACTIVITY_TIMEOUT = 0
        listener._IO_TIMEOUT = 0.01
        listener._last_activity = 0.0

        async def _hang(*args, **kwargs):
            await asyncio.sleep(9999)

        ws_mock = AsyncMock()
        ws_mock.close = _hang
        ws_mock.transport = MagicMock()

        await asyncio.wait_for(listener._keepalive_watchdog(ws_mock), timeout=2)

        ws_mock.transport.abort.assert_called_once()

    @pytest.mark.asyncio
    async def test_handshake_query_send_hang_times_out(self):
        """The post-auth handshake QUERY send (line right after
        _async_authenticate) happens before the watchdog task is even
        created, so nothing else bounds it — a stuck send here must still
        raise within _IO_TIMEOUT rather than wedging the reconnect loop
        with no watchdog around to rescue it."""
        listener, _ = self._make_listener()
        listener._IO_TIMEOUT = 0.01

        call_count = 0

        async def _send(*args, **kwargs):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                return  # AUTH frame send succeeds instantly.
            await asyncio.sleep(9999)  # Handshake QUERY send hangs.

        ws_mock = AsyncMock()
        ws_mock.send = _send
        ws_mock.recv = AsyncMock(return_value=self._make_auth_response())
        ws_mock.__aiter__ = MagicMock(return_value=AsyncIterMock([]))

        start = asyncio.get_running_loop().time()
        with patch("custom_components.remootio.api.websockets.connect", return_value=self._make_connect_ctx(ws_mock)):
            with pytest.raises(asyncio.TimeoutError):
                await asyncio.wait_for(listener._connect_and_listen(), timeout=5)
        elapsed = asyncio.get_running_loop().time() - start

        assert elapsed < 1

    @pytest.mark.asyncio
    async def test_seconds_idle_reflects_time_since_last_activity(self):
        """seconds_idle reports elapsed time since the last inbound frame —
        the coordinator uses this to distinguish a live listener from one
        that still reports connected but has silently stopped receiving."""
        listener, _ = self._make_listener()
        listener._last_activity = asyncio.get_running_loop().time() - 5

        assert listener.seconds_idle >= 5

    @pytest.mark.asyncio
    async def test_delivers_state_change_event(self):
        """StateChange event calls the callback with the new state string."""
        listener, callback = self._make_listener()
        ws_mock = self._make_ws_mock([self._make_state_change_frame("open", cnt=1)])

        with patch("custom_components.remootio.api.websockets.connect", return_value=self._make_connect_ctx(ws_mock)):
            await listener._connect_and_listen()

        callback.assert_awaited_once_with("open")

    @pytest.mark.asyncio
    async def test_ignores_non_statechange_events(self):
        """Non-StateChange event types are silently ignored."""
        listener, callback = self._make_listener()
        relay_trigger_payload = {"event": {"cnt": 1, "type": "RelayTrigger", "state": "open", "t100ms": 1000}}
        enc = encrypt_frame(relay_trigger_payload, TEST_SECRET_KEY, TEST_AUTH_KEY)
        relay_frame = json.dumps({
            "type": "ENCRYPTED",
            "data": {"iv": enc["iv"], "payload": enc["payload"]},
            "mac": enc["mac"],
        })
        ws_mock = self._make_ws_mock([relay_frame])

        with patch("custom_components.remootio.api.websockets.connect", return_value=self._make_connect_ctx(ws_mock)):
            await listener._connect_and_listen()

        callback.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_ignores_no_sensor_state(self):
        """'no sensor' state events are not delivered to the callback."""
        listener, callback = self._make_listener()
        ws_mock = self._make_ws_mock([self._make_state_change_frame("no sensor", cnt=1)])

        with patch("custom_components.remootio.api.websockets.connect", return_value=self._make_connect_ctx(ws_mock)):
            await listener._connect_and_listen()

        callback.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_skips_already_seen_cnt(self):
        """Events with cnt <= last_seen_cnt are skipped (replay buffer dedup)."""
        listener, callback = self._make_listener()
        listener._last_event_cnt = 10

        frames = [
            self._make_state_change_frame("open", cnt=5),
            self._make_state_change_frame("closed", cnt=10),
            self._make_state_change_frame("open", cnt=11),
        ]
        ws_mock = self._make_ws_mock(frames)

        with patch("custom_components.remootio.api.websockets.connect", return_value=self._make_connect_ctx(ws_mock)):
            await listener._connect_and_listen()

        callback.assert_awaited_once_with("open")
        assert listener._last_event_cnt == 11

    @pytest.mark.asyncio
    async def test_processes_event_after_device_restart(self):
        """cnt gap > 50 below last_seen_cnt is treated as device restart — event is delivered."""
        listener, callback = self._make_listener()
        listener._last_event_cnt = 90

        ws_mock = self._make_ws_mock([self._make_state_change_frame("closed", cnt=1)])

        with patch("custom_components.remootio.api.websockets.connect", return_value=self._make_connect_ctx(ws_mock)):
            await listener._connect_and_listen()

        callback.assert_awaited_once_with("closed")

    @pytest.mark.asyncio
    async def test_async_stop_cancels_task(self):
        """async_stop cancels the running listener task."""
        listener, callback = self._make_listener()

        async def _forever():
            await asyncio.sleep(9999)

        listener._task = asyncio.ensure_future(_forever())
        await listener.async_stop()

        assert listener._task is None

    @pytest.mark.asyncio
    async def test_async_start_is_noop_while_task_already_running(self):
        """A second start while a task is still live must not replace it —
        otherwise the original task is orphaned with nothing left to cancel
        it (GH issue #10)."""
        listener, callback = self._make_listener()

        async def _forever():
            await asyncio.sleep(9999)

        existing_task = asyncio.ensure_future(_forever())
        listener._task = existing_task

        await listener.async_start()

        assert listener._task is existing_task
        existing_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await existing_task

    @pytest.mark.asyncio
    async def test_async_start_starts_new_task_after_previous_done(self):
        """A start after the previous task finished must still start a new one."""
        listener, callback = self._make_listener()

        async def _noop():
            return

        done_task = asyncio.ensure_future(_noop())
        await done_task
        listener._task = done_task

        await listener.async_start()

        assert listener._task is not done_task
        listener._task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await listener._task

    @pytest.mark.asyncio
    async def test_listen_loop_reconnects_on_error(self):
        """_listen_loop retries after _connect_and_listen raises, then stops."""
        listener, callback = self._make_listener()

        call_count = 0

        async def _fail_twice():
            nonlocal call_count
            call_count += 1
            if call_count < 3:
                raise OSError("connection refused")
            listener._stop_event.set()

        listener._connect_and_listen = _fail_twice
        listener._BACKOFF_INITIAL = 0

        await listener._listen_loop()

        assert call_count == 3


class TestListenerQueryActionIds:
    """Action ids, on-demand QUERY, and the lost-event regression."""

    _helpers = TestRemootioEventListener()

    def _auth_response(self, initial_action_id: int) -> str:
        challenge_payload = {
            "challenge": {
                "sessionKey": b64encode(bytes.fromhex(TEST_SECRET_KEY)).decode(),
                "initialActionId": initial_action_id,
            }
        }
        enc = encrypt_frame(challenge_payload, TEST_SECRET_KEY, TEST_AUTH_KEY)
        return json.dumps({
            "type": "ENCRYPTED",
            "data": {"iv": enc["iv"], "payload": enc["payload"]},
            "mac": enc["mac"],
        })

    @staticmethod
    def _sent_query_ids(ws_mock) -> list[int]:
        ids = []
        for c in ws_mock.send.await_args_list:
            frame = json.loads(c.args[0])
            if frame.get("type") != "ENCRYPTED":
                continue
            action = decrypt_frame(frame["data"], TEST_SECRET_KEY)["action"]
            assert action["type"] == "QUERY"
            ids.append(action["id"])
        return ids

    @pytest.mark.parametrize("initial", [41, 0x7FFFFFFE])
    @pytest.mark.asyncio
    async def test_action_ids_increment_across_handshake_and_keepalive(self, initial):
        """Handshake QUERY uses initialActionId + 1, and each later keepalive
        QUERY (and on-demand QUERY) uses lastActionId + 1, mod 0x7FFFFFFF."""
        listener, _ = self._helpers._make_listener()
        listener._PING_INTERVAL = 0
        listener._ACTIVITY_TIMEOUT = 9999

        gate = asyncio.Event()

        class _BlockingIter:
            def __aiter__(self):
                return self

            async def __anext__(self):
                await gate.wait()
                raise StopAsyncIteration

        ws_mock = AsyncMock()
        ws_mock.send = AsyncMock()
        ws_mock.recv = AsyncMock(return_value=self._auth_response(initial))
        ws_mock.__aiter__ = MagicMock(return_value=_BlockingIter())

        with patch(
            "custom_components.remootio.api.websockets.connect",
            return_value=self._helpers._make_connect_ctx(ws_mock),
        ):
            task = asyncio.ensure_future(listener._connect_and_listen())
            for _ in range(20):
                await asyncio.sleep(0)
            assert await listener.async_request_query() is True
            for _ in range(20):
                await asyncio.sleep(0)
            gate.set()
            await task

        ids = self._sent_query_ids(ws_mock)
        assert len(ids) >= 3  # handshake + ≥1 keepalive + on-demand
        expected = [(initial + n) % 0x7FFFFFFF for n in range(1, len(ids) + 1)]
        assert ids == expected
        # Live-session state is cleared once disconnected.
        assert listener._websocket is None
        assert listener._session_key_hex is None

    @pytest.mark.asyncio
    async def test_request_query_returns_false_when_disconnected(self):
        listener, _ = self._helpers._make_listener()
        assert listener.connected is False
        assert await listener.async_request_query() is False

    @pytest.mark.asyncio
    async def test_request_query_returns_false_when_send_fails(self):
        listener, _ = self._helpers._make_listener()
        ws_mock = AsyncMock()
        ws_mock.send = AsyncMock(side_effect=OSError("broken pipe"))
        listener._connected = True
        listener._websocket = ws_mock
        listener._session_key_hex = TEST_SECRET_KEY

        assert await listener.async_request_query() is False

    @pytest.mark.asyncio
    async def test_request_query_returns_false_when_send_hangs(self):
        listener, _ = self._helpers._make_listener()
        listener._IO_TIMEOUT = 0.01

        async def _hang(*args, **kwargs):
            await asyncio.sleep(9999)

        ws_mock = AsyncMock()
        ws_mock.send = _hang
        listener._connected = True
        listener._websocket = ws_mock
        listener._session_key_hex = TEST_SECRET_KEY

        assert await asyncio.wait_for(listener.async_request_query(), timeout=2) is False

    @pytest.mark.asyncio
    async def test_lost_state_change_corrected_by_later_query(self):
        """Regression (2026-12-24): after a command, the handshake QUERY says
        "open" (door still moving), the "closed" StateChange is lost, and the
        state must still end up "closed" once a later QUERY response arrives."""
        states = []

        async def _cb(state):
            states.append(state)

        listener, _ = self._helpers._make_listener(_cb)
        frames = [
            self._helpers._make_query_response_frame("open"),
            # ... the "closed" StateChange event never arrives ...
            self._helpers._make_query_response_frame("closed"),
        ]
        ws_mock = self._helpers._make_ws_mock(frames)

        with patch(
            "custom_components.remootio.api.websockets.connect",
            return_value=self._helpers._make_connect_ctx(ws_mock),
        ):
            await listener._connect_and_listen()

        assert states == ["open", "closed"]

    @pytest.mark.asyncio
    async def test_logs_skipped_and_accepted_state_change(self):
        listener, _ = self._helpers._make_listener()
        listener._last_event_cnt = 10
        frames = [
            self._helpers._make_state_change_frame("closed", cnt=9),
            self._helpers._make_state_change_frame("closed", cnt=11),
            self._helpers._make_query_response_frame("closed"),
        ]
        ws_mock = self._helpers._make_ws_mock(frames)

        with patch(
            "custom_components.remootio.api.websockets.connect",
            return_value=self._helpers._make_connect_ctx(ws_mock),
        ), patch("custom_components.remootio.api._LOGGER") as mock_logger:
            await listener._connect_and_listen()

        msgs = [c.args[0] for c in mock_logger.debug.call_args_list]
        assert any("skipped StateChange" in m for m in msgs)
        assert any("accepted StateChange" in m for m in msgs)
        assert any("response: state=" in m for m in msgs)
