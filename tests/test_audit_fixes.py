import asyncio
import io
import json
import os
import stat
import tarfile
import zipfile
from pathlib import Path
from unittest.mock import Mock

import pytest
from fastapi import HTTPException


# ==================== 1. Settings & Auth ====================


def test_settings_update_config_blocks_dedicated_sections_and_unknown_app_keys(monkeypatch):
    from app.routes import settings as settings_route

    saved = {}

    class FakeConfig:
        def __init__(self):
            self.data = {"auth": {"username": "admin"}, "app": {"debug": False}}

        def get(self, key, default=None):
            parts = key.split(".")
            cur = self.data
            for p in parts:
                if not isinstance(cur, dict) or p not in cur:
                    return default
                cur = cur[p]
            return cur

        def set(self, key, value):
            parts = key.split(".")
            cur = self.data
            for p in parts[:-1]:
                cur = cur.setdefault(p, {})
            cur[parts[-1]] = value

        def update(self, payload):
            for k, v in payload.items():
                if isinstance(v, dict) and isinstance(self.data.get(k), dict):
                    self.data[k].update(v)
                else:
                    self.data[k] = v

        def save(self):
            saved["count"] = saved.get("count", 0) + 1

    cfg = FakeConfig()
    monkeypatch.setattr(settings_route, "config", cfg)
    session = {"username": "admin"}

    # 禁止通过通用配置接口修改 hosts.target_path 或凭据类配置节
    for forbidden_section in ("hosts", "downloaders", "backup", "notify", "ikuai", "mihosts", "cfst", "scheduler"):
        with pytest.raises(HTTPException) as exc:
            asyncio.run(settings_route.update_config({forbidden_section: {"target_path": "/tmp/pwn"}}, session=session))
        assert exc.value.status_code == 400

    # 禁止修改不受允许的 app 字段
    with pytest.raises(HTTPException) as exc:
        asyncio.run(settings_route.update_config({"app": {"version": "9.9.9"}}, session=session))
    assert exc.value.status_code == 400

    # 允许更新 auth.username 与安全 app 开关
    resp = asyncio.run(
        settings_route.update_config(
            {"auth": {"username": "kowming"}, "app": {"https_proxy": True}},
            session=session,
        )
    )
    assert resp["success"] is True
    assert cfg.get("auth.username") == "kowming"
    assert cfg.get("app.https_proxy") is True
    assert saved["count"] == 1


def test_settings_mask_passwords_keeps_empty_values():
    from app.routes.settings import _mask_passwords

    masked = _mask_passwords(
        {
            "ikuai": {"password": "", "token": "enc:secret", "username": "admin"},
            "mihosts": {"token": None},
            "backup": {"webdav_password": "enc:abc"},
        }
    )
    assert masked["ikuai"]["password"] == ""
    assert masked["ikuai"]["token"] == "********"
    assert masked["ikuai"]["username"] == "admin"
    assert masked["mihosts"]["token"] is None
    assert masked["backup"]["webdav_password"] == "********"


def test_change_password_preserves_updated_username_and_revokes_both(monkeypatch):
    from app.routes import settings as settings_route

    class FakeConfig:
        def __init__(self):
            self.data = {
                "auth": {
                    "username": "newadmin",
                    "password_hash": "oldhash",
                    "password_salt": "oldsalt",
                }
            }

        def get(self, key, default=None):
            section, field = key.split(".")
            return self.data.get(section, {}).get(field, default)

        def save(self):
            pass

    cfg = FakeConfig()
    marked = {}
    revoked_users = []

    monkeypatch.setattr(settings_route, "config", cfg)
    monkeypatch.setattr(settings_route, "get_auth_state", lambda: "INITIALIZED")
    monkeypatch.setattr(settings_route, "verify_password", lambda pw, h, s: pw == "OldPass123")
    monkeypatch.setattr(settings_route, "hash_password", lambda pw: ("newhash", "newsalt"))
    monkeypatch.setattr(settings_route, "get_admin_reset_key", Mock(side_effect=ValueError("unset")))
    monkeypatch.setattr(
        settings_route,
        "mark_auth_initialized",
        lambda u, h, s, rkh, rth: marked.update({"username": u, "hash": h, "salt": s}),
    )
    monkeypatch.setattr(
        settings_route,
        "revoke_user_sessions",
        lambda u: revoked_users.append(u) or 1,
    )

    class Req:
        old_password = "OldPass123"
        new_password = "NewPass456"

    resp = asyncio.run(settings_route.change_password(Req(), session={"username": "admin"}))
    assert resp["success"] is True
    assert marked["username"] == "newadmin"
    assert set(revoked_users) == {"admin", "newadmin"}


def test_config_migration_v2_to_v3_encrypts_ikuai_and_mihosts_tokens(monkeypatch):
    from app.config import ConfigMigration
    import app.utils.secret_crypto as secret_crypto

    monkeypatch.setattr(secret_crypto, "encrypt_secret", lambda v: f"enc:{v}")
    data = {
        "schema_version": 2,
        "ikuai": {"token": "plain-ikuai-tok", "password": "enc:already"},
        "mihosts": {"token": "plain-mi-tok"},
    }
    migrated = ConfigMigration.migrate(data)
    assert migrated["schema_version"] == 3
    assert migrated["ikuai"]["token"] == "enc:plain-ikuai-tok"
    assert migrated["ikuai"]["password"] == "enc:already"
    assert migrated["mihosts"]["token"] == "enc:plain-mi-tok"


def test_login_failure_table_prunes_overflow(monkeypatch):
    from app import auth

    monkeypatch.setattr(auth, "_LOGIN_FAILURES_MAX_IPS", 5)
    with auth._login_lock:
        auth._login_failures.clear()
    try:
        for i in range(12):
            auth.record_login_failure(f"10.0.0.{i}")
        with auth._login_lock:
            assert len(auth._login_failures) <= 6  # <= max + 1 for current insertion
    finally:
        with auth._login_lock:
            auth._login_failures.clear()


# ==================== 2. Downloaders ====================


def test_clients_update_preserves_existing_secrets_on_none_and_mask(monkeypatch):
    from app.services import clients_service as cs_mod

    store = [
        {
            "id": "abc12345",
            "enabled": True,
            "name": "qB-1",
            "type": "qbittorrent",
            "host": "http://192.168.1.10",
            "port": 8080,
            "username": "admin",
            "password": "enc:real-password",
            "apikey": "enc:real-apikey",
        }
    ]
    svc = cs_mod.ClientsService()
    monkeypatch.setattr(svc, "_get_items", lambda: [item.copy() for item in store])
    monkeypatch.setattr(svc, "_save_items", lambda items: (store.clear(), store.extend(items)))
    monkeypatch.setattr(cs_mod, "encrypt_secret", lambda v: f"enc:{v}" if v and not v.startswith("enc:") else v)

    # 省略 password/apikey（None）时必须保留原密文
    updated = svc.update_client(client_id="abc12345", name="qB-Renamed", password=None, apikey=None)
    assert updated["name"] == "qB-Renamed"
    assert updated["password"] == "enc:real-password"
    assert updated["apikey"] == "enc:real-apikey"

    # 传入脱敏占位 ******** 时也必须保留原密文
    updated2 = svc.update_client(client_id="abc12345", password="********", apikey="********")
    assert updated2["password"] == "enc:real-password"
    assert updated2["apikey"] == "enc:real-apikey"

    # 传入新密码时加密更新
    updated3 = svc.update_client(client_id="abc12345", password="new-password")
    assert updated3["password"] == "enc:new-password"
    assert updated3["apikey"] == "enc:real-apikey"


def test_clients_find_by_key_matches_normalized_scheme_and_rejects_update_duplicate(monkeypatch):
    from app.services import clients_service as cs_mod

    store = [
        {
            "id": "id1",
            "enabled": True,
            "name": "qB-1",
            "type": "qbittorrent",
            "host": "http://192.168.1.10",
            "port": 8080,
            "username": "u",
            "password": "enc:p1",
        },
        {
            "id": "id2",
            "enabled": True,
            "name": "qB-2",
            "type": "qbittorrent",
            "host": "http://192.168.1.20",
            "port": 8080,
            "username": "u",
            "password": "enc:p2",
        },
    ]
    svc = cs_mod.ClientsService()
    monkeypatch.setattr(svc, "_get_items", lambda: [item.copy() for item in store])
    monkeypatch.setattr(svc, "_save_items", lambda items: (store.clear(), store.extend(items)))

    # 不带协议查询也能命中带协议的存储项
    found = svc._find_by_key("qbittorrent", "192.168.1.10", 8080)
    assert found is not None and found[1]["id"] == "id1"

    # 更新为与另一个客户端相同的 type+host+port 应报错
    with pytest.raises(ValueError, match="已存在"):
        svc.update_client(client_id="id2", host="192.168.1.10", port=8080)


def test_clients_test_by_config_reuses_saved_credentials_via_client_id(monkeypatch):
    from app.services import clients_service as cs_mod
    from app.services import torrent_service

    store = [
        {
            "id": "id1",
            "enabled": True,
            "name": "qB-1",
            "type": "qbittorrent",
            "host": "http://192.168.1.10",
            "port": 8080,
            "username": "admin",
            "password": "enc:secret-pw",
            "apikey": "enc:secret-key",
        }
    ]
    svc = cs_mod.ClientsService()
    monkeypatch.setattr(svc, "_get_items", lambda: [item.copy() for item in store])
    monkeypatch.setattr(cs_mod, "decrypt_secret", lambda v: v.removeprefix("enc:"))

    captured = {}

    class FakeClient:
        def ping(self):
            return True

        def get_version(self):
            return "v5.2.0"

    def fake_create(**kwargs):
        captured.update(kwargs)
        return FakeClient()

    monkeypatch.setattr(torrent_service, "create_client", fake_create)
    res = svc.test_connection_by_config(
        client_type="qbittorrent",
        host="http://192.168.1.10",
        port=8080,
        username="admin",
        password="",
        apikey="********",
        client_id="id1",
    )
    assert res["success"] is True
    assert captured["password"] == "secret-pw"
    assert captured["apikey"] == "secret-key"


def test_clients_import_trackers_passes_decrypted_apikey(monkeypatch):
    from app.services import clients_service as cs_mod
    from app.services import torrent_service

    store = [
        {
            "id": "id1",
            "enabled": True,
            "name": "qB-5.2",
            "type": "qbittorrent",
            "host": "http://192.168.1.10",
            "port": 8080,
            "username": "",
            "password": "",
            "apikey": "enc:qb52-token",
        }
    ]
    svc = cs_mod.ClientsService()
    monkeypatch.setattr(svc, "_get_items", lambda: [item.copy() for item in store])
    monkeypatch.setattr(cs_mod, "decrypt_secret", lambda v: v.removeprefix("enc:"))

    captured = {}

    class FakeClient:
        def get_trackers(self):
            return []

    def fake_create(**kwargs):
        captured.update(kwargs)
        return FakeClient()

    monkeypatch.setattr(torrent_service, "create_client", fake_create)
    svc.import_trackers_from_clients()
    assert captured["apikey"] == "qb52-token"


# ==================== 3. CFST Installer ====================


def test_cfst_installer_platform_matrix(monkeypatch):
    from app.utils import cfst_installer as ci

    cases = [
        ("Linux", "aarch64", ("cfst_linux_arm64.tar.gz", "tar.gz")),
        ("Linux", "arm64", ("cfst_linux_arm64.tar.gz", "tar.gz")),
        ("Linux", "x86_64", ("cfst_linux_amd64.tar.gz", "tar.gz")),
        ("Linux", "armv7l", ("cfst_linux_arm7.tar.gz", "tar.gz")),
        ("Darwin", "arm64", ("cfst_darwin_arm64.zip", "zip")),
        ("Darwin", "x86_64", ("cfst_darwin_amd64.zip", "zip")),
        ("Windows", "AMD64", ("cfst_windows_amd64.zip", "zip")),
    ]
    for sys_name, mach, expected in cases:
        monkeypatch.setattr(ci.platform, "system", lambda s=sys_name: s)
        monkeypatch.setattr(ci.platform, "machine", lambda m=mach: m)
        inst = ci.CfstInstaller(base_dir="CFST")
        assert inst._get_download_file() == expected, (sys_name, mach)


def test_cfst_installer_rejects_zip_slip_and_tar_slip(tmp_path):
    from app.utils.cfst_installer import CfstInstaller

    base_dir = tmp_path / "CFST"
    base_dir.mkdir()
    inst = CfstInstaller(base_dir=str(base_dir))

    # 恶意 Zip Slip
    evil_zip = tmp_path / "evil.zip"
    with zipfile.ZipFile(evil_zip, "w") as zf:
        zf.writestr("../escaped.txt", "pwned")
    assert inst._extract_file(str(evil_zip), "zip") is False
    assert not (tmp_path / "escaped.txt").exists()

    # 恶意 Tar Slip
    evil_tar = tmp_path / "evil.tar.gz"
    with tarfile.open(evil_tar, "w:gz") as tf:
        info = tarfile.TarInfo(name="../escaped_tar.txt")
        data = b"pwned"
        info.size = len(data)
        tf.addfile(info, io.BytesIO(data))
    assert inst._extract_file(str(evil_tar), "tar.gz") is False
    assert not (tmp_path / "escaped_tar.txt").exists()

    # 恶意软链接 Tar
    sym_tar = tmp_path / "sym.tar.gz"
    with tarfile.open(sym_tar, "w:gz") as tf:
        info = tarfile.TarInfo(name="cfst_link")
        info.type = tarfile.SYMTYPE
        info.linkname = "/etc/passwd"
        tf.addfile(info)
    assert inst._extract_file(str(sym_tar), "tar.gz") is False


# ==================== 4. MiHosts ====================


def test_mihosts_save_encrypts_preserves_token_and_handles_enabled_alias(monkeypatch):
    from app.routes import mihosts as mh_route

    class FakeConfig:
        def __init__(self):
            self.data = {"mihosts": {"enabled": False, "token": ""}}

        def get(self, key, default=None):
            section, field = key.split(".")
            return self.data.get(section, {}).get(field, default)

        def set(self, key, value):
            section, field = key.split(".")
            self.data.setdefault(section, {})[field] = value

        def save(self):
            pass

    cfg = FakeConfig()
    monkeypatch.setattr(mh_route, "config", cfg)
    monkeypatch.setattr(mh_route, "encrypt_secret", lambda v: f"enc:{v}")
    monkeypatch.setattr(mh_route, "decrypt_secret", lambda v: v.removeprefix("enc:"))

    # 支持 enabled 并加密 token
    res = mh_route.save_config({"enabled": True, "token": "my-mi-token", "ignore": "a.com;b.com"}, session={"username": "admin"})
    assert res["success"] is True
    assert cfg.get("mihosts.enabled") is True
    assert cfg.get("mihosts.token") == "enc:my-mi-token"
    assert mh_route.get_status(session={"username": "admin"})["token"] == "********"

    # 留空或脱敏掩码保存时不清空已有 token
    mh_route.save_config({"enabled": True, "token": ""}, session={"username": "admin"})
    assert cfg.get("mihosts.token") == "enc:my-mi-token"
    mh_route.save_config({"enable": False, "token": "********"}, session={"username": "admin"})
    assert cfg.get("mihosts.enabled") is False
    assert cfg.get("mihosts.token") == "enc:my-mi-token"


def test_mihosts_sync_respects_ignore_delimiters_and_aborts_on_fetch_error(monkeypatch):
    from app.services.mihosts_service import MiHostsService

    svc = MiHostsService(token="tok", ignore="skip.test;10.10.10.1|skip2.test\nskip3.test")

    # 拉取失败时中止同步，不覆写远程 hosts
    monkeypatch.setattr(svc, "_make_request", lambda *a, **kw: None)
    ok, msg = svc.sync_hosts([{"domain": "a.test", "ip": "1.1.1.1"}])
    assert ok is False
    assert "无法获取" in msg

    # 正常同步：跳过忽略域名与忽略 IP，保留远程原有自定义记录
    written = {}

    def fake_request(method, endpoint, params=None, json_data=None):
        if endpoint == "/custom_host_get":
            return {"code": 0, "data": {"hosts": "10.0.0.5 skip.test\n10.0.0.8 custom.lan\n1.2.3.4 a.test"}}
        if endpoint == "/custom_host_set":
            written["hosts"] = json_data["hosts"]
            return {"code": 0}
        return None

    monkeypatch.setattr(svc, "_make_request", fake_request)
    ok, _ = svc.sync_hosts(
        [
            {"domain": "a.test", "ip": "104.21.0.1"},
            {"domain": "skip.test", "ip": "104.21.0.2"},
            {"domain": "byip.test", "ip": "10.10.10.1"},
        ]
    )
    assert ok is True
    lines = set(written["hosts"].splitlines())
    assert "104.21.0.1 a.test" in lines
    assert "10.0.0.5 skip.test" in lines  # 原有远程记录未被覆盖或删除
    assert "10.0.0.8 custom.lan" in lines
    assert "104.21.0.2 skip.test" not in lines
    assert "10.10.10.1 byip.test" not in lines


def test_hosts_pipeline_syncs_mihosts_when_enabled(monkeypatch):
    from app.pipelines import hosts_pipeline

    hp = hosts_pipeline.HostsPipeline()
    hp._hosts = Mock()
    hp._hosts.load_source_domains.return_value = {}

    async def _sel(c):
        return {}, {}

    hp._hosts.select_best_candidates = _sel
    hp._hosts.apply_history_fallback.return_value = ({}, {})

    mi_mock = Mock()
    mi_mock.sync_hosts.return_value = (True, "同步成功")
    monkeypatch.setattr(hosts_pipeline.HostsPipeline, "_create_ikuai_service", staticmethod(lambda: None))
    monkeypatch.setattr(hosts_pipeline.HostsPipeline, "_create_mihosts_service", staticmethod(lambda: mi_mock))
    monkeypatch.setattr(hosts_pipeline.notify_service, "send", lambda **kw: None)

    res = asyncio.run(hp.run(sources=[], cf_ip_map={"https://tracker.test/announce": "104.21.1.1"}))
    assert res["success"] is True
    assert res["mihosts_synced"] is True
    assert res["mihosts_sync_count"] == 1
    mi_mock.sync_hosts.assert_called_once_with([{"domain": "tracker.test", "ip": "104.21.1.1"}])


# ==================== 5. Backup & Restore ====================


def test_backup_defaults_include_trackers_and_hosts_history():
    from app.services.backup_service import DEFAULT_BACKUP_FILES

    assert "config/config.yaml" in DEFAULT_BACKUP_FILES
    assert "config/trackers.yaml" in DEFAULT_BACKUP_FILES
    assert "config/hosts_history.yaml" in DEFAULT_BACKUP_FILES


def test_backup_restore_allowlist_blocks_sensitive_files_and_reloads(tmp_path, monkeypatch):
    from app.services.backup_service import BackupService
    import app.config as cfg_mod

    monkeypatch.chdir(tmp_path)
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / ".secret_key").write_text("original-key", encoding="utf-8")

    zip_path = tmp_path / "backup.zip"
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr("config/config.yaml", "schema_version: 3\n")
        zf.writestr("config/trackers.yaml", "items: []\n")
        zf.writestr("config/.secret_key", "attacker-key")
        zf.writestr("config/.auth_initialized", "tampered")
        zf.writestr("config/.admin_reset_token", "tampered")
        zf.writestr("config/evil.py", "print('pwn')")

    reloaded = []
    monkeypatch.setattr(cfg_mod.config, "reload", lambda: reloaded.append(True))
    monkeypatch.setattr(cfg_mod.config, "get_all", lambda: {"schema_version": 3})

    svc = BackupService()
    res = svc._restore_zip(str(zip_path))
    assert res["success"] is True
    assert set(res["restored_files"]) == {"config.yaml", "trackers.yaml"}
    assert reloaded == [True]
    # 敏感文件未被覆盖或写入
    assert (tmp_path / "config" / ".secret_key").read_text(encoding="utf-8") == "original-key"
    assert not (tmp_path / "config" / ".auth_initialized").exists()
    assert not (tmp_path / "config" / ".admin_reset_token").exists()
    assert not (tmp_path / "config" / "evil.py").exists()

    # 仅含非白名单文件的压缩包应拒绝恢复
    bad_zip = tmp_path / "bad.zip"
    with zipfile.ZipFile(bad_zip, "w") as zf:
        zf.writestr("config/.secret_key", "attacker")
    bad_res = svc._restore_zip(str(bad_zip))
    assert bad_res["success"] is False


def test_backup_update_config_ignores_mask_password(monkeypatch):
    from app.services.backup_service import BackupService

    saved = {"webdav_password": "enc:orig-pass"}
    svc = BackupService()
    monkeypatch.setattr(svc, "_get_config", lambda: saved.copy())
    monkeypatch.setattr(svc, "_save_config", lambda d: (saved.clear(), saved.update(d)))

    svc.update_config(webdav_password="********")
    assert saved["webdav_password"] == "enc:orig-pass"


# ==================== 6. Hosts, Logs, FileLock, Meta ====================


def test_hosts_target_path_defense_in_depth_blocks_arbitrary_write(tmp_path, monkeypatch):
    from app.services.hosts_service import HostsService

    target_bad = tmp_path / "not_allowed.txt"
    target_ok = tmp_path / "allowed_hosts"

    svc = HostsService()
    monkeypatch.setattr(svc, "get_backup_enabled", lambda: False)
    monkeypatch.setattr(svc, "get_hosts_path", lambda: str(target_bad))

    with pytest.raises(ValueError, match="不允许的 hosts 文件路径"):
        svc.write_hosts_content("127.0.0.1 evil.test\n")
    assert not target_bad.exists()

    # 配置 EXTRA_HOSTS_PATHS 后允许写入
    monkeypatch.setenv("EXTRA_HOSTS_PATHS", str(target_ok))
    monkeypatch.setattr(svc, "get_hosts_path", lambda: str(target_ok))
    svc.write_hosts_content("127.0.0.1 ok.test\n")
    assert target_ok.read_text(encoding="utf-8") == "127.0.0.1 ok.test\n"


def test_hosts_add_source_rejects_ftp(monkeypatch):
    from app.services.hosts_service import HostsService

    svc = HostsService()
    monkeypatch.setattr(svc, "list_sources", lambda: [])
    with pytest.raises(ValueError):
        svc.add_source(name="FTP", url="ftp://example.com/hosts")


def test_logs_clear_raises_500_on_io_error(monkeypatch):
    from app.routes import logs as logs_route

    real_open = open
    monkeypatch.setattr(logs_route.os.path, "exists", lambda p: True)

    def boom(file, *a, **kw):
        if str(file) == str(logs_route.LOG_FILE):
            raise PermissionError("denied")
        return real_open(file, *a, **kw)

    monkeypatch.setattr("builtins.open", boom)
    with pytest.raises(HTTPException) as exc:
        asyncio.run(logs_route.clear_logs(session={"username": "admin"}))
    assert exc.value.status_code == 500


def test_file_lock_preserves_lock_file_on_release(tmp_path):
    from app.utils.file_lock import file_lock

    lock_path = tmp_path / "nested" / "demo.lock"
    with file_lock(str(lock_path)):
        assert lock_path.exists()
    # 锁文件保留，避免 unlink/重建 inode 竞争
    assert lock_path.exists()


def test_notify_meta_backend_and_frontend_are_in_sync():
    root = Path(__file__).resolve().parents[1]
    backend_meta = json.loads((root / "app" / "utils" / "notify-meta.json").read_text(encoding="utf-8"))
    frontend_meta = json.loads((root / "frontend" / "src" / "utils" / "notify-meta.json").read_text(encoding="utf-8"))
    assert backend_meta == frontend_meta


# ==================== 7. Round 2 Audit Fixes ====================


def test_cfst_missing_binary_does_not_lock_running_or_crash_status_results(tmp_path, monkeypatch):
    from app.services.cfst_service import CfstService

    svc = CfstService()
    svc._installer._base_dir = str(tmp_path / "missing_cfst")
    monkeypatch.setattr(svc._installer, "get_binary_path", lambda: str(tmp_path / "missing_cfst" / "cfst"))

    # 二进制不存在时，status / results / last_updated 均不 500
    status = svc.get_status()
    assert status["running"] is False
    assert status["result_count"] == 0
    assert svc.get_results() == []
    assert svc.get_last_updated() is None

    # 调用 run() 抛异常后，_running 必须保持 False，不会永久卡死
    with pytest.raises(RuntimeError, match="未找到 CFST"):
        svc.run()
    assert svc.running is False


def test_cfst_additional_args_rejects_output_flag_and_invalid_quotes():
    from app.services.cfst_service import CfstService

    assert CfstService.validate_additional_args("-f ip.txt -sl 5") == ["-f", "ip.txt", "-sl", "5"]

    for bad in ("-o /etc/passwd", "-o=/tmp/x.csv", "--output /tmp/x.csv", "--output=/tmp/x.csv"):
        with pytest.raises(ValueError, match="-o"):
            CfstService.validate_additional_args(bad)

    with pytest.raises(ValueError, match="引号"):
        CfstService.validate_additional_args('-url "https://example.com')


def test_cfst_pipeline_marks_error_results_as_failed_notification(monkeypatch):
    from app.pipelines.cfst_pipeline import CfstPipeline

    pipeline = CfstPipeline()
    fake_cfst = Mock()
    fake_cfst.get_runtime_config.return_value = {"timeout_seconds": 30, "empty_result_retries": 0, "debug": False, "min_speed": 0}
    fake_cfst.get_status.return_value = {"running": False}
    fake_cfst.get_results.return_value = [{"ip": "", "error": "测速超时"}]
    fake_cfst.get_best_result.return_value = None
    pipeline._cfst = fake_cfst
    pipeline._hosts = Mock()
    pipeline._hosts.list_sources.return_value = []

    sent = {}
    monkeypatch.setattr(
        pipeline,
        "_send_notification",
        lambda count, **kw: sent.update({"count": count, **kw}),
    )

    res = pipeline._continue_pipeline_after_cfst(trackers=["https://t.test"], task_id="tid1")
    assert res["success"] is False
    assert "测速超时" in res["errors"]
    assert sent["success"] is False
    assert sent["failure_reason"] == "测速超时"


def test_offline_reset_unpacks_manager_load_and_allows_broken_recovery(tmp_path, monkeypatch):
    from app import auth
    import app.config as cfg_mod

    cfg_file = tmp_path / "config.yaml"
    cfg_file.write_text("schema_version: 3\nauth:\n  username: admin\n", encoding="utf-8")
    marker = tmp_path / ".auth_initialized"
    marker.write_text("2026-01-01T00:00:00", encoding="utf-8")
    token_file = tmp_path / ".admin_reset_token"
    token_file.write_text("local-reset-token-xyz", encoding="utf-8")

    monkeypatch.setattr(cfg_mod, "CONFIG_PATH", str(cfg_file))
    monkeypatch.setattr(auth, "AUTH_STATE_MARKER", marker)
    monkeypatch.setattr(auth, "ADMIN_RESET_TOKEN_FILE", token_file)
    monkeypatch.setattr(auth, "SESSIONS_FILE", tmp_path / "sessions.json")
    monkeypatch.setattr(cfg_mod.config, "_manager", cfg_mod.ConfigManager(str(cfg_file)))
    monkeypatch.setattr(cfg_mod.config, "_data", {})  # 强制触发 manager.load()[0] 分支

    # 过短密钥必须拒绝
    monkeypatch.setenv("ADMIN_RESET_KEY", "short")
    with pytest.raises(ValueError, match="16 位"):
        auth.get_admin_reset_key()

    # BROKEN 态（config.yaml 无密码哈希与 reset hash，但 .auth_initialized 与本机恢复令牌存在）应允许恢复
    strong_key = "A1b2C3d4E5f6G7h8I9j0"
    monkeypatch.setenv("ADMIN_RESET_KEY", strong_key)
    assert auth.get_auth_state() == "BROKEN"

    auth.reset_admin_password(username="recovered_admin", new_password="NewPassword123", reset_key=strong_key)
    assert cfg_mod.config.get("auth.username") == "recovered_admin"
    assert auth.get_auth_state() == "INITIALIZED"


def test_config_manager_save_is_atomic_and_thread_safe(tmp_path):
    from app.config import ConfigManager

    cfg_path = tmp_path / "config.yaml"
    mgr = ConfigManager(str(cfg_path))
    mgr.save({"schema_version": 3, "app": {"debug": False}})
    assert cfg_path.exists()
    assert not (tmp_path / "config.yaml.tmp").exists()
    loaded, _ = mgr.load()
    assert loaded["schema_version"] == 3


def test_main_reload_excludes_config_directory():
    main_src = (Path(__file__).resolve().parents[1] / "main.py").read_text(encoding="utf-8")
    assert '"config/*"' in main_src


def test_cloudflare_whitelist_updates_immediately_with_main_domain_and_removal(monkeypatch):
    from app.services.cloudflare_detector import CloudflareDetector
    from app.services.tracker_service import TrackerService
    import app.services.tracker_service as ts_mod

    detector = CloudflareDetector()
    wl = set()
    monkeypatch.setattr(detector, "_get_whitelist", lambda: set(wl))
    monkeypatch.setattr(detector, "_resolve_ips", lambda d: [])
    monkeypatch.setattr(detector, "_check_cloudflare_by_cname", lambda d: False)
    monkeypatch.setattr(detector, "_check_cloudflare_by_http", lambda d: None)
    monkeypatch.setattr(detector, "_resolve_ips_with_public_dns", lambda d: [])

    # 首次检测缓存为 False
    assert detector.detect("https://tracker.example.com")["is_cloudflare"] is False

    # 加入主域名白名单后，即使不手动清缓存也立即命中
    wl.add("example.com")
    assert detector.detect("https://tracker.example.com")["is_cloudflare"] is True

    # 从白名单移除后，旧白名单缓存失效并回退为 False
    wl.clear()
    assert detector.detect("https://tracker.example.com")["is_cloudflare"] is False

    # TrackerService 同步支持主域名命中与移除回退
    items = [
        {"id": "1", "name": "t1", "url": "https://sub.example.com", "enabled": True, "is_cloudflare": False},
    ]
    tsvc = TrackerService()
    monkeypatch.setattr(ts_mod, "cloudflare_detector", detector)
    monkeypatch.setattr(tsvc, "_get_items", lambda: [x.copy() for x in items])
    monkeypatch.setattr(tsvc, "_save_items", lambda new_items: (items.clear(), items.extend(new_items)))

    wl.add("example.com")
    assert tsvc.sync_cloudflare_flags() == 1
    assert items[0]["is_cloudflare"] is True

    wl.clear()
    assert tsvc.sync_cloudflare_flags(removed_domains={"example.com"}) == 1
    assert items[0]["is_cloudflare"] is False


def test_backup_restore_route_propagates_key_mismatch_and_message(monkeypatch):
    from app.routes import backup as backup_route

    monkeypatch.setattr(backup_route.backup_service, "list_backups", lambda: [{"id": "b1", "file": "b1.zip"}])

    async def fake_restore(bid):
        return {
            "success": True,
            "message": "备份已恢复；检测到密钥不匹配",
            "restored_files": ["config.yaml", "trackers.yaml"],
            "key_mismatch": True,
        }

    monkeypatch.setattr(backup_route.backup_service, "restore_backup", fake_restore)
    resp = asyncio.run(backup_route.restore_backup("b1", session={"username": "admin"}))
    assert resp["success"] is True
    assert resp["data"]["key_mismatch"] is True
    assert resp["data"]["restored_files"] == ["config.yaml", "trackers.yaml"]
    assert "密钥不匹配" in resp["data"]["message"]


def test_backup_pipeline_skips_webdav_when_disabled(monkeypatch):
    from app.pipelines import backup_pipeline as bp_mod

    monkeypatch.setattr(
        bp_mod.backup_service,
        "create_backup",
        lambda description="": {"backup_id": "id1", "file_path": "cache/backups/b.zip"},
    )
    monkeypatch.setattr(bp_mod.backup_service, "get_config", lambda: {"webdav_enabled": False, "webdav_url": ""})
    upload_mock = Mock()
    monkeypatch.setattr(bp_mod.backup_service, "upload_to_webdav", upload_mock)
    monkeypatch.setattr(bp_mod.notify_service, "send", lambda **kw: True)

    res = bp_mod.BackupPipeline().run()
    assert res["success"] is True
    assert res["uploaded"] is False
    upload_mock.assert_not_called()


def test_notify_redact_error_masks_tokens_and_proxy_credentials():
    from app.utils.notify_channels import redact_error

    err = RuntimeError(
        "ConnectError for https://api.telegram.org/bot12345:SECRET_TOK/sendMessage "
        "via http://alice:superpass@10.0.0.2:7890?access_token=abc999&corpsecret=xyz888"
    )
    redacted = redact_error(err, "12345:SECRET_TOK", "alice:superpass")
    assert "SECRET_TOK" not in redacted
    assert "superpass" not in redacted
    assert "abc999" not in redacted
    assert "xyz888" not in redacted
    assert "ConnectError" in redacted


def test_ikuai_legacy_respects_verify_tls():
    from app.services.ikuai_v4_service import create_ikuai_service

    svc = create_ikuai_service(
        host="https://192.168.1.1",
        username="admin",
        password="secret",
        api_version="legacy",
        verify_tls=False,
    )
    assert svc._verify_tls is False
    svc.close()


def test_config_v1_without_schema_version_migrates_to_v3(tmp_path, monkeypatch):
    import yaml
    from app.config import ConfigManager, CURRENT_SCHEMA_VERSION
    import app.utils.secret_crypto as sc

    monkeypatch.setattr(sc, "_KEY_FILE", tmp_path / ".secret_key")
    monkeypatch.setattr(sc, "_cached_key", None)

    # Fresh non-existent config starts directly at CURRENT_SCHEMA_VERSION with migrated=False
    fresh_path = tmp_path / "fresh.yaml"
    fresh_data, fresh_migrated = ConfigManager(path=str(fresh_path)).load()
    assert fresh_data["schema_version"] == CURRENT_SCHEMA_VERSION
    assert fresh_migrated is False

    # Legacy v1 config without schema_version key must run v1 -> v2 -> v3 encryption
    cfg_path = tmp_path / "config.yaml"
    legacy_v1 = {
        "ikuai": {"enabled": True, "password": "plain-ikuai-password", "token": "plain-ikuai-token"},
        "mihosts": {"enabled": False, "enable": True, "token": "plain-mihosts-token"},
        "backup": {"webdav_password": "plain-webdav-password"},
    }
    cfg_path.write_text(yaml.safe_dump(legacy_v1, allow_unicode=True), encoding="utf-8")

    data, migrated = ConfigManager(path=str(cfg_path)).load()
    assert migrated is True
    assert data["schema_version"] == CURRENT_SCHEMA_VERSION
    assert data["ikuai"]["password"].startswith("enc:")
    assert data["ikuai"]["token"].startswith("enc:")
    assert data["mihosts"]["token"].startswith("enc:")
    assert data["backup"]["webdav_password"].startswith("enc:")
    assert sc.decrypt_secret(data["ikuai"]["password"]) == "plain-ikuai-password"
    assert sc.decrypt_secret(data["ikuai"]["token"]) == "plain-ikuai-token"
    assert sc.decrypt_secret(data["mihosts"]["token"]) == "plain-mihosts-token"
    assert sc.decrypt_secret(data["backup"]["webdav_password"]) == "plain-webdav-password"
    assert data["mihosts"]["enabled"] is True
    assert "enable" not in data["mihosts"]


def test_config_v2_to_v3_migrates_legacy_mihosts_enable_and_reload_persists(tmp_path, monkeypatch):
    import yaml
    from app.config import Config, ConfigManager, CURRENT_SCHEMA_VERSION
    import app.utils.secret_crypto as sc

    monkeypatch.setattr(sc, "_KEY_FILE", tmp_path / ".secret_key")
    monkeypatch.setattr(sc, "_cached_key", None)

    enc_pw = sc.encrypt_secret("v2-existing-password")
    cfg_path = tmp_path / "config.yaml"
    legacy_v2 = {
        "schema_version": 2,
        "ikuai": {"enabled": True, "password": enc_pw, "token": "v2-plain-token"},
        "mihosts": {"enabled": False, "enable": True, "token": "v2-plain-mi-token"},
    }
    cfg_path.write_text(yaml.safe_dump(legacy_v2, allow_unicode=True), encoding="utf-8")

    cfg = Config()
    cfg._manager = ConfigManager(path=str(cfg_path))
    cfg.reload()

    assert cfg.get("schema_version") == CURRENT_SCHEMA_VERSION
    assert cfg.get("ikuai.password") == enc_pw
    assert cfg.get("mihosts.enabled") is True
    assert "enable" not in cfg.get("mihosts")
    assert sc.decrypt_secret(cfg.get("ikuai.token")) == "v2-plain-token"
    assert sc.decrypt_secret(cfg.get("mihosts.token")) == "v2-plain-mi-token"

    # Reload after backup restore must persist migrated v3 config to disk
    on_disk = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
    assert on_disk["schema_version"] == CURRENT_SCHEMA_VERSION
    assert on_disk["mihosts"]["enabled"] is True
    assert "enable" not in on_disk["mihosts"]
    assert on_disk["mihosts"]["token"].startswith("enc:")
