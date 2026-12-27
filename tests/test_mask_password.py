import logging

import pytest

from base_loom_server.base_loom_server import mask_password
from base_loom_server.main import app
from base_loom_server.nmcli_wifi import WiFiManager
from base_loom_server.testutils import BaseTestLoomServer

PASSWORD = "my secret password"  # noqa: S105


def test_mask_password() -> None:
    data = {"type": "wifi_use", "ssid": "home", "password": PASSWORD}
    assert mask_password(data) == {"type": "wifi_use", "ssid": "home", "password": "***"}
    # The original data is unchanged
    assert data["password"] == PASSWORD
    # Other data, including an empty password, is not masked
    for other_data in ({"type": "wifi_use", "ssid": "home", "password": ""}, {"type": "weave_direction"}):
        assert mask_password(other_data) == other_data


def test_password_not_reported(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    passwords: list[str] = []

    class FailingWiFiManager(WiFiManager):
        async def use_network(self, ssid: str, password: str) -> None:  # noqa: ARG002
            passwords.append(password)
            raise RuntimeError("could not connect")

    with caplog.at_level(logging.INFO), BaseTestLoomServer.create_test_client(app=app) as client:
        client.loom_server.log.addHandler(caplog.handler)
        try:

            async def noop_callback(_manager: WiFiManager) -> None:
                pass

            async def make_manager() -> WiFiManager:
                return FailingWiFiManager(log=client.loom_server.log, callback=noop_callback)

            portal = client.test_client.portal
            assert portal is not None
            monkeypatch.setattr(client.loom_server, "wifi_manager", portal.call(make_manager))

            replies = client.send_command(
                {"type": "wifi_use", "ssid": "home", "password": PASSWORD}, should_fail=True
            )
            client.send_dict({"ssid": "home", "password": PASSWORD})
            replies.append(client.receive_dict())
        finally:
            client.loom_server.log.removeHandler(caplog.handler)

    # The real password is used, but not reported
    assert passwords == [PASSWORD]
    assert "could not connect" in str(replies)
    assert "no 'type' field" in str(replies[-1])
    assert PASSWORD not in str(replies)
    assert "read command" in caplog.text
    assert "unexpectedly failed" in caplog.text
    assert PASSWORD not in caplog.text
