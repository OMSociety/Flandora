"""测试发送候选：会话类型只来自可靠标识，未知不猜。"""

from types import SimpleNamespace

from flandora import config, ob_ids
from flandora.webui.api import contacts


def _candidate(result, name):
    return next(item for item in result["contacts"] if item["name"] == name)


def test_history_candidates_recover_type_from_original_handle(isolated_ids, monkeypatch):
    monkeypatch.setattr(contacts.deps, "store", lambda: None)
    for handle, name, expected in (
        ("history@chatroom", "历史群", "group"),
        ("wxid_history", "历史联系人", "private"),
    ):
        oid = ob_ids.contact_id(handle)
        ob_ids.remember_name(oid, name)
        assert _candidate(contacts.api_contacts(), name) == {
            "id": str(oid),
            "name": name,
            "kind": expected,
        }


def test_history_candidate_with_unknown_type_is_explicit(isolated_ids, monkeypatch):
    monkeypatch.setattr(contacts.deps, "store", lambda: None)
    ob_ids.remember_name(401, "无原标识")
    assert _candidate(contacts.api_contacts(), "无原标识")["kind"] == "unknown"


def test_roster_and_explicit_mapping_keep_their_session_type(
    isolated_ids, monkeypatch, saved_config
):
    saved_config.update({"group_name_map": {"mapped@chatroom": "映射群"}})
    assert config.GROUP_NAME_MAP == {"mapped@chatroom": "映射群"}
    store = SimpleNamespace(
        groups=lambda: [{"username": "roster@chatroom", "name": "名册群"}],
        contacts=lambda: [{"username": "wxid_roster", "name": "名册联系人"}],
    )
    monkeypatch.setattr(contacts.deps, "store", lambda: store)
    for handle, name in (
        ("mapped@chatroom", "映射群"),
        ("roster@chatroom", "名册群"),
        ("wxid_roster", "名册联系人"),
    ):
        ob_ids.remember_name(ob_ids.contact_id(handle), name)

    result = contacts.api_contacts()
    assert _candidate(result, "映射群")["kind"] == "group"
    assert _candidate(result, "名册群")["kind"] == "group"
    assert _candidate(result, "名册联系人")["kind"] == "private"
