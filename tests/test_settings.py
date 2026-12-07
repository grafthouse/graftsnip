import json

from graftsnip.settings import DEFAULTS, Settings


def test_missing_settings_file_uses_defaults(tmp_path):
    path = tmp_path / "settings.json"

    assert Settings(path).data == DEFAULTS


def test_malformed_json_uses_defaults(tmp_path):
    path = tmp_path / "settings.json"
    path.write_text('{"magnifier":', encoding="utf-8")

    assert Settings(path).data == DEFAULTS


def test_value_with_wrong_type_is_ignored(tmp_path):
    path = tmp_path / "settings.json"
    path.write_text(
        json.dumps({"magnifier": "yes", "hotkey": "Ctrl+Alt+S"}),
        encoding="utf-8",
    )

    assert Settings(path).data == {**DEFAULTS, "hotkey": "Ctrl+Alt+S"}


def test_unknown_key_is_ignored(tmp_path):
    path = tmp_path / "settings.json"
    path.write_text(
        json.dumps({"unknown_option": True, "magnifier": False}),
        encoding="utf-8",
    )

    assert Settings(path).data == {**DEFAULTS, "magnifier": False}


def test_settings_file_with_utf8_bom_loads(tmp_path):
    path = tmp_path / "settings.json"
    path.write_text(json.dumps({"magnifier": False}), encoding="utf-8-sig")

    assert Settings(path).data == {**DEFAULTS, "magnifier": False}


def test_set_persists_value_for_new_instance(tmp_path):
    path = tmp_path / "settings.json"

    Settings(path).set("magnifier", False)

    assert Settings(path).data == {**DEFAULTS, "magnifier": False}
