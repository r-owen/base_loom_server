import html
import importlib.resources
import json
import logging

import pytest

from base_loom_server.check_translation_files import report_problems
from base_loom_server.main import app
from base_loom_server.testutils import BaseTestLoomServer
from base_loom_server.translations import (
    LOCALE_FILES,
    METADATA_KEYS,
    get_default_dict,
    get_language_names,
    get_translation_dict,
    read_one_translation_file,
)

_PKG_NAME = "base_loom_server"
TEST_DATA_FILES = importlib.resources.files(_PKG_NAME) / "test_data" / "translation_files"


def test_get_default_dict() -> None:
    assert METADATA_KEYS == {"_direction", "_language_code"}  # noqa: SIM300

    default_dict = get_default_dict()
    # All METADATA_KEYS should appear in the default dict
    assert METADATA_KEYS - default_dict.keys() == set()

    for key in METADATA_KEYS:
        assert key.startswith("_")

    for key, value in default_dict.items():
        if key not in METADATA_KEYS:
            assert value == key

    assert default_dict["_direction"] == "ltr"
    assert default_dict["_language_code"] == "en"


def test_get_language_names() -> None:
    language_names = get_language_names()
    assert "English" in language_names
    assert "default" not in language_names
    assert "" not in language_names


def test_extra_keys(caplog: pytest.LogCaptureFixture) -> None:
    """Test that loading a file with extra keys produces a logged warning."""
    default_dict = get_default_dict()
    filepath = TEST_DATA_FILES.joinpath("extra_keys.json")
    raw_extra_data = json.loads(filepath.read_text(encoding="utf_8"))
    extra_key = "-- extra key for test_extra_keys --"
    assert extra_key in raw_extra_data
    assert extra_key not in default_dict

    logger = logging.getLogger()
    read_one_translation_file(translation_file=filepath, valid_keys=default_dict.keys(), logger=logger)
    assert len(caplog.record_tuples) > 0
    for _root, level, text in caplog.record_tuples:
        if extra_key in text:
            assert level == logging.WARNING
            assert "invalid keys" in text
            break
    else:
        pytest.fail("Expected warning not found")


def test_format() -> None:
    """Test the format of every real translation file.

    Ignore test translation file(s).
    """
    for filepath in LOCALE_FILES.glob("*.json"):  # type: ignore[attr-defined]
        raw_dict = json.loads(filepath.read_text(encoding="utf_8"))
        for key, value in raw_dict.items():
            assert isinstance(key, str)
            assert isinstance(value, dict)
            assert value.keys() == {"message", "description"}
            assert isinstance(value["message"], str)
            assert isinstance(value["description"], str)


def test_missing_file() -> None:
    """Test trying to load a translation file that does not exist."""
    logger = logging.getLogger()
    language_names = get_language_names()
    missing_name = "unlikely name for a language file"
    assert missing_name not in language_names

    default_dict = get_default_dict()

    with pytest.raises(FileNotFoundError):
        read_one_translation_file(
            translation_file=LOCALE_FILES / f"{missing_name}.json",
            valid_keys=default_dict.keys(),
            logger=logger,
        )

    with pytest.raises(FileNotFoundError):
        get_translation_dict(missing_name)


def test_phrases_are_plain_text() -> None:
    """Phrases must not be escaped, because most are displayed as plain text."""
    for language in get_language_names():
        raw_dict = json.loads(LOCALE_FILES.joinpath(f"{language}.json").read_text(encoding="utf_8"))
        translation_dict = get_translation_dict(language)
        for key, value in raw_dict.items():
            assert translation_dict[key] == value["message"]
    assert "'" in get_translation_dict("Italiano")["At start of weaving"]


def test_phrases_in_web_page() -> None:
    """Test that phrases are safely inserted in the html and javascript."""
    phrase = """'single' "double" & </script><b>"""
    with BaseTestLoomServer.create_test_client(app=app) as client:
        client.loom_server.translation_dict["Weave"] = phrase
        assert client.loom_server.t("Weave") == phrase
        page = client.test_client.get("/").text

    assert f'id="mode_weave_pattern">{html.escape(phrase)}</button>' in page
    assert phrase not in page
    assert page.count("</script>") == 1

    # The javascript dict should contain the original phrase
    dict_str = page.partition("const TranslationDict = ")[2]
    js_dict, _ = json.JSONDecoder().raw_decode(dict_str)
    assert js_dict["Weave"] == phrase


def test_check_translation_files_blank_entry(capsys: pytest.CaptureFixture[str]) -> None:
    """Test that check_translation_files reports blank translations."""
    for message, expected_text in (("", "blank entries: {'Weave'}"), ("Tisser", "is complete")):
        report_problems(
            filepath=LOCALE_FILES.joinpath("Français.json"),
            desired_keys={"Weave"},
            lang_dict={"Weave": {"message": message, "description": ""}},
            report_missing_keys=True,
        )
        assert expected_text in capsys.readouterr().out
