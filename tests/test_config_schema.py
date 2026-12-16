"""配置字段说明与示例生成物的守卫。

三条约束：

* ``fields.schema()`` 覆盖全部字段、没有重复，``desc`` 是可用的说明；
* ``write_json()`` 只写声明过的键、按声明顺序落盘（配置里没有 ``_comment*``）；
* 从示例文件复制来的配置里，``_comment*`` 与未知键照常加载，只是不回写。

两种跑法等价：

    python -m pytest tests/test_config_schema.py -q
    python tests/test_config_schema.py
"""

from __future__ import annotations

import json
import os
import subprocess
import sys

import pytest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from flandora.config import fields  # noqa: E402
from flandora.config.store import ConfigStore, write_json  # noqa: E402

EXAMPLE_PATH = os.path.join(REPO_ROOT, "flandora", "config.example.json")
GENERATOR = os.path.join(REPO_ROOT, "tools", "gen_config_example.py")


def test_schema_covers_every_declared_field_in_order():
    schema = fields.schema()

    assert [item["key"] for item in schema] == list(fields.KEY_ORDER)
    assert {item["key"] for item in schema} == fields.KEYS
    assert len(schema) == len(fields.FIELDS)


def test_every_field_has_a_usable_desc():
    for item in fields.schema():
        desc = item["desc"]
        assert isinstance(desc, str) and desc.strip(), f"{item['key']} 没有说明"
        assert "_comment" not in desc, f"{item['key']} 的说明混进了键名"
        assert desc == desc.strip(), f"{item['key']} 的说明首尾有空白"


def test_schema_reports_the_declared_strategy():
    for item in fields.schema():
        key = item["key"]
        assert item["hot"] == fields.is_hot(key), key
        assert item["restart"] == fields.is_restart(key), key
        assert item["secret"] == (key in fields.secret_keys()), key


def test_schema_type_derives_from_the_default():
    """类型从默认值推断：bool 先于 int（bool 是 int 的子类）。"""
    for item in fields.schema():
        default = item["default"]
        if isinstance(default, bool):
            expected = "bool"
        elif isinstance(default, int):
            expected = "int"
        elif isinstance(default, str):
            expected = "str"
        else:
            expected = "json"
        assert item["type"] == expected, item["key"]


def test_write_json_drops_unknown_keys_and_follows_declaration_order(tmp_path):
    path = tmp_path / "config.json"
    payload = {
        "_comment": "示例文件里的头说明",
        "_comment_web_port": "面板端口",
        "log_max_mb": 4,
        "custom": 1,
        "web_port": 5000,
    }

    write_json(str(path), payload)

    text = path.read_text(encoding="utf-8")
    data = json.loads(text)
    assert list(data) == [key for key in fields.KEY_ORDER if key in payload]
    assert [key for key in data if key.startswith("_comment")] == []
    assert "custom" not in data
    assert data["web_port"] == 5000
    assert text.endswith("\n")


def test_example_style_file_with_comments_loads(tmp_path):
    """带 ``_comment*`` 的示例式配置照常加载：不报错、值一致、未知键被丢弃。"""
    path = tmp_path / "config.json"
    path.write_text(
        json.dumps(
            {
                "_comment": "Flandora 配置。首次启动会把这份示例复制成 config.json",
                "_comment_web_port": "面板端口",
                "web_port": 5002,
                "ob_server_port": 8100,
                "unknown_key": {"nested": True},
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    store = ConfigStore(str(path), generate=False)

    assert store.settings.WEB_PORT == 5002
    assert store.settings.OB_SERVER_PORT == 8100
    assert store.read_raw() == {"web_port": 5002, "ob_server_port": 8100}


def test_generated_example_matches_the_field_table():
    result = subprocess.run(
        [sys.executable, GENERATOR, "--check"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        cwd=REPO_ROOT,
        timeout=120,
    )

    assert result.returncode == 0, result.stdout + result.stderr


def test_flag_rejects_anything_but_true_false():
    """开关只认明确的真假写法：``"false"`` 不能因为是非空字符串就当成真。"""
    assert fields.clean_field("isolated_desktop", "false").value is False
    assert fields.clean_field("isolated_desktop", "TRUE").value is True
    assert fields.clean_field("isolated_desktop", 0).value is False

    with pytest.raises(fields.ConfigError):
        fields.clean_field("isolated_desktop", "也许", strict=True)


def test_flag_falls_back_to_the_declared_default_when_loading():
    """读文件时坏值退回**声明的默认值**（isolated_desktop 默认是开），并带上原因。"""
    cleaned = fields.clean_field("isolated_desktop", "maybe")

    assert cleaned.value is True
    assert cleaned.warnings
    assert "isolated_desktop" in cleaned.warnings[0]
    assert "已按开处理" in cleaned.warnings[0]


def test_numbers_are_range_checked_and_never_fall_back_silently():
    with pytest.raises(fields.ConfigError):
        fields.clean_field("web_port", 0, strict=True)
    with pytest.raises(fields.ConfigError):
        fields.clean_field("ob_server_port", 70000, strict=True)
    with pytest.raises(fields.ConfigError):
        fields.clean_field("wx_poll_seconds", "abc", strict=True)

    cleaned = fields.clean_field("web_port", "abc")

    assert cleaned.value == 4950
    assert cleaned.warnings
    assert "web_port" in cleaned.warnings[0]


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("web_port", 65535.9),
        ("ob_server_port", 1.1),
        ("ob_heartbeat_seconds", 0.9),
        ("ob_heartbeat_seconds", False),
        ("log_backup_count", True),
        ("log_backup_count", 3.5),
        ("log_max_mb", 2.5),
        ("wx_backfill_seconds", float("inf")),
        ("wx_poll_seconds", "NaN"),
        ("wx_poll_seconds", float("inf")),
        ("wx_poll_seconds", True),
        ("web_public_host", "example.invalid:4950"),
        ("web_public_host", "127.0.0.1:4950"),
        ("web_public_host", "[::1]:4950"),
        ("web_public_host", "not::ipv6"),
        ("web_public_host", "[host]"),
        ("web_public_host", "256.0.0.1"),
        ("isolated_desktop_name", "  dEfAuLt "),
        ("isolated_desktop_name", "WINLOGON"),
        ("isolated_desktop_name", "Disconnect"),
        ("isolated_desktop_name", "a\\b"),
        ("isolated_desktop_name", "a\0b"),
        ("isolated_desktop_name", " "),
    ],
)
def test_invalid_field_warns_on_load_and_cannot_be_saved(tmp_path, key, value):
    cleaned = fields.clean_field(key, value)
    assert cleaned.value == fields.default_of(key)
    assert key in cleaned.warnings[0]
    path = tmp_path / "config.json"
    store = ConfigStore(str(path), generate=False)
    with pytest.raises(fields.ConfigError):
        store.update({key: value})
    assert not path.exists()


def test_accepted_number_and_host_forms():
    for key, value, expected in (
        ("web_port", 65535.0, 65535),
        ("ob_server_port", " 7999 ", 7999),
        ("ob_heartbeat_seconds", "0", 0),
        ("ob_heartbeat_seconds", 5, 5),
        ("log_backup_count", "20", 20),
        ("wx_poll_seconds", "0.1", 0.1),
        ("web_public_host", "example.invalid", "example.invalid"),
        ("web_public_host", "192.0.2.1", "192.0.2.1"),
        ("web_public_host", "[2001:db8::1]", "2001:db8::1"),
        ("web_public_host", "2001:db8::1", "2001:db8::1"),
        ("isolated_desktop_name", "FlandoraSandbox2", "FlandoraSandbox2"),
    ):
        assert fields.clean_field(key, value, strict=True).value == expected


def test_group_map_rejects_other_types_in_strict_mode():
    assert fields.clean_field("group_name_map", None).value == {}
    assert fields.clean_field("group_name_map", {"123@chatroom": "群"}).value == {
        "123@chatroom": "群"
    }

    with pytest.raises(fields.ConfigError):
        fields.clean_field("group_name_map", ["不是对象"], strict=True)

    cleaned = fields.clean_field("group_name_map", "123@chatroom=群")

    assert cleaned.value == {}
    assert cleaned.warnings


def test_unknown_keys_are_reported_back(tmp_path):
    """拼错的键名不静默消失：回包里能拿到，warnings 里也留一句。"""
    store = ConfigStore(str(tmp_path / "config.json"), generate=False)

    result = store.update({"web_port": 5001, "web_prt": 5002})

    assert result.ignored_keys == ("web_prt",)
    assert any("web_prt" in text for text in result.settings.warnings)
    assert "web_prt" not in store.read_raw()


def test_saving_the_same_value_does_not_ask_for_a_restart(tmp_path):
    """同值再存一次不算改动，别又弹「改后需重启」。"""
    store = ConfigStore(str(tmp_path / "config.json"), generate=False)

    first = store.update({"web_port": 5100})
    second = store.update({"web_port": 5100})

    assert first.restart_required == ("web_port",)
    assert second.restart_required == ()


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-q"]))
