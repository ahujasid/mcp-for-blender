"""#391: a client that half-closes still gets the response it is owed.

The addon answers commands from Blender's main-thread drain, *after* the
client handler thread has already seen EOF. A client that sends a request and
then half-closes (``shutdown(SHUT_WR)``, Node's ``socket.end()``) is done
sending but still reading - and TCP reports that half-close identically to a
full close, so the addon used to tear the socket down and the drain's reply
landed on a dead connection (#430's skip made it worse: the command was
dropped before it even ran).

These tests drive the real ``_handle_client`` / ``_drain_command_queue`` over a
``socketpair`` so EOF, the probe and the write-back are all observable without
Blender. Queue notifications and explicit handler joins force the ordering;
no sleeps can let a premature close accidentally win.
"""

from __future__ import annotations

import json
import queue
import socket
import threading
from contextlib import contextmanager

import pytest

from conftest import REPO_ROOT, ROOT_ADDON
from test_server_threading import _load_server_class


class _NotifyingQueue(queue.Queue):
    def __init__(self):
        super().__init__()
        self.queued = threading.Semaphore(0)

    def put(self, item):
        super().put(item)
        self.queued.release()


@pytest.fixture(
    params=[ROOT_ADDON, REPO_ROOT / "src/blender_mcp/bundled/addon.py"],
    ids=["root", "bundled"],
)
def server(request):
    cls, _ = _load_server_class(request.param)
    instance = cls(port=0)
    instance.running = True
    instance.command_queue = _NotifyingQueue()
    instance.execute_command = lambda command: {
        "status": "success",
        "result": {"echo": command["type"]},
    }
    return instance


@contextmanager
def _connection(server, wrap=lambda accepted: accepted):
    peer, accepted = socket.socketpair()
    peer.settimeout(2)
    handler = threading.Thread(
        target=server._handle_client, args=(wrap(accepted),), daemon=True
    )
    handler.start()
    try:
        yield peer, handler
    finally:
        server.stop()
        peer.close()
        handler.join(timeout=2)
        assert not handler.is_alive(), "client handler outlived server shutdown"


def _queue_request(server, peer, command_type):
    peer.sendall(json.dumps({"type": command_type}).encode())
    assert server.command_queue.queued.acquire(timeout=2), "request was not queued"


def _finish_requests(peer, handler):
    peer.shutdown(socket.SHUT_WR)
    handler.join(timeout=2)
    assert not handler.is_alive(), "EOF left a client handler waiting"


def _read_to_eof(peer):
    chunks = []
    while data := peer.recv(8192):
        chunks.append(data)
    return b"".join(chunks)


def _read_responses(peer):
    remaining = _read_to_eof(peer).decode()
    responses = []
    decoder = json.JSONDecoder()
    while remaining.strip():
        response, end = decoder.raw_decode(remaining.lstrip())
        responses.append(response)
        remaining = remaining.lstrip()[end:]
    return responses


def _assert_no_clients(server):
    assert not server._clients
    assert not server._pending_responses
    assert not server._probing_clients
    assert not server._read_closed_clients


# ---------------------------------------------------------------------------
# #391: the half-closing client is answered, and the socket is released only
# after its last owed response.
# ---------------------------------------------------------------------------


def test_half_close_receives_response_after_handler_exits(server):
    """Closing the socket in the handler's finally block loses the response."""
    with _connection(server) as (peer, handler):
        _queue_request(server, peer, "ping")
        _finish_requests(peer, handler)

        server._drain_command_queue()

        # The probe byte is JSON whitespace; a plain json.loads must accept it.
        assert json.loads(_read_to_eof(peer).decode()) == {
            "status": "success",
            "result": {"echo": "ping"},
        }
        _assert_no_clients(server)


def test_half_close_keeps_socket_until_all_queued_responses_are_sent(server):
    """Closing after the first pending response would drop the second."""
    with _connection(server) as (peer, handler):
        _queue_request(server, peer, "first")
        _queue_request(server, peer, "second")
        _finish_requests(peer, handler)

        server._drain_command_queue()

        assert _read_responses(peer) == [
            {"status": "success", "result": {"echo": "first"}},
            {"status": "success", "result": {"echo": "second"}},
        ]
        _assert_no_clients(server)


def test_half_close_receives_command_error(server):
    def fail(command):
        raise ValueError("command failed")

    server.execute_command = fail
    with _connection(server) as (peer, handler):
        _queue_request(server, peer, "fail")
        _finish_requests(peer, handler)

        server._drain_command_queue()

        assert _read_responses(peer) == [
            {"status": "error", "message": "command failed"}
        ]
        _assert_no_clients(server)


def test_half_close_during_command_execution_keeps_inflight_response(server):
    """EOF while the command runs must not close the socket under its reply."""
    with _connection(server) as (peer, handler):
        _queue_request(server, peer, "ping")

        def execute(command):
            # The queue is empty now, but the dequeued command still owns a
            # response. EOF arrives mid-execution; the socket must survive.
            _finish_requests(peer, handler)
            return {"status": "success", "result": {"echo": command["type"]}}

        server.execute_command = execute
        server._drain_command_queue()

        assert _read_responses(peer) == [
            {"status": "success", "result": {"echo": "ping"}}
        ]
        _assert_no_clients(server)


def test_response_sent_before_eof_keeps_connection_reusable(server):
    """A live client is answered on its open socket; a later half-close works."""
    with _connection(server) as (peer, handler):
        _queue_request(server, peer, "first")
        server._drain_command_queue()
        assert json.loads(peer.recv(8192)) == {
            "status": "success",
            "result": {"echo": "first"},
        }

        _queue_request(server, peer, "second")
        _finish_requests(peer, handler)
        server._drain_command_queue()

        assert _read_responses(peer) == [
            {"status": "success", "result": {"echo": "second"}}
        ]
        _assert_no_clients(server)


def test_drain_answering_during_the_probe_does_not_strand_the_socket(server):
    """The handler and the drain race on who closes a half-closed socket.

    The drain passes the gone-check while the client is still connected, then
    answers *during* the handler's probe. The probe must notice nothing is left
    owed and release the socket instead of stranding it in _read_closed_clients.
    """
    probe_started = threading.Event()
    probe_release = threading.Event()

    def gated_probe(client):
        probe_started.set()
        assert probe_release.wait(2)
        return True  # a half-closed peer: still reading

    server._probe_peer_still_reading = gated_probe

    execute_started = threading.Event()
    execute_release = threading.Event()

    def slow_execute(command):
        execute_started.set()
        assert execute_release.wait(2)
        return {"status": "success", "result": {"echo": command["type"]}}

    server.execute_command = slow_execute

    with _connection(server) as (peer, handler):
        _queue_request(server, peer, "ping")

        drain_done = threading.Event()

        def run_drain():
            server._drain_command_queue()
            drain_done.set()

        drain_thread = threading.Thread(target=run_drain, daemon=True)
        drain_thread.start()

        # The drain cleared the gone-check on a still-connected socket and is
        # now parked inside execute_command.
        assert execute_started.wait(2)

        # Half-close: the handler starts probing (gated, so it stays mid-probe).
        peer.shutdown(socket.SHUT_WR)
        assert probe_started.wait(2)

        # Let the drain finish: it sends the reply and settles while the probe
        # is still running, so pending drops to 0 before read_closed is marked.
        execute_release.set()
        assert drain_done.wait(2)
        drain_thread.join(2)

        # Now let the probe return; the handler must release, not strand.
        probe_release.set()
        handler.join(2)
        assert not handler.is_alive()

        _assert_no_clients(server)
        assert json.loads(_read_to_eof(peer).decode()) == {
            "status": "success",
            "result": {"echo": "ping"},
        }


# ---------------------------------------------------------------------------
# EOF with nothing owed, and the #430 interaction: a fully closed peer's
# command is still skipped, even when the drain races the handler.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("payload", [b"", b'{"type":'])
def test_eof_without_a_complete_request_closes_immediately(server, payload):
    with _connection(server) as (peer, handler):
        peer.sendall(payload)
        _finish_requests(peer, handler)

        assert _read_to_eof(peer) == b""
        assert server.command_queue.empty()
        _assert_no_clients(server)


def test_full_close_command_is_skipped_even_if_drain_races_the_handler(server):
    """#430 must survive #391: a fully closed peer's queued command is skipped.

    The drain is called the instant the peer closes, before the handler has
    finished classifying the client; it has to wait for that verdict and then
    skip rather than run the abandoned command.
    """
    ran = []
    server.execute_command = (
        lambda command: ran.append(command["type"])
        or {"status": "success", "result": {}}
    )
    with _connection(server) as (peer, handler):
        _queue_request(server, peer, "abandoned")
        peer.close()

        server._drain_command_queue()

        assert ran == []
        assert server.command_queue.empty()
        _assert_no_clients(server)


def test_stop_closes_half_closed_client_with_pending_response(server):
    with _connection(server) as (peer, handler):
        _queue_request(server, peer, "ping")
        _finish_requests(peer, handler)

        server.stop()

        # stop() drains the queue and closes the socket. The peer is left with
        # at most the probe byte, then EOF - nothing is tracked anymore.
        assert _read_to_eof(peer).strip() == b""
        assert server.command_queue.empty()
        _assert_no_clients(server)


def test_disconnected_peer_does_not_leak_socket_after_send_failure(server):
    """The peer vanishes between the probe and the reply; the write must fail
    cleanly and the socket must not leak."""
    with _connection(server) as (peer, handler):
        _queue_request(server, peer, "ping")
        _finish_requests(peer, handler)
        peer.close()

        server._drain_command_queue()

        assert server.command_queue.empty()
        _assert_no_clients(server)


def test_receive_error_closes_without_waiting_for_pending_response(server):
    class ReceiveErrorSocket:
        def __init__(self, accepted):
            self.accepted = accepted
            self.received = False

        def __getattr__(self, name):
            return getattr(self.accepted, name)

        def recv(self, size):
            if self.received:
                raise ConnectionResetError("peer reset")
            self.received = True
            return self.accepted.recv(size)

    with _connection(server, wrap=ReceiveErrorSocket) as (peer, handler):
        _queue_request(server, peer, "ping")
        handler.join(timeout=2)
        assert not handler.is_alive()
        assert _read_to_eof(peer) == b""
        _assert_no_clients(server)

        server._drain_command_queue()
        assert server.command_queue.empty()