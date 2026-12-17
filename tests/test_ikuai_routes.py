from copy import deepcopy
from unittest.mock import Mock

import pytest

from app.routes import ikuai


@pytest.fixture
def settings(monkeypatch):
    class Config:
        def __init__(self):
            self._data = {"ikuai": {"enabled": True, "host": "https://router.test",
                "api_version": "v4", "token": "encrypted:saved", "verify_tls": False}}

        def get(self, key, default=None):
            section, field = key.split(".")
            return self._data.get(section, {}).get(field, default)

        def set(self, key, value):
            section, field = key.split(".")
            self._data.setdefault(section, {})[field] = value

        def save(self):
            pass

    config = Config()
    factory = Mock()
    factory.return_value.test_connection.return_value = (True, "connected")
    monkeypatch.setattr(ikuai, "config", config)
    monkeypatch.setattr(ikuai, "create_ikuai_service", factory)
    monkeypatch.setattr(ikuai, "encrypt_secret", lambda x: "encrypted:" + x)
    monkeypatch.setattr(ikuai, "decrypt_secret", lambda x: x.removeprefix("encrypted:"))
    return config, factory


def test_token_is_encrypted_masked_and_preserved(settings):
    config, factory = settings
    assert ikuai.save_config({"enabled": True, "host": "router.test", "api_version": "v4",
                              "token": "new-token", "verify_tls": False})["success"]
    assert config.get("ikuai.token") == "encrypted:new-token"
    assert ikuai.get_status()["token"] == "********"
    assert factory.call_args.kwargs["token"] == "new-token"
    assert factory.call_args.kwargs["host"] == "https://router.test"
    assert ikuai.save_config({"enabled": True, "host": "router.test", "token": "********"})["success"]
    assert config.get("ikuai.token") == "encrypted:new-token"
    assert factory.call_args.kwargs["token"] == "new-token"


def test_test_connection_uses_saved_token(settings):
    _, factory = settings
    assert ikuai.test_connection({"enabled": True, "token": "********"})["success"]
    assert factory.call_args.kwargs["token"] == "saved"
    assert factory.call_args.kwargs["verify_tls"] is False


def test_http_v4_is_rejected_without_changing_config(settings):
    config, factory = settings
    before = deepcopy(config._data)
    assert not ikuai.save_config({"enabled": True, "api_version": "v4", "host": "http://router.test"})["success"]
    assert config._data == before
    factory.assert_not_called()


def test_read_error_is_not_empty_success(settings):
    _, factory = settings
    factory.return_value.get_dns_records.side_effect = ValueError("failed")
    assert not ikuai.get_records()["success"]
    factory.return_value.close.assert_called_once()


def test_immediate_sync_returns_specific_failure_reason(settings, monkeypatch):
    from app.services.cfst_service import cfst_service

    _, factory = settings
    service = factory.return_value
    service.sync_hosts_to_dns.return_value = False
    service.last_sync_error = "爱快 DNS 接口未返回完整规则，请检查固件的分页支持"
    monkeypatch.setattr(cfst_service, "get_cached_results", lambda: {"https://a.test/announce": "192.0.2.1"})
    result = ikuai.sync_now()
    assert not result["success"]
    assert service.last_sync_error in result["message"]
    service.close.assert_called_once()


def test_automatic_pipeline_uses_decrypted_v4_credentials(settings, monkeypatch):
    from app.pipelines import hosts_pipeline

    config, factory = settings
    monkeypatch.setattr(hosts_pipeline, "config", config)
    monkeypatch.setattr(hosts_pipeline, "create_ikuai_service", factory)
    monkeypatch.setattr(hosts_pipeline, "decrypt_secret", lambda x: x.removeprefix("encrypted:"))
    assert hosts_pipeline.HostsPipeline._create_ikuai_service() is factory.return_value
    assert factory.call_args.kwargs["api_version"] == "v4"
    assert factory.call_args.kwargs["token"] == "saved"
    assert factory.call_args.kwargs["verify_tls"] is False


def test_v4_can_save_disabled_with_empty_host(settings):
    config, factory = settings
    result = ikuai.save_config({"enabled": False, "api_version": "v4", "host": ""})
    assert result["success"]
    assert config.get("ikuai.enabled") is False
    assert config.get("ikuai.host") == ""
    factory.assert_not_called()


def test_v4_test_connection_reports_missing_host_first(settings):
    config, factory = settings
    config.set("ikuai.host", "")
    result = ikuai.test_connection({"enabled": True, "api_version": "v4", "host": ""})
    assert not result["success"]
    assert "地址" in result["message"]
    factory.assert_not_called()


def test_invalid_v4_config_is_handled_without_raising(settings, monkeypatch):
    from app.pipelines import hosts_pipeline

    config, factory = settings
    factory.side_effect = ValueError("爱快 4.0 需要 HTTPS 管理地址")
    assert ikuai._get_ikuai_service() is None
    assert not ikuai.get_records()["success"]

    monkeypatch.setattr(hosts_pipeline, "config", config)
    monkeypatch.setattr(hosts_pipeline, "create_ikuai_service", factory)
    monkeypatch.setattr(hosts_pipeline, "decrypt_secret", lambda x: x.removeprefix("encrypted:"))
    assert hosts_pipeline.HostsPipeline._create_ikuai_service() is None


def test_disabled_service_is_closed_on_init_skip(settings, monkeypatch):
    from app.pipelines import hosts_pipeline

    config, factory = settings
    factory.return_value.is_enabled = False
    assert ikuai._get_ikuai_service() is None
    factory.return_value.close.assert_called_once()

    factory.return_value.close.reset_mock()
    monkeypatch.setattr(hosts_pipeline, "config", config)
    monkeypatch.setattr(hosts_pipeline, "create_ikuai_service", factory)
    monkeypatch.setattr(hosts_pipeline, "decrypt_secret", lambda x: x.removeprefix("encrypted:"))
    assert hosts_pipeline.HostsPipeline._create_ikuai_service() is None
    factory.return_value.close.assert_called_once()


def test_sync_now_closes_service_on_exception(settings, monkeypatch):
    from app.services.cfst_service import cfst_service

    _, factory = settings
    service = factory.return_value
    service.sync_hosts_to_dns.side_effect = RuntimeError("boom")
    monkeypatch.setattr(cfst_service, "get_cached_results", lambda: {"https://a.test/announce": "192.0.2.1"})
    result = ikuai.sync_now()
    assert not result["success"]
    service.close.assert_called_once()


def test_save_config_preserves_unchanged_password_without_reencrypting(settings, monkeypatch):
    config, _ = settings
    config.set("ikuai.password", "encrypted:old-pass")
    encrypt_calls = []
    monkeypatch.setattr(ikuai, "encrypt_secret", lambda x: encrypt_calls.append(x) or ("encrypted:" + x))

    result = ikuai.save_config({
        "enabled": False,
        "api_version": "v4",
        "host": "https://router.test",
        "token": "********",
    })
    assert result["success"]
    assert encrypt_calls == []
    assert config.get("ikuai.password") == "encrypted:old-pass"
