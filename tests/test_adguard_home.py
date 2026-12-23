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
    assert adguard["multi_ip"] == 3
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


def test_expand_multi_ip_returns_input_when_disabled(tmp_path):
    service = AdGuardHomeService(
        "http://127.0.0.1:3000",
        "admin",
        "pass",
        state_path=str(tmp_path / "state.json"),
        multi_ip=1,
    )
    hosts = [{"domain": "a.example.com", "ip": "1.1.1.1"}]
    try:
        assert service._expand_multi_ip(hosts) is hosts
        assert service._expand_multi_ip([]) == []
    finally:
        service.close()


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


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))
