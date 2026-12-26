from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import time
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Sequence
    from logging import Logger

# Autoconnect priorities; NetworkManager prefers the connection with the higher value.
HOTSPOT_PRIORITY = 50
WIFI_PRIORITY = 100
DEFAULT_TIMEOUT = 30  # Default timeout for nmcli commands (seconds)
CONNECT_TIMEOUT = 90  # Timeout for nmcli commands that bring up a network (seconds)
# Extra time to wait for nmcli to exit, beyond the time limit passed to nmcli (seconds)
EXTRA_TIMEOUT = 5


@dataclasses.dataclass
class KnownNetwork:
    """Information about a known WiFi network."""

    name: str
    ssid: str
    active: bool
    autoconnect: bool
    autoconnect_priority: int
    is_hotspot: bool


async def run_nmcli(
    args: Sequence[str],
    *,
    fields: Sequence[str] = (),
    use_sudo: bool = False,
    timeout: float = DEFAULT_TIMEOUT,  # noqa: ASYNC109
) -> list[dict[str, str]]:
    """Run an nmcli command and return the results.

    Args:
        args: Arguments for the nmcli sub-command,
            excluding the --fields and --mode options.
        fields: The full names of fields to return. Case is ignored.
        use_sudo: Run the command with sudo?
        timeout: Time limit for the nmcli command (seconds).
            Passed to nmcli, so that it normally times out by itself.

    Returns:
        datalist: a list of data dicts, one per set of fields
            (usually one entry per connection, but this depends on the subcmd).
            The keys are the field name cast to lowercase.
            The values are the data for that field, with leading and trailing whitespace stripped.

    Raises:
        RuntimeError: if the command fails (including if nmcli times out).
        TimeoutError: if nmcli does not exit in time.
    """
    command = ["sudo"] if use_sudo else []
    command.extend(["nmcli", "--wait", str(max(1, round(timeout)))])
    if fields:
        command.extend(["--fields", ",".join(field.lower() for field in fields), "--mode", "multiline"])
    command.extend(args)
    data_to_return: list[dict[str, str]] = []
    proc = await asyncio.create_subprocess_exec(
        *command,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout + EXTRA_TIMEOUT)
    except TimeoutError:
        # An ordinary user is not allowed to kill a process run with sudo.
        # If so, leave it running, rather than hiding the timeout or waiting forever.
        with contextlib.suppress(PermissionError, ProcessLookupError):
            proc.kill()
            await proc.wait()
        raise
    if proc.returncode != 0:
        raise RuntimeError(f"Command failed: {stderr.decode()}")
    data_str = stdout.decode()
    last_field = fields[-1].lower() if fields else "?"
    datadict: dict[str, str] = dict()
    if fields:
        for data_line in data_str.split("\n"):
            if not data_line:
                continue
            raw_name, raw_value = data_line.split(":", maxsplit=1)
            name, value = raw_name.lower(), raw_value.strip()
            datadict[name] = value
            if name == last_field:
                # Reached the end of one entry
                data_to_return.append(datadict)
                datadict = dict()
    return data_to_return


async def enable_autoconnect(network: KnownNetwork) -> None:
    """Configure a network to autoconnect."""
    priority = HOTSPOT_PRIORITY if network.is_hotspot else WIFI_PRIORITY
    if network.autoconnect and network.autoconnect_priority == priority:
        # Already configured; nothing to do
        return
    await run_nmcli(
        args=[
            "connection",
            "modify",
            network.name,
            "connection.autoconnect",
            "yes",
            "connection.autoconnect-priority",
            str(priority),
        ],
        use_sudo=True,
    )
    network.autoconnect = True
    network.autoconnect_priority = priority


async def disable_autoconnect(network: KnownNetwork) -> None:
    """Configure a network to not autoconnect."""
    if not network.autoconnect:
        # Already configured; nothing to do
        return
    await run_nmcli(
        args=["connection", "modify", network.name, "connection.autoconnect", "no"],
        use_sudo=True,
    )
    network.autoconnect = False


async def get_known_networks() -> dict[str, KnownNetwork]:
    """Get information about known (configured) WiFi networks.

    Returns:
        A dict of ssid: known network info
    """
    known_networks_dicts = await run_nmcli(
        args=["connection", "show"],
        fields=["name", "type", "active", "autoconnect", "autoconnect-priority"],
    )
    known_networks: dict[str, KnownNetwork] = dict()
    for network_dict in known_networks_dicts:
        name = network_dict["name"]
        if network_dict["type"] != "wifi":
            continue
        extra_data = await run_nmcli(
            args=["connection", "show", name],
            fields=["802-11-wireless.mode", "802-11-wireless.ssid"],
        )
        if len(extra_data) != 1:
            raise RuntimeError(
                f'Bug: invalid info for network "{name}": {len(extra_data)} items instead of 1'
            )
        network_dict.update(extra_data[0])
        ssid = network_dict["802-11-wireless.ssid"]
        known_networks[ssid] = KnownNetwork(
            name=name,
            ssid=ssid,
            active=network_dict["active"] == "yes",
            autoconnect=network_dict["autoconnect"] == "yes",
            autoconnect_priority=int(network_dict["autoconnect-priority"]),
            is_hotspot=network_dict["802-11-wireless.mode"] == "ap",
        )

    return known_networks


async def scan_for_networks(*, rescan: bool) -> list[str]:
    """Scan for WiFi networks.

    Using sudo is necessary in order to see unknown networks.
    """
    args = ["device", "wifi", "list"]
    if rescan:
        args.extend(["--rescan", "yes"])
    wifi_dicts = await run_nmcli(args=args, fields=["ssid"], use_sudo=True)
    # Use a dict as an intermediate representation to eliminate duplicates
    return list({data["ssid"]: None for data in wifi_dicts if data["ssid"] != "--"}.keys())


class WiFiManager:
    """Manage WiFI using nmcli commands.

    Args:
        log: A logger.
        callback: An function to call whenever the data changes, or None.
            If a function, it receives one argument: the WiFiManager.
        verbose: Log details?
    """

    def __init__(
        self, *, log: Logger, callback: Callable[[WiFiManager], Awaitable[None]] | None, verbose: bool = False
    ) -> None:
        self.log = log
        self.callback = callback
        self.verbose = verbose
        self.detected_network_ssids: list[str] = []  # A list of SSIDs
        self.known_networks: dict[str, KnownNetwork] = dict()  # a dict of SSID: KnownNetwork
        self.update_detected_task: asyncio.Future = asyncio.Future()
        self.update_detected_task.set_result(None)
        self.update_known_task: asyncio.Future = asyncio.Future()
        self.update_known_task.set_result(None)
        self.use_network_task: asyncio.Future = asyncio.Future()
        self.use_network_task.set_result(None)
        self.callback_task: asyncio.Future = asyncio.Future()
        self.callback_task.set_result(None)
        self.callback_needed = False  # Is there new data to report?

    def start_updating_all(self, *, rescan: bool = True) -> None:
        """Start updating detected and known networks."""
        self.start_updating_detected(rescan=rescan)
        self.start_updating_known()

    def start_updating_known(self) -> None:
        """Start getting information for WiFi networks."""
        if not self.update_known_task.done():
            return
        self.known_networks = dict()
        self.update_known_task = asyncio.create_task(self._update_known())

    def start_updating_detected(self, *, rescan: bool) -> None:
        """Start scanning for WiFi networks."""
        if not self.update_detected_task.done():
            return
        self.detected_network_ssids = []
        self.update_detected_task = asyncio.create_task(self._update_detected(rescan=rescan))

    async def forget_network(self, ssid: str) -> None:
        """Forget the specified network."""
        if not self.update_known_task.done():
            await self.update_known_task
        network = self.known_networks.pop(ssid, None)
        if network is None:
            self.log.warning(
                f"WiFiManager: cannot forget network with SSID={ssid}; not found in known networks"
            )
            return
        if self.verbose:
            self.log.info(f"WiFiManager: forget network with SSID={ssid}, name={network.name}")
        await self.basic_forget_network(network.name)

    async def basic_forget_network(self, name: str) -> None:
        """Forget a network by name (not ssid).

        Do not touch self.known_networks.
        """
        await run_nmcli(args=["connection", "delete", name], use_sudo=True)
        self.start_updating_all()
        await self.update_known_task

    async def bring_up_network(self, network: KnownNetwork) -> None:
        """Bring up the specified network."""
        self.log.info(f"WiFiManager: bring up network SSID={network.ssid!r}, name={network.name!r}")
        t0 = time.monotonic()
        await run_nmcli(args=["connection", "up", network.name], use_sudo=True, timeout=CONNECT_TIMEOUT)
        dt = time.monotonic() - t0
        self.log.info(f"WiFiManager: success; network is up: SSID={network.ssid!r}, name={network.name!r}")
        if self.verbose:
            self.log.info(f"WiFiManager: it took {dt:0.1f} seconds to bring up the network.")

    async def use_network(self, ssid: str, password: str) -> None:
        """Use the specified network.

        The network may be any of:

        * Unknown: the ssid is not checked.
            This is the only option that pays attention to the password.
        * A known hotspot: the network is set to auto-connect,
            and all other known networks are set to not auto-connect.
        * A known WiFI network: the network is set to auto-connect
            and a suitable hotspot (if found) is set to auto-connect at a lower priority.
            The hotspot chosen is the first one found that already has auto-connect enabled,
            if any, else the first one found.
            All other networks are set to not auto-connect.

        Always start by bringing up the network (except if the network is unknown,
        in which case registr it first), because if it cannot be brought up
        then no other changes should be made.

        The work is done in a separate task that keeps running if this call is cancelled,
        because changing networks usually disconnects the client, and the server
        cancels the current command when the client reconnects.
        If a network change is already in progress, wait for it to finish first.

        Args:
            ssid: Network SSID.
            password: Password. Ignored if the named network is known.
                Note: to change the password of a known network, you must
                first forget it, then connect to it as an unknown network.
        """
        # Use asyncio.wait instead of awaiting the task directly,
        # because that would raise the task's exception here,
        # and cancelling this call would cancel the task.
        # The while loop is insurance against race conditions,
        # for the unlikely case that more than one call is pending.
        while not self.use_network_task.done():
            await asyncio.wait([self.use_network_task])
        task = asyncio.create_task(self._use_network(ssid=ssid, password=password))
        self.use_network_task = task
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            # Nobody is waiting for the result, so make sure that failure is logged.
            task.add_done_callback(self._log_use_network_failure)
            raise

    def _log_use_network_failure(self, task: asyncio.Future) -> None:
        """Log the exception raised by a use_network task, if any."""
        if not task.cancelled() and (exception := task.exception()) is not None:
            self.log.error(f"WiFiManager: failed to change networks: {exception!r}")

    async def _use_network(self, ssid: str, password: str) -> None:
        """Implement use_network."""
        # If the most recent update failed then self.known_networks is empty.
        # Try again, because treating a known network as unknown
        # may result in deleting it.
        if self.update_known_task.done() and (
            self.update_known_task.cancelled() or self.update_known_task.exception() is not None
        ):
            self.start_updating_known()
        # Await the update task directly (instead of using asyncio.wait)
        # so if the update task fails, the attempt to change network fails.
        # The loop is needed because a client that connects may start another update.
        while not self.update_known_task.done():
            await self.update_known_task

        # Make a copy of self.known_networks, because it is reset
        # if a client connects while this runs.
        known_networks = self.known_networks.copy()
        network_to_use = known_networks.get(ssid)
        if network_to_use is None:
            if self.verbose:
                self.log.info(f"WiFiManager: use unknown network SSID={ssid!r}")
            # Unknown network_to_use; add it and create a preliminary known network_to_use for it
            network_to_use = KnownNetwork(
                name=ssid,
                ssid=ssid,
                active=False,
                autoconnect=False,
                is_hotspot=False,
                autoconnect_priority=0,
            )
            try:
                await run_nmcli(
                    ["device", "wifi", "connect", ssid, "password", password],
                    use_sudo=True,
                    timeout=CONNECT_TIMEOUT,
                )
            except Exception:
                # If the connection fails the remembered network is left in a weird state,
                # so ditch it.
                if self.verbose:
                    self.log.info(
                        f"WiFiManager: failed to connect to unknown network SSID={ssid} so forget it"
                    )
                try:
                    await self.basic_forget_network(name=ssid)
                except Exception as e:
                    # There may be nothing to forget. Log this, instead of raising it,
                    # so the user sees the reason the connection failed.
                    self.log.info(f"WiFiManager: could not forget network SSID={ssid!r}: {e!r}")
                raise
            await self.bring_up_network(network_to_use)
            await enable_autoconnect(network_to_use)
        elif network_to_use.is_hotspot:
            if self.verbose:
                self.log.info(f"WiFiManager: use hotspot SSID={ssid!r} name={network_to_use.name!r}")
            await self.bring_up_network(network_to_use)
            for n in known_networks.values():
                if n.ssid == ssid:
                    await enable_autoconnect(n)
                else:
                    await disable_autoconnect(n)
        else:
            if self.verbose:
                self.log.info(f"WiFiManager: use known network SSID={ssid!r}")
            await self.bring_up_network(network_to_use)

            # Figure out which hotspot to use as a fallback:
            # * The preferred choice is the first hotspot seen that is set to autoconnect.
            # * The less favored choice is the first hotspot seen.
            # * The last choice is that there is no hotspot to fall back to.
            fallback_hotspot_name = ""
            first_hotspot_name = ""
            for n in known_networks.values():
                if n.is_hotspot:
                    if not first_hotspot_name:
                        first_hotspot_name = n.name
                    if n.autoconnect:
                        fallback_hotspot_name = n.name
                        break
            if not fallback_hotspot_name:
                fallback_hotspot_name = first_hotspot_name

            # Enable autoconnect for the chosen network and
            # the fallback hotspot (if any).
            # Disable autocnnect for all other known networks.
            for n in known_networks.values():
                if n.ssid == ssid:
                    await enable_autoconnect(n)
                elif n.is_hotspot and n.name == fallback_hotspot_name:
                    if self.verbose:
                        self.log.info(
                            f"WiFiManager: use hotspot SSID={n.ssid!r} name={n.name!r} as a fallback"
                        )
                    await enable_autoconnect(n)
                else:
                    await disable_autoconnect(n)

        # If an update is already running, it may have read obsolete data.
        # Wait for it to finish, then start a new update.
        while not self.update_known_task.done():
            await asyncio.wait([self.update_known_task])
        self.start_updating_known()
        await self.update_known_task

    async def _update_known(self) -> None:
        """Update self.known_networks and call the callback.

        Ignores self.update_known_task.
        """
        if self.verbose:
            self.log.info("WiFiManager: get nmcli configuration")
        try:
            self.known_networks = await get_known_networks()
        except Exception as e:
            self.log.warning(f"WiFiManager: failed to get known networks: {e!r}")
            self.call_callback_shortly()
            raise
        self.call_callback_shortly()

    async def _update_detected(self, *, rescan: bool) -> None:
        """Update self.detected_network_ssids and call the callback.

        Ignores self.update_detected_task.
        """
        if self.verbose:
            self.log.info("WiFiManager: scan for networks")
        try:
            self.detected_network_ssids = await scan_for_networks(rescan=rescan)
        except Exception as e:
            self.log.warning(f"WiFiManager: failed to scan for networks: {e!r}")
            self.call_callback_shortly()
            raise
        self.call_callback_shortly()

    def call_callback_shortly(self) -> None:
        """Schedule the callback function to be called shortly.

        Intended to allow an update method to trigger the callback
        *after* the associated update task is done.

        If the callback is already running, it will be called again when it finishes,
        so that the most recent data is always reported.
        """
        self.callback_needed = True
        if not self.callback_task.done():
            return
        self.callback_task = asyncio.create_task(self.call_callback())

    async def call_callback(self) -> None:
        """Call the callback function after purging known networks from detected networks.

        Repeat until there is no new data to report.
        """
        while self.callback_needed:
            self.callback_needed = False
            self.detected_network_ssids = [
                name for name in self.detected_network_ssids if name not in self.known_networks
            ]
            if self.callback is not None:
                try:
                    await self.callback(self)
                except Exception:
                    self.log.exception("WiFiManager: callback failed")
