"""Test settings, uploading patterns, and command problems using the real web page in a real browser.

This catches errors in the commands sent by display.js, which the other tests cannot do,
because they construct the commands in Python.

Skipped unless playwright and its WebKit browser are installed::

    pip install playwright
    playwright install webkit
"""

import os
import pathlib
import socket
import subprocess
import sys
import time
import urllib.request
from collections.abc import Iterator
from typing import Any

import pytest

import base_loom_server
from base_loom_server.enums import DirectionControlEnum, MessageSeverityEnum, ModeEnum
from base_loom_server.testutils import ALL_PATTERN_PATHS
from base_loom_server.translations import get_translation_dict

sync_api = pytest.importorskip("playwright.sync_api")

STARTUP_TIMEOUT = 20  # seconds
REPLY_TIMEOUT = 5000  # ms

# Run the example loom server, with or without support for full direction control.
SERVER_CODE = """
from base_loom_server.example_loom_server import ExampleLoomServer
from base_loom_server.main import run_example_loom

ExampleLoomServer.supports_full_direction_control = {full_control}
run_example_loom()
"""


@pytest.fixture(scope="module")
def browser() -> Iterator[Any]:
    with sync_api.sync_playwright() as playwright:
        if not pathlib.Path(playwright.webkit.executable_path).exists():
            pytest.skip("WebKit is not installed; run 'playwright install webkit'")
        browser = playwright.webkit.launch()
        yield browser
        browser.close()


@pytest.fixture(params=[True, False], ids=["full_control", "not_full_control"])
def full_control(request: pytest.FixtureRequest) -> bool:
    """Does the loom support full direction control?"""
    return request.param


@pytest.fixture
def server_url(full_control: bool, tmp_path: pathlib.Path) -> Iterator[str]:  # noqa: FBT001
    """Run a loom server in a subprocess and return its URL."""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    url = f"http://127.0.0.1:{port}/"
    # Make sure the server uses the same version of base_loom_server as this test
    package_parent = str(pathlib.Path(base_loom_server.__file__).parent.parent)
    python_path = os.pathsep.join(path for path in (package_parent, os.environ.get("PYTHONPATH")) if path)
    log_path = tmp_path / "server.log"
    with log_path.open("w") as log_file:
        process = subprocess.Popen(  # noqa: S603
            [
                sys.executable,
                "-c",
                SERVER_CODE.format(full_control=full_control),
                *("16", "mock", "--host", "127.0.0.1", "--port", str(port)),
                *("--db-path", str(tmp_path / "loom_server_database.sqlite")),
            ],
            env={**os.environ, "PYTHONPATH": python_path},
            stdout=log_file,
            stderr=subprocess.STDOUT,
        )
        try:
            deadline = time.monotonic() + STARTUP_TIMEOUT
            while True:
                try:
                    urllib.request.urlopen(url, timeout=1).close()
                    break
                except OSError:
                    if process.poll() is not None or time.monotonic() > deadline:
                        pytest.fail(f"The server did not start:\n{log_path.read_text()}")
                    time.sleep(0.1)
            yield url
        finally:
            # Do not use terminate, because uvicorn waits for the client to disconnect.
            process.kill()
            process.wait()


def wait_for_setting(page: Any, name: str, value: Any) -> None:  # noqa: ANN401
    """Wait for the server to report the specified value for a setting."""
    try:
        page.wait_for_function(
            "([name, value]) => loomClient.settings?.[name] === value",
            arg=[name, value],
            timeout=REPLY_TIMEOUT,
        )
    except sync_api.TimeoutError:
        settings = page.evaluate("loomClient.settings")
        problem = page.text_content("#command_problem")
        pytest.fail(f"{name} not set to {value!r}; {settings=}; {problem=}")


def test_change_settings(browser: Any, server_url: str, full_control: bool) -> None:  # noqa: ANN401, FBT001
    context = browser.new_context()
    try:
        page = context.new_page()
        errors: list[str] = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        # Do not use the internet (the page checks if the help is available)
        page.route("https://**", lambda route: route.abort())
        page.goto(server_url)
        wait_for_setting(page, "language", "English")
        initial_direction_control = page.evaluate("loomClient.settings.direction_control")
        assert (initial_direction_control == DirectionControlEnum.FULL) == full_control
        page.click("#mode_settings")
        # This disappears if the page is reloaded
        page.evaluate("window.notReloaded = true")

        for name in ("end1_on_right", "thread_right_to_left", "thread_back_to_front"):
            initial_value = page.evaluate("name => loomClient.settings[name]", name)
            for value in (not initial_value, initial_value):
                page.select_option(f"#setting_{name}", "1" if value else "0")
                wait_for_setting(page, name, value)

        for group_size in (7, 10, 1):
            page.select_option("#setting_thread_group_size", str(group_size))
            wait_for_setting(page, "thread_group_size", group_size)

        page.fill("#setting_loom_name_input", "My  Séguin")
        page.click("#setting_loom_name_submit")
        wait_for_setting(page, "loom_name", "My  Séguin")

        # Changing other settings should not change direction control
        assert page.evaluate("loomClient.settings.direction_control") == initial_direction_control
        assert page.is_visible("#setting_direction_control") == (not full_control)
        if not full_control:
            for direction_control in (DirectionControlEnum.LOOM, DirectionControlEnum.SOFTWARE):
                page.select_option("#setting_direction_control", str(direction_control.value))
                wait_for_setting(page, "direction_control", direction_control.value)

        # Give the page time to reload, if it is going to
        page.wait_for_timeout(500)
        assert page.evaluate("window.notReloaded === true"), "The page reloaded"

        # Changing the language is supposed to reload the page
        with page.expect_navigation(timeout=REPLY_TIMEOUT):
            page.select_option("#setting_language", "Deutsch")
        wait_for_setting(page, "language", "Deutsch")
        assert page.get_attribute("html", "lang") == "de"
        assert errors == []
    finally:
        context.close()


@pytest.mark.parametrize("full_control", [True], indirect=True)
@pytest.mark.parametrize("suffix", [".wif", ".wpo"])  # a text format and a binary format
def test_upload_unreadable_file(browser: Any, server_url: str, suffix: str, tmp_path: pathlib.Path) -> None:  # noqa: ANN401
    """Test that the page shows an error if the browser cannot read a file."""
    pattern_path = tmp_path / f"deleted{suffix}"
    pattern_path.write_text("this file is deleted before it is uploaded")
    context = browser.new_context()
    try:
        page = context.new_page()
        page.route("https://**", lambda route: route.abort())
        page.goto(server_url)
        wait_for_setting(page, "language", "English")
        # Use a separate input element, in order to delete the file before the page reads it
        page.evaluate("""() => {
            const input = document.createElement("input")
            input.type = "file"
            input.id = "test_input"
            document.body.appendChild(input)
        }""")
        page.set_input_files("#test_input", pattern_path)
        pattern_path.unlink()
        # This raises an exception if uploadFiles does
        page.evaluate("loomClient.uploadFiles(document.getElementById('test_input').files)")
        problem = page.text_content("#command_problem")
        assert problem
        assert pattern_path.name in problem
        assert "undefined" not in problem
    finally:
        context.close()


@pytest.mark.parametrize("full_control", [True], indirect=True)
def test_upload_problems(browser: Any, server_url: str) -> None:  # noqa: ANN401
    """Test that bad files do not prevent uploading good files, and that the error remains visible."""
    # Avoid the pattern that needs more shafts than the loom has
    good_path = next(
        path for path in ALL_PATTERN_PATHS if path.suffix == ".wif" and "eighteen shaft" not in path.name
    )
    good_file = {"name": "good.wif", "mimeType": "", "buffer": good_path.read_bytes()}
    # The page uploads files in order of name
    bad_files = [
        {"name": "bad1.wif", "mimeType": "", "buffer": b"not a wif file"},
        {"name": "bad2.txt", "mimeType": "", "buffer": b"unsupported file type"},
    ]
    context = browser.new_context()
    try:
        page = context.new_page()
        page.clock.install()
        page.route("https://**", lambda route: route.abort())
        page.goto(server_url)
        wait_for_setting(page, "language", "English")
        page.evaluate("""() => {
            const input = document.createElement("input")
            input.type = "file"
            input.multiple = true
            input.id = "test_input"
            document.body.appendChild(input)
        }""")

        def upload(files: list[dict[str, Any]]) -> str:
            """Upload files and return the resulting problem message."""
            page.set_input_files("#test_input", files)
            page.evaluate("loomClient.uploadFiles(document.getElementById('test_input').files)")
            return page.text_content("#command_problem")

        problem = upload([*bad_files, good_file])
        assert "Could not read 'bad1.wif'" in problem
        assert problem.endswith(" (+1)")
        page.wait_for_function("loomClient.currentPattern?.name === 'good.wif'", timeout=REPLY_TIMEOUT)

        # Replies to other commands should not clear the message
        group_size = page.evaluate("loomClient.settings.thread_group_size") + 1
        page.click("#mode_settings")
        page.select_option("#setting_thread_group_size", str(group_size))
        wait_for_setting(page, "thread_group_size", group_size)
        assert page.text_content("#command_problem") == problem

        # The message should disappear after a while
        page.clock.fast_forward(31000)
        assert page.text_content("#command_problem") == ""

        # A new upload should clear the message
        assert "bad2.txt" in upload(bad_files[1:])
        assert upload([good_file]) == ""
    finally:
        context.close()


@pytest.mark.parametrize("full_control", [True], indirect=True)
def test_command_problems(browser: Any, server_url: str) -> None:  # noqa: ANN401
    """Test when command problems are shown and cleared."""
    context = browser.new_context()
    try:
        page = context.new_page()
        page.clock.install()
        page.route("https://**", lambda route: route.abort())
        page.goto(server_url)
        wait_for_setting(page, "language", "English")

        def run_command(**command: Any) -> str:  # noqa: ANN401
            """Run a command and return the resulting problem message."""
            page.evaluate("command => loomClient.sendCommandAndWait(command)", command)
            return page.text_content("#command_problem")

        def report_problem(message: str, severity: MessageSeverityEnum) -> str:
            """Pretend the server sent CommandProblem and return the color of the resulting message."""
            page.evaluate(
                "reply => loomClient.handleServerReply({data: JSON.stringify(reply)})",
                {"type": "CommandProblem", "message": message, "severity": severity.value},
            )
            assert page.text_content("#command_problem") == message
            return page.evaluate("document.getElementById('command_problem').style.color")

        # This fails because there is no pattern
        bad_jump = {"type": "jump_to_pick", "total_pick_number": 1, "delta": 0}
        good_mode = {"type": "mode", "mode": ModeEnum.WEAVE_TABBY.value}
        bad_mode = {"type": "mode", "mode": 999}

        # Other replies do not clear the message
        jump_problem = run_command(**bad_jump)
        assert "cannot jump" in jump_problem
        assert run_command(**good_mode) == jump_problem

        # A new problem replaces the old one, and success of the same type of command clears it
        mode_problem = run_command(**bad_mode)
        assert mode_problem
        assert mode_problem != jump_problem
        assert run_command(**good_mode) == ""

        # The message disappears after a while, and a new problem restarts the timer
        run_command(**bad_mode)
        page.clock.fast_forward(20000)
        assert run_command(**bad_jump) == jump_problem
        page.clock.fast_forward(20000)
        assert page.text_content("#command_problem") == jump_problem
        page.clock.fast_forward(11000)
        assert page.text_content("#command_problem") == ""

        # Problems that are not due to a specific command
        assert report_problem("a warning", MessageSeverityEnum.WARNING) == "orange"
        assert run_command(**good_mode) == "a warning"
        assert report_problem("an error", MessageSeverityEnum.ERROR) == "red"
        assert report_problem("information", MessageSeverityEnum.INFO) == ""
        page.clock.fast_forward(31000)
        assert page.text_content("#command_problem") == ""
    finally:
        context.close()


@pytest.mark.parametrize("full_control", [True], indirect=True)
def test_unsaved_loom_name(browser: Any, server_url: str) -> None:  # noqa: ANN401
    """Test that changing another setting neither saves nor discards a partially entered loom name."""
    context = browser.new_context()
    try:
        page = context.new_page()
        page.route("https://**", lambda route: route.abort())
        page.goto(server_url)
        wait_for_setting(page, "language", "English")
        initial_name = page.evaluate("loomClient.settings.loom_name")
        page.click("#mode_settings")

        page.fill("#setting_loom_name_input", "partial na")
        page.select_option("#setting_thread_group_size", "7")
        wait_for_setting(page, "thread_group_size", 7)
        assert page.evaluate("loomClient.settings.loom_name") == initial_name
        assert page.input_value("#setting_loom_name_input") == "partial na"
        assert page.is_enabled("#setting_loom_name_submit")

        page.click("#setting_loom_name_reset")
        assert page.input_value("#setting_loom_name_input") == initial_name

        page.fill("#setting_loom_name_input", "full name")
        page.press("#setting_loom_name_input", "Enter")
        wait_for_setting(page, "loom_name", "full name")
        assert page.input_value("#setting_loom_name_input") == "full name"
        assert page.is_disabled("#setting_loom_name_submit")
    finally:
        context.close()


@pytest.mark.parametrize("full_control", [True], indirect=True)
def test_current_pick_box(browser: Any, server_url: str) -> None:  # noqa: ANN401
    """Test the position of the box around the current pick when a jump is pending."""
    pattern_path = next(path for path in ALL_PATTERN_PATHS if path.name == "two color liftplan.wif")
    context = browser.new_context()
    try:
        page = context.new_page()
        page.route("https://**", lambda route: route.abort())
        page.goto(server_url)
        wait_for_setting(page, "language", "English")
        page.set_input_files("#upload_file_input", pattern_path)
        page.wait_for_function("loomClient.currentPickData.total_pick_number === 0", timeout=REPLY_TIMEOUT)

        for current, jump in ((0, 0), (0, 2), (1, 0), (2, 0), (2, 1), (1, 2)):
            # Get the arguments of all calls to strokeRect: x, y, width, height.
            # The first box is the jump, the second is the current pick.
            jump_box, current_box = page.evaluate(
                """([current, jump]) => {
                    loomClient.currentPickData = {
                        total_pick_number: current, pick_number: current, pick_repeat_number: 1}
                    loomClient.jumpPickData = {
                        total_pick_number: jump, pick_number: jump, pick_repeat_number: 1}
                    const boxes = []
                    const context = document.getElementById("main_canvas").getContext("2d")
                    context.strokeRect = (...args) => boxes.push(args)
                    loomClient.displayWeavingPattern()
                    delete context.strokeRect
                    return boxes
                }""",
                [current, jump],
            )
            block_size = jump_box[3]
            assert (jump_box[1] - current_box[1]) / block_size == current - jump
    finally:
        context.close()


@pytest.mark.parametrize("full_control", [True], indirect=True)
def test_translated_problems(browser: Any, server_url: str, tmp_path: pathlib.Path) -> None:  # noqa: ANN401
    """Test that file read errors and command timeouts are shown in the current language."""
    translation_dict = get_translation_dict("Français")
    could_not_read = translation_dict["Could not read"]
    timed_out = translation_dict["timed out"]
    assert could_not_read != "Could not read"
    assert timed_out != "timed out"

    context = browser.new_context()
    try:
        page = context.new_page()
        page.route("https://**", lambda route: route.abort())
        page.goto(server_url)
        wait_for_setting(page, "language", "English")
        page.click("#mode_settings")
        # Changing the language reloads the page
        with page.expect_navigation():
            page.select_option("#setting_language", "Français")
        wait_for_setting(page, "language", "Français")

        # A file the server cannot parse
        page.evaluate("loomClient.uploadFiles([new File(['not a wif file'], 'bad.wif')])")
        assert page.text_content("#command_problem").startswith(f"{could_not_read} 'bad.wif': ")

        # An unsupported file type
        page.evaluate("loomClient.uploadFiles([new File(['some text'], 'bad.txt')])")
        expected_problem = f'"bad.txt": {translation_dict["unsupported file type"]}'
        assert page.text_content("#command_problem") == expected_problem

        # Files the browser cannot read: one text and one binary
        for suffix in (".wif", ".wpo"):
            path = tmp_path / f"unreadable{suffix}"
            path.write_bytes(b"some data")
            page.evaluate("""() => {
                document.getElementById("test_input")?.remove()
                const input = document.createElement("input")
                input.type = "file"
                input.id = "test_input"
                document.body.appendChild(input)
            }""")
            page.set_input_files("#test_input", path)
            path.unlink()
            page.evaluate("loomClient.uploadFiles(document.getElementById('test_input').files)")
            assert page.text_content("#command_problem").startswith(f'{could_not_read} "{path.name}": ')

        # A command with no reply
        message = page.evaluate("""async () => {
            try {
                await new Future("upload", 1)
            } catch (error) {
                return error.message
            }
        }""")
        assert message == f"upload {timed_out}"
    finally:
        context.close()
