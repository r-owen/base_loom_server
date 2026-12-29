"""Test starting and stopping the server, and connecting to and disconnecting from the loom and client."""

import asyncio
import json
import os
import pathlib
import signal
import socket
import sqlite3
import subprocess
import sys
import time
import urllib.request
from collections.abc import Callable
from typing import Any

import pytest
from fastapi import WebSocketDisconnect
from fastapi.websockets import WebSocketState
from websockets.sync.client import connect

import base_loom_server
from base_loom_server.enums import ConnectionStateEnum, ModeEnum
from base_loom_server.example_loom_server import ExampleLoomServer

TIMEOUT = 10  # seconds

needs_posix = pytest.mark.skipif(sys.platform == "win32", reason="Requires posix")


class MockWebSocket:
    """The minimal subset of fastapi.WebSocket needed by BaseLoomServer.

    To disconnect, put None on the command queue.
    """

    def __init__(self) -> None:
        self.client_state = WebSocketState.CONNECTED
        self.commands: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()
        self.replies: list[dict[str, Any]] = []
        self.is_closed = False

    async def accept(self) -> None:
        """Accept the connection."""

    async def receive_json(self) -> dict[str, Any]:
        """Get the next command."""
        command = await self.commands.get()
        if command is None:
            raise WebSocketDisconnect
        return command

    async def send_json(self, reply: dict[str, Any]) -> None:
        """Record a reply."""
        self.replies.append(reply)

    async def close(self, code: int, reason: str) -> None:  # noqa: ARG002
        """Record that the server closed the connection."""
        self.is_closed = True

    @property
    def connection_states(self) -> list[ConnectionStateEnum]:
        """All loom connection states reported so far."""
        return [reply["state"] for reply in self.replies if reply["type"] == "LoomConnectionState"]


async def wait_for(condition: Callable[[], bool]) -> None:
    """Wait for a condition to be true."""
    async with asyncio.timeout(TIMEOUT):
        while not condition():  # noqa: ASYNC110
            await asyncio.sleep(0.01)


def make_server(tmp_path: pathlib.Path, serial_port: str = "mock") -> ExampleLoomServer:
    return ExampleLoomServer(
        num_shafts=16,
        serial_port=serial_port,
        reset_db=False,
        verbose=False,
        db_path=tmp_path / "loom_server_database.sqlite",
        nmcli_wifi=False,
    )


@needs_posix
async def test_lose_serial_connection(tmp_path: pathlib.Path) -> None:
    """Test unplugging the loom, then connecting a client while the loom is unplugged."""
    import pty  # noqa: PLC0415

    loom_fd, server_fd = pty.openpty()
    async with make_server(tmp_path, serial_port=os.ttyname(server_fd)) as server:
        ws1: Any = MockWebSocket()
        run_task1 = asyncio.create_task(server.run_client(ws1))
        await wait_for(lambda: ConnectionStateEnum.CONNECTED in ws1.connection_states)

        # Unplug the loom
        os.close(server_fd)
        os.close(loom_fd)
        await wait_for(lambda: ws1.connection_states[-1] == ConnectionStateEnum.DISCONNECTED)
        assert not server.loom_connected
        assert not ws1.is_closed

        # Reload the web page
        await ws1.commands.put(None)
        await asyncio.wait_for(run_task1, timeout=TIMEOUT)
        ws2: Any = MockWebSocket()
        run_task2 = asyncio.create_task(server.run_client(ws2))

        # The client should still be able to run commands
        await ws2.commands.put({"type": "mode", "mode": ModeEnum.SETTINGS.value})
        await wait_for(lambda: any(reply["type"] == "CommandDone" for reply in ws2.replies))
        assert server.mode == ModeEnum.SETTINGS
        assert not ws2.is_closed
        assert not run_task2.done()
        assert not any(reply["type"] == "CommandProblem" for reply in ws2.replies)
        # The server should only try once to connect to the loom
        assert ws2.connection_states.count(ConnectionStateEnum.CONNECTING) == 1
        assert ws2.connection_states[-1] == ConnectionStateEnum.DISCONNECTED

        await ws2.commands.put(None)
        await asyncio.wait_for(run_task2, timeout=TIMEOUT)


async def test_old_read_loom_loop(tmp_path: pathlib.Path) -> None:
    """Test that the end of an old read loop does not affect a new loom connection."""
    async with make_server(tmp_path) as server:
        old_mock_loom = server.mock_loom
        assert old_mock_loom is not None
        old_task = server.read_loom_task
        await server.disconnect_from_loom()
        await server.connect_to_loom()
        assert server.mock_loom is not old_mock_loom

        await old_mock_loom.close()
        await asyncio.wait_for(old_task, timeout=TIMEOUT)
        assert server.loom_connected


async def test_lose_mock_connection(tmp_path: pathlib.Path) -> None:
    """Test that the client is told if the mock loom closes the connection."""
    async with make_server(tmp_path) as server:
        ws: Any = MockWebSocket()
        run_task = asyncio.create_task(server.run_client(ws))
        await wait_for(lambda: ConnectionStateEnum.CONNECTED in ws.connection_states)
        await ws.commands.put({"type": "oobcommand", "command": "c"})
        await wait_for(lambda: ws.connection_states[-1] == ConnectionStateEnum.DISCONNECTED)
        await ws.commands.put(None)
        await asyncio.wait_for(run_task, timeout=TIMEOUT)


@pytest.mark.parametrize("contents", ["outdated", "corrupt"])
async def test_bad_database(contents: str, tmp_path: pathlib.Path) -> None:
    """Test that a corrupt or outdated database is reset."""
    db_path = tmp_path / "loom_server_database.sqlite"
    if contents == "corrupt":
        db_path.write_text("this is not a database " * 100)
    else:
        connection = sqlite3.connect(db_path)
        connection.execute("create table patterns (id integer primary key, pattern_name text)")
        connection.commit()
        connection.close()

    async with make_server(tmp_path) as server:
        assert await server.pattern_db.check_schema()
        assert await server.pattern_db.get_pattern_names() == []


async def test_unavailable_database(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Test that the database is not deleted if it is temporarily unavailable."""
    async with make_server(tmp_path):
        pass
    server = make_server(tmp_path)
    original_contents = server.db_path.read_bytes()

    async def locked_init() -> None:
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(server.pattern_db, "init", locked_init)
    with pytest.raises(sqlite3.OperationalError):
        await server.start()
    assert server.db_path.read_bytes() == original_contents


@needs_posix
@pytest.mark.parametrize("client_is_open", [True, False])
def test_interrupt_server(client_is_open: bool, tmp_path: pathlib.Path) -> None:  # noqa: FBT001
    """Test that control-C stops the server after a client has connected."""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    # Make sure the server uses the same version of base_loom_server as this test
    package_parent = str(pathlib.Path(base_loom_server.__file__).parent.parent)
    python_path = os.pathsep.join(path for path in (package_parent, os.environ.get("PYTHONPATH")) if path)
    process = subprocess.Popen(  # noqa: S603
        [
            sys.executable,
            "-c",
            "from base_loom_server.main import run_example_loom; run_example_loom()",
            *("16", "mock", "--host", "127.0.0.1", "--port", str(port)),
            *("--db-path", str(tmp_path / "loom_server_database.sqlite")),
        ],
        env={**os.environ, "PYTHONPATH": python_path},
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        deadline = time.monotonic() + 2 * TIMEOUT
        while True:
            try:
                urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=1).close()
                break
            except OSError:
                if process.poll() is not None or time.monotonic() > deadline:
                    pytest.fail("The server did not start")
                time.sleep(0.1)

        with connect(f"ws://127.0.0.1:{port}/ws") as websocket:
            # Read all the initial replies (ShaftState is last, since there is no pattern),
            # because closing the websocket is very slow if there are unread messages.
            while json.loads(websocket.recv(timeout=TIMEOUT))["type"] != "ShaftState":
                pass
            if client_is_open:
                process.send_signal(signal.SIGINT)
                process.wait(timeout=TIMEOUT)
        if not client_is_open:
            process.send_signal(signal.SIGINT)
            process.wait(timeout=TIMEOUT)
    finally:
        process.kill()
        process.wait()
