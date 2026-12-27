import asyncio
import copy
import logging
from collections.abc import Sequence
from typing import Any

import pytest

from base_loom_server import nmcli_wifi
from base_loom_server.nmcli_wifi import (
    CONNECT_TIMEOUT,
    HOTSPOT_PRIORITY,
    WIFI_PRIORITY,
    KnownNetwork,
    WiFiManager,
)
from base_loom_server.utils import str_from_task


class FakeNmcli:
    """Replace the functions in nmcli_wifi that run nmcli."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, networks: Sequence[KnownNetwork]) -> None:
        self.networks = {network.ssid: network for network in networks}
        self.up_timeouts: list[float | None] = []
        self.up_started = asyncio.Event()
        self.allow_up = asyncio.Event()
        self.allow_up.set()
        monkeypatch.setattr(nmcli_wifi, "run_nmcli", self.run_nmcli)
        monkeypatch.setattr(nmcli_wifi, "get_known_networks", self.get_known_networks)

    async def get_known_networks(self) -> dict[str, KnownNetwork]:
        """Get a deep copy of self.networks."""
        return copy.deepcopy(self.networks)

    async def run_nmcli(
        self,
        args: Sequence[str],
        *,
        timeout: float | None = None,
        **_kwargs: Any,  # noqa:ANN401
    ) -> list[dict[str, str]]:
        """Run a mock nmcli command."""
        match list(args):
            case ["connection", "up", _]:
                self.up_timeouts.append(timeout)
                self.up_started.set()
                await self.allow_up.wait()
            case ["connection", "modify", name, *settings]:
                network = self.networks[name]
                for key, value in zip(settings[0::2], settings[1::2], strict=True):
                    if key == "connection.autoconnect":
                        network.autoconnect = value == "yes"
                    elif key == "connection.autoconnect-priority":
                        network.autoconnect_priority = int(value)
        return []

    def autoconnect_priorities(self) -> dict[str, int]:
        """Return a dict of ssid: priority for networks that autoconnect."""
        return {n.ssid: n.autoconnect_priority for n in self.networks.values() if n.autoconnect}


def make_network(name: str, *, autoconnect: bool = False, is_hotspot: bool = False) -> KnownNetwork:
    return KnownNetwork(
        name=name,
        ssid=name,
        active=False,
        autoconnect=autoconnect,
        autoconnect_priority=0,
        is_hotspot=is_hotspot,
    )


async def make_manager() -> WiFiManager:
    manager = WiFiManager(log=logging.getLogger(), callback=None)
    manager.start_updating_known()
    await manager.update_known_task
    return manager


def test_wifi_preferred_to_hotspot() -> None:
    # NetworkManager prefers higher values
    assert WIFI_PRIORITY > HOTSPOT_PRIORITY


@pytest.mark.parametrize("autoconnect_hotspot", ["", "spot1", "spot2"])
async def test_use_known_wifi(monkeypatch: pytest.MonkeyPatch, autoconnect_hotspot: str) -> None:
    fake = FakeNmcli(
        monkeypatch,
        [
            make_network("home"),
            make_network("old", autoconnect=True),
            make_network("spot1", is_hotspot=True, autoconnect=autoconnect_hotspot == "spot1"),
            make_network("spot2", is_hotspot=True, autoconnect=autoconnect_hotspot == "spot2"),
        ],
    )
    manager = await make_manager()
    await manager.use_network("home", "")
    fallback = autoconnect_hotspot or "spot1"
    assert fake.autoconnect_priorities() == {"home": WIFI_PRIORITY, fallback: HOTSPOT_PRIORITY}
    assert fake.up_timeouts == [CONNECT_TIMEOUT]
    assert manager.known_networks == fake.networks


async def test_use_hotspot(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeNmcli(
        monkeypatch, [make_network("home", autoconnect=True), make_network("spot", is_hotspot=True)]
    )
    manager = await make_manager()
    await manager.use_network("spot", "")
    assert fake.autoconnect_priorities() == {"spot": HOTSPOT_PRIORITY}


async def test_client_reconnects_during_use_network(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeNmcli(
        monkeypatch,
        [
            make_network("home"),
            make_network("old", autoconnect=True),
            make_network("spot", is_hotspot=True),
        ],
    )
    manager = await make_manager()
    fake.allow_up.clear()
    command_task = asyncio.create_task(manager.use_network("home", ""))
    await fake.up_started.wait()

    # Mimic the server: cancel the current command and ask for new WiFi information
    command_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await command_task
    manager.start_updating_known()
    assert manager.known_networks == {}

    fake.allow_up.set()
    async with asyncio.timeout(1):
        await manager.use_network_task
    assert fake.autoconnect_priorities() == {"home": WIFI_PRIORITY, "spot": HOTSPOT_PRIORITY}
    assert manager.known_networks == fake.networks


class UnkillableProcess:
    """A process that never finishes and that the user is not allowed to kill."""

    async def communicate(self) -> tuple[bytes, bytes]:
        """Try to communicate but fail with AssertionError."""
        await asyncio.Event().wait()
        raise AssertionError("Unreachable")

    def kill(self) -> None:
        """Try to kill but fail with PermissionError."""
        raise PermissionError


async def test_run_nmcli_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    commands: list[tuple[str, ...]] = []

    async def create_process(*command: str, **_kwargs: Any) -> UnkillableProcess:  # noqa:ANN401
        """Create an unkillable process."""
        commands.append(command)
        return UnkillableProcess()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", create_process)
    monkeypatch.setattr(nmcli_wifi, "EXTRA_TIMEOUT", 0)
    with pytest.raises(TimeoutError):
        await nmcli_wifi.run_nmcli(["connection", "up", "home"], use_sudo=True, timeout=0.01)
    assert commands == [("sudo", "nmcli", "--wait", "1", "connection", "up", "home")]


async def test_connect_failure_not_hidden(monkeypatch: pytest.MonkeyPatch) -> None:
    FakeNmcli(monkeypatch, [])
    manager = await make_manager()
    commands: list[list[str]] = []

    async def failing_run_nmcli(args: Sequence[str], **_kwargs: Any) -> list[dict[str, str]]:  # noqa:ANN401
        """Run nmcli in a way that fails with RuntimeError."""
        commands.append(list(args))
        raise RuntimeError("wrong password" if "connect" in args else "no such connection profile")

    monkeypatch.setattr(nmcli_wifi, "run_nmcli", failing_run_nmcli)
    with pytest.raises(RuntimeError, match="wrong password"):
        await manager.use_network("new", "password")
    assert commands[-1] == ["connection", "delete", "new"]


@pytest.mark.parametrize("exception", [RuntimeError("nmcli failed"), TimeoutError()])
async def test_update_failure_reported(monkeypatch: pytest.MonkeyPatch, exception: Exception) -> None:
    async def fail(**_kwargs: Any) -> None:  # noqa:ANN401
        """Fail with the exception passed as the test parameter."""
        raise exception

    monkeypatch.setattr(nmcli_wifi, "get_known_networks", fail)
    monkeypatch.setattr(nmcli_wifi, "scan_for_networks", fail)
    reasons: list[tuple[str, str]] = []

    async def callback(manager: WiFiManager) -> None:
        """Append two reasons: Scanning and Reading."""
        reasons.append(
            (
                str_from_task(manager.update_detected_task, "Scanning"),
                str_from_task(manager.update_known_task, "Reading"),
            )
        )

    manager = WiFiManager(log=logging.getLogger(), callback=callback)
    manager.start_updating_all()
    await asyncio.wait([manager.update_detected_task, manager.update_known_task])
    await manager.callback_task
    expected = str(exception) or repr(exception)
    assert reasons[-1] == (expected, expected)


async def test_update_during_callback_not_lost(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeNmcli(monkeypatch, [make_network("home")])
    callback_started = asyncio.Event()
    allow_callback = asyncio.Event()
    reported: list[list[str]] = []

    async def callback(manager: WiFiManager) -> None:
        """Append known networks."""
        reported.append(list(manager.known_networks))
        callback_started.set()
        await allow_callback.wait()

    manager = WiFiManager(log=logging.getLogger(), callback=callback)
    manager.start_updating_known()
    await callback_started.wait()

    # Finish another update while the first callback is still running
    fake.networks["new"] = make_network("new")
    manager.start_updating_known()
    await manager.update_known_task
    assert reported == [["home"]]

    allow_callback.set()
    await manager.callback_task
    assert reported == [["home"], ["home", "new"]]


@pytest.mark.parametrize("num_failures", [1, 2])
async def test_use_network_after_failed_update(monkeypatch: pytest.MonkeyPatch, num_failures: int) -> None:
    """A known network must not be treated as unknown because an earlier update failed."""
    fake = FakeNmcli(monkeypatch, [make_network("home")])
    commands: list[list[str]] = []
    num_updates = 0

    async def get_known_networks() -> dict[str, KnownNetwork]:
        """Get and return known networks or raise RuntimeError.

        Increment num_updates. If the incremented value < num_failures
        then call get_known_networks and return the result.
        Otherwise raise RuntimeError.
        """
        nonlocal num_updates
        num_updates += 1
        if num_updates <= num_failures:
            raise RuntimeError("update failed")
        return await fake.get_known_networks()

    async def run_nmcli(args: Sequence[str], **kwargs: Any) -> list[dict[str, str]]:  # noqa:ANN401
        commands.append(list(args))
        return await fake.run_nmcli(args, **kwargs)

    monkeypatch.setattr(nmcli_wifi, "get_known_networks", get_known_networks)
    monkeypatch.setattr(nmcli_wifi, "run_nmcli", run_nmcli)
    manager = WiFiManager(log=logging.getLogger(), callback=None)
    manager.start_updating_known()
    await asyncio.wait([manager.update_known_task])

    if num_failures == 1:
        await manager.use_network("home", "wrong password")
        assert commands[0] == ["connection", "up", "home"]
        assert fake.autoconnect_priorities() == {"home": WIFI_PRIORITY}
    else:
        with pytest.raises(RuntimeError, match="update failed"):
            await manager.use_network("home", "wrong password")
        assert commands == []
