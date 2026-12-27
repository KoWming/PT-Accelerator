"""
AdGuard Home 同步路由

用于替代原爱快 DNS 写入链路：当 AdGuard Home 接管 DNS 后，
把 Cloudflare 优选 IP 写入 AdGuard Home 的 DNS 重写列表。
"""
import re
from typing import Any
from urllib.parse import urlparse

from fastapi import APIRouter, Depends

from app.auth import verify_session, verify_csrf_token
from app.config import config
from app.services.adguard_service import AdGuardHomeService
from app.utils.secret_crypto import decrypt_secret, encrypt_secret

router = APIRouter(tags=["AdGuardHome"])


def _sync_failure_message(service: AdGuardHomeService) -> str:
    detail = getattr(service, "last_sync_error", "")
    return f"同步失败：{detail}" if isinstance(detail, str) and detail else "同步失败，请检查 AdGuard Home 连接"


def _normalize_host(host: str) -> str:
    """规范化 AdGuard Home 地址：仅允许 http/https，兼容 IPv6、非默认端口与反代路径，非法输入抛出 ValueError。"""
    raw = str(host or "").strip().rstrip("/")
    if not raw:
        return ""
    candidate = raw if "://" in raw else f"http://{raw}"
    parsed = urlparse(candidate)
    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https"):
        raise ValueError("AdGuard Home 地址仅支持 http:// 或 https:// 协议")

    hostname = (parsed.hostname or "").strip()
    if not hostname or any(ch.isspace() for ch in hostname):
        raise ValueError("AdGuard Home 地址缺少有效主机名")

    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError("AdGuard Home 地址端口无效") from exc

    host_part = f"[{hostname}]" if ":" in hostname else hostname
    default_port = 443 if scheme == "https" else 80
    path = parsed.path.rstrip("/") if parsed.path and parsed.path != "/" else ""
    if port and port != default_port:
        return f"{scheme}://{host_part}:{port}{path}"
    return f"{scheme}://{host_part}{path}"


def _tracker_to_hostname(tracker_url: str) -> str | None:
    """从 tracker URL 提取主机名。"""
    try:
        parsed = urlparse(tracker_url)
        if parsed.hostname:
            return parsed.hostname
        m = re.match(r"^\w+://([^/:]+)", str(tracker_url))
        return m.group(1) if m else None
    except Exception:
        return None


def get_adguard_service(
    host: str | None = None,
    username: str | None = None,
    password: str | None = None,
    verify_tls: bool | None = None,
    require_enabled: bool = True,
) -> AdGuardHomeService | None:
    """创建 AdGuard Home 服务实例（参数缺省时取配置；require_enabled=True 时校验开关已启用）。"""
    if require_enabled and not config.get("adguard.enabled", False):
        return None

    try:
        resolved_host = _normalize_host(host if host is not None else config.get("adguard.host", ""))
    except ValueError:
        return None
    resolved_username = (username if username is not None else config.get("adguard.username", "")) or ""
    if password is None:
        resolved_password = decrypt_secret(config.get("adguard.password", ""))
    else:
        resolved_password = password
    resolved_verify = (
        verify_tls if verify_tls is not None else bool(config.get("adguard.verify_tls", True))
    )
    service = AdGuardHomeService(
        host=resolved_host,
        username=resolved_username,
        password=resolved_password,
        verify_tls=resolved_verify,
    )
    if not service.is_enabled:
        service.close()
        return None
    return service


def _collect_cf_hosts() -> tuple[list[dict], str]:
    """从 CFST 缓存结果中提取 {domain, ip} 列表。"""
    from app.services.cfst_service import cfst_service

    cf_ip_map = cfst_service.get_cached_results()
    if not cf_ip_map:
        return [], "暂无 CFST 优选结果，请先执行一次 IP 优选"

    cf_hosts: list[dict] = []
    for tracker_url, ip in cf_ip_map.items():
        hostname = _tracker_to_hostname(tracker_url)
        if hostname and ip:
            cf_hosts.append({"domain": hostname, "ip": str(ip)})
    if not cf_hosts:
        return [], "没有可同步的 Cloudflare Tracker 域名"
    return cf_hosts, ""


@router.get("/status")
def get_status(session: dict = Depends(verify_session)):
    """获取 AdGuard Home 配置状态（密码脱敏）。"""
    password = config.get("adguard.password", "")
    return {
        "enabled": bool(config.get("adguard.enabled", False)),
        "host": config.get("adguard.host", ""),
        "username": config.get("adguard.username", ""),
        "verify_tls": bool(config.get("adguard.verify_tls", True)),
        "password": "********" if password else "",
    }


@router.post("/test")
def test_connection(
    body: dict | None = None,
    session: dict = Depends(verify_session),
    _csrf: None = Depends(verify_csrf_token),
):
    """测试 AdGuard Home 连接。"""
    body = body or {}
    raw_host = body.get("host") or config.get("adguard.host", "")
    username = str(body.get("username") or config.get("adguard.username", "") or "").strip()
    raw_password = body.get("password")
    password = str(raw_password) if isinstance(raw_password, str) else ""
    if not password or password == "********":
        password = decrypt_secret(config.get("adguard.password", ""))
    verify_tls = bool(body.get("verify_tls", config.get("adguard.verify_tls", True)))

    if not raw_host:
        return {"success": False, "message": "请先填写 AdGuard Home 地址"}
    try:
        host = _normalize_host(raw_host)
    except ValueError as exc:
        return {"success": False, "message": str(exc)}
    if not username or not password:
        return {"success": False, "message": "请先填写 AdGuard Home 用户名和密码"}

    service = get_adguard_service(
        host=host,
        username=username,
        password=password,
        verify_tls=verify_tls,
        require_enabled=False,
    )
    if not service:
        return {"success": False, "message": "AdGuard Home 配置不完整"}

    try:
        success, message = service.test_connection()
        return {"success": success, "message": message}
    finally:
        service.close()


@router.post("/save")
def save_config(
    body: dict,
    session: dict = Depends(verify_session),
    _csrf: None = Depends(verify_csrf_token),
):
    """保存 AdGuard Home 配置（密码加密存储）。"""
    body = body or {}
    enabled = bool(body.get("enabled", False))
    try:
        host = _normalize_host(body.get("host", ""))
    except ValueError as exc:
        return {"success": False, "message": str(exc)}
    username = str(body.get("username", "") or "").strip()
    verify_tls = bool(body.get("verify_tls", config.get("adguard.verify_tls", True)))

    raw_password = body.get("password")
    incoming_password = raw_password if isinstance(raw_password, str) else ""
    password = incoming_password
    if not password or password == "********":
        password = decrypt_secret(config.get("adguard.password", ""))

    if enabled and not host:
        return {"success": False, "message": "启用前请先填写 AdGuard Home 地址"}
    if enabled and (not username or not password):
        return {"success": False, "message": "启用前请先填写 AdGuard Home 用户名和密码"}

    config.set("adguard.enabled", enabled)
    config.set("adguard.host", host)
    config.set("adguard.username", username)
    config.set("adguard.verify_tls", verify_tls)
    if incoming_password and incoming_password != "********":
        config.set("adguard.password", encrypt_secret(incoming_password))
    config.save()

    if enabled and host and username and password:
        service = get_adguard_service(
            host=host,
            username=username,
            password=password,
            verify_tls=verify_tls,
            require_enabled=False,
        )
        if service:
            try:
                success, message = service.test_connection()
            finally:
                service.close()
            if success:
                return {"success": True, "message": "配置已保存，连接测试成功"}
            return {"success": False, "message": f"配置已保存，但连接测试失败：{message}"}

    return {"success": True, "message": "配置已保存"}


@router.get("/records")
def get_records(session: dict = Depends(verify_session)):
    """获取 AdGuard Home DNS 重写记录列表。"""
    service = get_adguard_service()
    if not service:
        return {"success": False, "message": "AdGuard Home 功能未启用或配置不完整", "records": []}

    try:
        records = service.get_dns_records()
        return {"success": True, "records": records}
    except Exception as exc:
        return {"success": False, "message": f"读取 AdGuard Home 重写列表失败：{exc}", "records": []}
    finally:
        service.close()


@router.post("/sync")
def sync_dns(
    hosts: list[dict],
    session: dict = Depends(verify_session),
    _csrf: None = Depends(verify_csrf_token),
):
    """把指定 hosts 同步到 AdGuard Home 重写列表。"""
    service = get_adguard_service()
    if not service:
        return {"success": False, "message": "AdGuard Home 功能未启用或配置不完整"}
    if not hosts:
        return {"success": False, "message": "没有需要同步的 hosts"}

    try:
        success = service.sync_hosts_to_dns(hosts)
        if success:
            return {
                "success": True,
                "message": f"成功同步 {service.last_sync_count} 条记录",
                "synced_count": service.last_sync_count,
                "warnings": service.last_warnings,
            }
        message = _sync_failure_message(service)
        if service.last_sync_count:
            message += f"（已生效 {service.last_sync_count} 条）"
        return {
            "success": False,
            "message": message,
            "synced_count": service.last_sync_count,
            "warnings": service.last_warnings,
        }
    finally:
        service.close()


@router.post("/sync-now")
def sync_now(session: dict = Depends(verify_session), _csrf: None = Depends(verify_csrf_token)):
    """手动立即同步：复用 CFST 缓存优选结果，无需重跑测速。"""
    if not config.get("adguard.enabled", False):
        return {"success": False, "message": "AdGuard Home 同步未启用"}

    cf_hosts, error = _collect_cf_hosts()
    if error:
        return {"success": False, "message": error}

    service = get_adguard_service()
    if not service:
        return {"success": False, "message": "AdGuard Home 配置不完整"}

    try:
        success = service.sync_hosts_to_dns(cf_hosts)
        if success:
            return {
                "success": True,
                "message": f"同步完成，共写入 {service.last_sync_count} 条 Tracker 域名",
                "synced_count": service.last_sync_count,
                "warnings": service.last_warnings,
                "records": cf_hosts,
            }
        message = _sync_failure_message(service)
        return {
            "success": False,
            "message": message,
            "synced_count": service.last_sync_count,
            "warnings": service.last_warnings,
        }
    finally:
        service.close()


@router.post("/delete-record")
def delete_record(
    body: dict,
    session: dict = Depends(verify_session),
    _csrf: None = Depends(verify_csrf_token),
):
    """删除指定重写记录。"""
    body = body or {}
    domain = str(body.get("domain", "") or "").strip()
    answer = str(body.get("answer", "") or "").strip()
    if not domain or not answer:
        return {"success": False, "message": "缺少 domain 或 answer 参数"}

    service = get_adguard_service()
    if not service:
        return {"success": False, "message": "AdGuard Home 功能未启用或配置不完整"}

    try:
        if service.delete_dns_record(domain, answer):
            return {"success": True, "message": f"已删除记录：{domain} → {answer}"}
        return {"success": False, "message": "删除失败，请检查 AdGuard Home 连接"}
    finally:
        service.close()
