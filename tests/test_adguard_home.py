"""AdGuard Home 同步补丁回归测试。

覆盖三块：
1. 配置层：默认段存在 + v1/v2 迁移时 adguard.password 会被加密且可解密；
2. 服务层：地址规范化、启用判定、域名/IP 过滤、未启用时的同步失败语义；
3. 状态文件：同步清单读写往返（使用临时路径，不触碰真实 cache）。
"""
import copy
import json

import pytest

from app.config import CURRENT_SCHEMA_VERSION, DEFAULT_CONFIG
from app.services.adguard_service import AdGuardHomeService, _normalize_base_url
from app.utils.secret_crypto import decrypt_secret


# ==================== 配置层 ====================


def test_default_config_has_adguard_section():
    adguard = DEFAULT_CONFIG.get("adguard")
    assert isinstance(adguard, dict)
    assert adguard["enabled"] is False
    assert adguard["host"] == ""
    assert adguard["username"] == ""
    assert adguard["password"] == ""
    assert adguard["verify_tls"] is True
    # 每域名同步 IP 数固定为 1；键位保留以兼容旧配置与 schema
    assert adguard["multi_ip"] == 1
    # schema 版本未被破坏
    assert CURRENT_SCHEMA_VERSION == 3


def test_migrate_v1_to_v2_encrypts_adguard_password():
    from app.config import _migrate_v1_to_v2

    data = copy.deepcopy(DEFAULT_CONFIG)
    data.pop("schema_version", None)
    data["adguard"] = {
        "enabled": True,
        "host": "http://127.0.0.1:3000",
        "username": "admin",
        "password": "plain-v1-pass",
        "verify_tls": True,
        "multi_ip": 3,
    }

    migrated = _migrate_v1_to_v2(data)
    stored = migrated["adguard"]["password"]

    assert stored != "plain-v1-pass"
    assert decrypt_secret(stored) == "plain-v1-pass"


def test_migrate_v2_to_v3_encrypts_adguard_password_and_keeps_other_fields():
    from app.config import _migrate_v2_to_v3

    data = copy.deepcopy(DEFAULT_CONFIG)
    data["schema_version"] = 2
    data["adguard"] = {
        "enabled": True,
        "host": "https://adguard.lan",
        "username": "admin",
        "password": "plain-v2-pass",
        "verify_tls": False,
        "multi_ip": 2,
    }

    migrated = _migrate_v2_to_v3(data)
    adguard = migrated["adguard"]

    assert adguard["password"] != "plain-v2-pass"
    assert decrypt_secret(adguard["password"]) == "plain-v2-pass"
    assert adguard["host"] == "https://adguard.lan"
    assert adguard["verify_tls"] is False
    assert adguard["multi_ip"] == 2


def test_migrate_v2_to_v3_is_idempotent_for_adguard_password():
    from app.config import _migrate_v2_to_v3

    data = copy.deepcopy(DEFAULT_CONFIG)
    data["schema_version"] = 2
    data["adguard"] = dict(DEFAULT_CONFIG["adguard"], password="re-migrate-pass")

    first = _migrate_v2_to_v3(data)
    first["schema_version"] = 2
    second = _migrate_v2_to_v3(copy.deepcopy(first))

    assert decrypt_secret(second["adguard"]["password"]) == "re-migrate-pass"


def test_migrate_v2_to_v3_tolerates_missing_adguard_section():
    from app.config import _migrate_v2_to_v3

    data = copy.deepcopy(DEFAULT_CONFIG)
    data["schema_version"] = 2
    data.pop("adguard", None)

    migrated = _migrate_v2_to_v3(data)

    assert "adguard" not in migrated or migrated["adguard"] in ({}, None)


# ==================== 服务层 ====================


def test_normalize_base_url():
    assert _normalize_base_url("") == ""
    assert _normalize_base_url("adguard.lan:3000") == "http://adguard.lan:3000"
    assert _normalize_base_url("https://adguard.lan/") == "https://adguard.lan"
    assert _normalize_base_url("  http://10.0.0.2:80  ") == "http://10.0.0.2:80"


def test_service_is_enabled_requires_complete_credentials(tmp_path):
    state = str(tmp_path / "state.json")

    disabled = AdGuardHomeService("", "admin", "pass", state_path=state)
    try:
        assert disabled.is_enabled is False
    finally:
        disabled.close()

    no_user = AdGuardHomeService("http://127.0.0.1:3000", "", "pass", state_path=state)
    try:
        assert no_user.is_enabled is False
    finally:
        no_user.close()

    ready = AdGuardHomeService("http://127.0.0.1:3000", "admin", "pass", state_path=state)
    try:
        assert ready.is_enabled is True
        assert ready.base_url == "http://127.0.0.1:3000"
    finally:
        ready.close()


def test_normalize_hosts_filters_invalid_entries(tmp_path):
    service = AdGuardHomeService(
        "http://127.0.0.1:3000", "admin", "pass", state_path=str(tmp_path / "state.json")
    )
    try:
        hosts = [
            {"domain": "Tracker.Example.COM.", "ip": "1.1.1.1"},
            {"domain": "tracker.example.com", "ip": "2.2.2.2"},
            {"domain": "tracker.example.com", "ip": "2.2.2.2"},
            {"domain": "bad domain", "ip": "3.3.3.3"},
            {"domain": "ok.example.com", "ip": "not-an-ip"},
            {"domain": "", "ip": "4.4.4.4"},
            "not-a-dict",
        ]

        normalized = service._normalize_hosts(hosts)

        assert normalized["tracker.example.com"] == {"1.1.1.1", "2.2.2.2"}
        assert "ok.example.com" not in normalized
        assert len(service.last_warnings) == 2
    finally:
        service.close()


def test_multi_ip_is_fixed_to_one_and_not_configurable(tmp_path):
    """multi_ip 入参已失效：无论传多少，服务固定按每域名 1 条记录处理。"""
    service = AdGuardHomeService(
        "http://127.0.0.1:3000",
        "admin",
        "pass",
        state_path=str(tmp_path / "state.json"),
        multi_ip=10,
    )
    hosts = [{"domain": "a.example.com", "ip": "1.1.1.1"}]
    try:
        assert service._multi_ip == 1
        assert service._expand_multi_ip(hosts) is hosts
        assert service._expand_multi_ip([]) == []
    finally:
        service.close()


def test_sync_writes_only_one_record_per_domain(tmp_path, monkeypatch):
    """单域名只写入 1 条 A 记录，重复同步不会追加第二条。"""
    service = AdGuardHomeService(
        "http://127.0.0.1:3000",
        "admin",
        "pass",
        state_path=str(tmp_path / "state.json"),
        multi_ip=5,
    )
    remote: list[dict] = []
    added: list[tuple[str, str]] = []

    def fake_add(domain, answer):
        added.append((domain, answer))
        remote.append({"domain": domain, "answer": answer})
        return True

    monkeypatch.setattr(service, "_ensure_login", lambda: None)
    monkeypatch.setattr(service, "_list_rewrites", lambda: [dict(item) for item in remote])
    monkeypatch.setattr(service, "_add", fake_add)
    monkeypatch.setattr(service, "_delete", lambda domain, answer: True)

    hosts = [{"domain": "a.example.com", "ip": "1.1.1.1"}]
    try:
        assert service.sync_hosts_to_dns(hosts) is True
        assert added == [("a.example.com", "1.1.1.1")]
        assert service.last_sync_count == 1

        added.clear()
        assert service.sync_hosts_to_dns(hosts) is True
        assert added == []
        assert [item["answer"] for item in remote] == ["1.1.1.1"]
    finally:
        service.close()


def test_status_and_save_do_not_expose_multi_ip(monkeypatch):
    """/status 不再暴露该字段，/save 忽略请求体里的 multi_ip 且不写入配置。"""
    from app.routes import adguard as adguard_routes

    class Config:
        def __init__(self):
            self._data = {
                "adguard": {
                    "enabled": False,
                    "host": "",
                    "username": "",
                    "password": "",
                    "verify_tls": True,
                    "multi_ip": 3,
                }
            }

        def get(self, key, default=None):
            section, field = key.split(".")
            return self._data.get(section, {}).get(field, default)

        def set(self, key, value):
            section, field = key.split(".")
            self._data.setdefault(section, {})[field] = value

        def save(self):
            pass

    fake_config = Config()
    monkeypatch.setattr(adguard_routes, "config", fake_config)

    status = adguard_routes.get_status(session={})
    assert "multi_ip" not in status

    result = adguard_routes.save_config(
        {
            "enabled": False,
            "host": "",
            "username": "",
            "verify_tls": True,
            "multi_ip": 9,
        },
        session={},
        _csrf=None,
    )
    assert result["success"] is True
    # 旧配置键原样保留，请求体的 multi_ip 被丢弃
    assert fake_config.get("adguard.multi_ip") == 3


def test_sync_hosts_to_dns_fails_when_not_enabled(tmp_path):
    service = AdGuardHomeService("", "", "", state_path=str(tmp_path / "state.json"))
    try:
        assert service.sync_hosts_to_dns([]) is False
        assert "未启用" in service.last_sync_error
        assert service.last_sync_count == 0
    finally:
        service.close()


# ==================== 状态文件 ====================


def test_state_file_roundtrip(tmp_path):
    state_path = tmp_path / "adguard_synced.json"
    service = AdGuardHomeService(
        "http://127.0.0.1:3000", "admin", "pass", state_path=str(state_path)
    )
    try:
        entries = {("a.example.com", "1.1.1.1"), ("b.example.com", "2.2.2.2")}
        service._save_state(entries)

        payload = json.loads(state_path.read_text(encoding="utf-8"))
        assert len(payload["entries"]) == 2
        assert payload["updated_at"]

        loaded = service._load_state()
        restored = {(i["domain"], i["answer"]) for i in loaded["entries"]}
        assert restored == entries
    finally:
        service.close()


def test_load_state_recovers_from_corrupted_file(tmp_path):
    state_path = tmp_path / "adguard_synced.json"
    state_path.write_text("{not-json", encoding="utf-8")
    service = AdGuardHomeService(
        "http://127.0.0.1:3000", "admin", "pass", state_path=str(state_path)
    )
    try:
        assert service._load_state() == {}
    finally:
        service.close()


# ==================== 审计加固回归 ====================


def test_disabled_adguard_blocks_records_sync_and_delete_while_allowing_test(monkeypatch):
    """开关关闭时拒绝 /records、/sync、/delete-record，但允许 /test 预测试连接。"""
    from app.routes import adguard as adguard_routes

    class FakeConfig:
        def __init__(self):
            self._data = {
                "adguard": {
                    "enabled": False,
                    "host": "http://127.0.0.1:3000",
                    "username": "admin",
                    "password": "plain-password",
                    "verify_tls": True,
                }
            }

        def get(self, key, default=None):
            section, field = key.split(".")
            return self._data.get(section, {}).get(field, default)

    monkeypatch.setattr(adguard_routes, "config", FakeConfig())

    assert adguard_routes.get_adguard_service() is None
    assert adguard_routes.get_records(session={})["success"] is False
    assert adguard_routes.sync_dns([{"domain": "a.example.com", "ip": "1.1.1.1"}], session={}, _csrf=None)["success"] is False
    assert adguard_routes.delete_record({"domain": "a.example.com", "answer": "1.1.1.1"}, session={}, _csrf=None)["success"] is False

    # /test 通过 require_enabled=False 仍可创建服务进行预检
    closed = {"flag": False}

    class DummyService:
        is_enabled = True

        def test_connection(self):
            return True, "ok"

        def close(self):
            closed["flag"] = True

    monkeypatch.setattr(adguard_routes, "AdGuardHomeService", lambda **kw: DummyService())
    res = adguard_routes.test_connection({}, session={}, _csrf=None)
    assert res == {"success": True, "message": "ok"}
    assert closed["flag"] is True


def test_normalize_host_supports_ipv6_subpath_and_rejects_invalid_inputs(monkeypatch):
    """地址规范化支持 IPv6 与反代路径，非法协议/端口返回明确错误而非 500。"""
    from app.routes import adguard as adguard_routes

    assert adguard_routes._normalize_host("") == ""
    assert adguard_routes._normalize_host("http://[::1]:3000/") == "http://[::1]:3000"
    assert adguard_routes._normalize_host("https://[fd00::1]:443/adguard/") == "https://[fd00::1]/adguard"
    assert adguard_routes._normalize_host("192.168.1.10:3003") == "http://192.168.1.10:3003"

    for bad in ("http://192.168.1.1:abc", "http://192.168.1.1:99999", "ftp://192.168.1.1"):
        with pytest.raises(ValueError):
            adguard_routes._normalize_host(bad)

        save_res = adguard_routes.save_config(
            {"enabled": True, "host": bad, "username": "admin", "password": "pw"},
            session={},
            _csrf=None,
        )
        assert save_res["success"] is False
        test_res = adguard_routes.test_connection(
            {"host": bad, "username": "admin", "password": "pw"},
            session={},
            _csrf=None,
        )
        assert test_res["success"] is False


def test_incomplete_credentials_do_not_instantiate_httpx_client(tmp_path):
    """缺少用户名或密码时不创建 httpx.Client，避免连接池泄漏。"""
    service = AdGuardHomeService(
        "http://127.0.0.1:3000", "", "pass", state_path=str(tmp_path / "state.json")
    )
    assert service.is_enabled is False
    assert service._client is None


def test_sync_normalizes_case_and_ipv6_on_readback_and_excludes_missing_from_state(tmp_path, monkeypatch):
    """回读校验规范化大小写与 IPv6 格式，且未生效条目不写入本地受管清单。"""
    state_path = tmp_path / "state.json"
    service = AdGuardHomeService(
        "http://127.0.0.1:3000", "admin", "pass", state_path=str(state_path)
    )
    remote: list[dict] = []

    def fake_add(domain, answer):
        if domain == "fail.example.com":
            return False
        # 模拟服务端返回大写域名与非压缩 IPv6
        if ":" in answer:
            remote.append({"domain": domain.upper() + ".", "answer": "2606:4700:0000:0000:0000:0000:0000:0001"})
        else:
            remote.append({"domain": domain.upper(), "answer": answer})
        return True

    monkeypatch.setattr(service, "_ensure_login", lambda: None)
    monkeypatch.setattr(service, "_list_rewrites", lambda: [dict(item) for item in remote])
    monkeypatch.setattr(service, "_add", fake_add)
    monkeypatch.setattr(service, "_delete", lambda d, a: True)

    try:
        # 场景 1：IPv6 + 大写回读成功
        ok = service.sync_hosts_to_dns([{"domain": "v6.example.com", "ip": "2606:4700::0001"}])
        assert ok is True
        assert service.last_sync_count == 1

        # 场景 2：部分写入失败时，仅记录已生效条目，不把 missing 写入 state
        ok2 = service.sync_hosts_to_dns([
            {"domain": "ok.example.com", "ip": "1.1.1.1"},
            {"domain": "fail.example.com", "ip": "2.2.2.2"},
        ])
        assert ok2 is False
        assert service.last_sync_count == 1
        saved = json.loads(state_path.read_text(encoding="utf-8"))
        saved_pairs = {(i["domain"], i["answer"]) for i in saved["entries"]}
        assert ("ok.example.com", "1.1.1.1") in saved_pairs
        assert ("fail.example.com", "2.2.2.2") not in saved_pairs
    finally:
        service.close()


def test_settings_update_config_hints_adguard_dedicated_endpoint():
    """通用配置接口拒绝 adguard 节并提示使用 /api/adguard/save。"""
    import asyncio
    from fastapi import HTTPException
    from app.routes import settings as settings_route

    with pytest.raises(HTTPException) as exc_info:
        asyncio.run(
            settings_route.update_config(
                {"adguard": {"enabled": True}},
                session={"username": "admin"},
                _csrf=None,
            )
        )
    assert exc_info.value.status_code == 400
    assert "/api/adguard/save" in str(exc_info.value.detail)


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))
