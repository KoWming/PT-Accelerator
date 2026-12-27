"""
AdGuard Home DNS 重写（rewrite）同步服务

背景：项目原本把 Cloudflare 优选 IP 写入爱快 DNS。当网络改用 AdGuard Home 接管 DNS、
爱快转为第三方代理模式后，爱快 DNS 写入链路失效，因此新增本服务作为替代出口。

设计要点：
  1. 使用 AdGuard Home 官方控制接口 /control/*（Cookie 会话认证）；
  2. AdGuard Home 的 rewrite 条目没有备注字段，无法像爱快那样用 comment 标记归属，
     因此本地维护"上次同步清单"（cache/adguard_synced.json），同步时只清理清单内的
     旧条目，绝不触碰用户手工添加的规则；
  3. 写入后回读校验，确保 AdGuard 实际生效；
  4. 同域已存在用户手工解析时只追加并给出警告，不强行删除用户记录。
"""
import ipaddress
import json
import os
import re
import threading
from datetime import datetime
from typing import Any

import httpx

from app.utils.file_lock import file_lock
from app.utils.logger import get_logger

logger = get_logger(__name__)

# 上次同步清单（用于识别"本项目写入过"的条目）
STATE_PATH = os.path.join("cache", "adguard_synced.json")

# 进程级互斥锁：串行化不同请求/管线实例对 AdGuard 重写列表与本地同步清单的并发修改
_ADGUARD_SYNC_LOCK = threading.RLock()

# AdGuard Home 重写条目域名校验
_DOMAIN_RE = re.compile(
    r"^(?=.{1,253}$)(?!-)[A-Za-z0-9_-]{1,63}(?:\.(?!-)[A-Za-z0-9_-]{1,63})*$"
)


def _normalize_base_url(host: str) -> str:
    """规范化 AdGuard Home 地址：缺协议时补 http，去掉尾部斜杠。"""
    raw = str(host or "").strip().rstrip("/")
    if not raw:
        return ""
    if "://" not in raw:
        raw = "http://" + raw
    return raw


class AdGuardHomeService:
    """AdGuard Home DNS 重写同步"""

    def __init__(
        self,
        host: str,
        username: str,
        password: str,
        verify_tls: bool = True,
        timeout: int = 15,
        state_path: str | None = None,
        multi_ip: int = 1,
    ):
        self._base_url = _normalize_base_url(host)
        self._username = str(username or "").strip()
        self._password = str(password or "")
        self._timeout = timeout
        self._verify_tls = verify_tls
        self._state_path = state_path or STATE_PATH
        # 每域名同步 IP 数固定为 1（功能已下线）；multi_ip 入参仅为兼容既有调用方保留，不再生效
        self._multi_ip = 1
        self._lock = threading.Lock()
        self._logged_in = False
        self.last_sync_error = ""
        self.last_sync_count = 0
        self.last_warnings: list[str] = []

        self._client = None
        if self._base_url and self._username and self._password:
            self._client = httpx.Client(
                base_url=self._base_url,
                timeout=timeout,
                verify=verify_tls,
                follow_redirects=True,
                headers={"Accept": "application/json"},
            )

    # ==================== 基础属性 ====================

    @property
    def base_url(self) -> str:
        return self._base_url

    @property
    def is_enabled(self) -> bool:
        return bool(self._base_url and self._username and self._password and self._client)

    def close(self) -> None:
        if self._client is not None:
            try:
                self._client.close()
            except Exception:
                pass
            self._client = None
        self._logged_in = False

    # ==================== HTTP 层 ====================

    def _raw_request(self, method: str, path: str, **kwargs):
        if self._client is None:
            raise RuntimeError("AdGuard Home 地址未配置")
        return self._client.request(method, path, **kwargs)

    def _login(self) -> None:
        """登录并保存会话 Cookie；失败抛出异常。"""
        if self._client is None:
            raise RuntimeError("AdGuard Home 地址未配置")
        # 清掉可能残留的旧会话，避免使用过期 Cookie
        self._client.cookies.clear()
        response = self._raw_request(
            "POST",
            "/control/login",
            json={"name": self._username, "password": self._password},
        )
        if response.status_code == 200:
            self._logged_in = True
            return
        self._logged_in = False
        if response.status_code == 403:
            raise PermissionError("AdGuard Home 用户名或密码错误（或登录过于频繁被临时封禁）")
        if response.status_code == 429:
            raise PermissionError("AdGuard Home 登录过于频繁，请稍后再试")
        raise RuntimeError(f"AdGuard Home 登录失败：HTTP {response.status_code}")

    def _ensure_login(self) -> None:
        if not self._logged_in:
            self._login()

    def _request(self, method: str, path: str, **kwargs):
        """带会话维护的请求：未登录先登录，401 时重登一次。"""
        self._ensure_login()
        response = self._raw_request(method, path, **kwargs)
        if response.status_code == 401:
            self._logged_in = False
            self._ensure_login()
            response = self._raw_request(method, path, **kwargs)
        return response

    # ==================== 对外接口 ====================

    def login(self) -> tuple[bool, str]:
        """仅验证登录是否成功。"""
        if not self.is_enabled:
            return False, "请先填写 AdGuard Home 地址、用户名和密码"
        try:
            with self._lock:
                self._login()
            return True, "AdGuard Home 登录成功"
        except Exception as exc:
            return False, str(exc)

    def test_connection(self) -> tuple[bool, str]:
        """测试连接：登录 + 读取运行状态。"""
        if not self.is_enabled:
            return False, "请先填写 AdGuard Home 地址、用户名和密码"
        try:
            with self._lock:
                self._ensure_login()
                response = self._request("GET", "/control/status")
            if response.status_code != 200:
                return False, f"读取 AdGuard Home 状态失败：HTTP {response.status_code}"
            data = response.json() or {}
            version = data.get("version") or "未知版本"
            running = data.get("running", True)
            protection = data.get("protection_enabled", True)
            if not running:
                return False, f"已连接（{version}），但 AdGuard Home 未运行 DNS 服务"
            if not protection:
                return True, f"已连接（{version}），注意：广告拦截保护当前已关闭"
            return True, f"已连接 AdGuard Home（{version}）"
        except Exception as exc:
            return False, str(exc)

    def get_dns_records(self) -> list[dict[str, Any]]:
        """读取全部 DNS 重写条目。"""
        with self._lock:
            return self._list_rewrites()

    @staticmethod
    def _normalize_pair(domain: str, answer: str) -> tuple[str, str]:
        """规范化 (domain, answer) 用于去重、比对与回读校验（小写去尾点 + IP 规范格式）。"""
        norm_domain = str(domain or "").strip().lower().rstrip(".")
        norm_answer = str(answer or "").strip()
        if norm_answer:
            try:
                norm_answer = str(ipaddress.ip_address(norm_answer))
            except ValueError:
                pass
        return norm_domain, norm_answer

    def delete_dns_record(self, domain: str, answer: str) -> bool:
        """删除单条重写记录，并同步清理本地受管清单。"""
        with _ADGUARD_SYNC_LOCK, self._lock:
            deleted = self._delete(domain, answer)
            if deleted:
                # 同步更新本地清单，避免下次同步误判
                target_norm = self._normalize_pair(domain, answer)
                state = self._load_state()
                entries = {
                    self._normalize_pair(item.get("domain", ""), item.get("answer", ""))
                    for item in state.get("entries", [])
                    if isinstance(item, dict)
                }
                entries.discard((domain, answer))
                entries.discard(target_norm)
                entries.discard(("", ""))
                self._save_state(entries)
        return deleted

    def _expand_multi_ip(self, hosts: list[dict]) -> list[dict]:
        """单域名固定只同步 1 条 A 记录（多 IP 展开功能已下线）。

        方法签名保留以兼容既有调用方；无论实例 multi_ip 取值如何，均直接返回原始 hosts，
        即每个域名只写入 CFST 优选出的一条 IP。
        """
        return hosts

    def sync_hosts_to_dns(self, hosts: list[dict]) -> bool:
        """
        把 hosts（[{domain, ip}]）同步到 AdGuard Home 重写列表。

        Returns:
            True 表示所有期望条目均已生效；False 表示存在失败（原因见 last_sync_error）
        """
        self.last_sync_error = ""
        self.last_sync_count = 0
        self.last_warnings = []

        if not self.is_enabled:
            self.last_sync_error = "AdGuard Home 未启用或配置不完整"
            return False

        hosts = self._expand_multi_ip(hosts)
        desired = self._normalize_hosts(hosts)
        if not desired:
            self.last_sync_error = "没有可同步的有效域名记录"
            return False

        desired_pairs = {
            (domain, ip) for domain, ips in desired.items() for ip in ips
        }

        try:
            with _ADGUARD_SYNC_LOCK, self._lock:
                self._ensure_login()

                existing = self._list_rewrites()
                existing_by_norm: dict[tuple[str, str], tuple[str, str]] = {}
                for item in existing:
                    if not isinstance(item, dict):
                        continue
                    raw_pair = (str(item.get("domain", "")), str(item.get("answer", "")))
                    norm_pair = self._normalize_pair(*raw_pair)
                    if norm_pair[0] and norm_pair[1]:
                        existing_by_norm[norm_pair] = raw_pair
                existing_pairs = set(existing_by_norm.keys())

                state = self._load_state()
                managed = {
                    self._normalize_pair(item.get("domain", ""), item.get("answer", ""))
                    for item in state.get("entries", [])
                    if isinstance(item, dict)
                }
                managed = {(d, a) for d, a in managed if d and a}

                # 1) 清理本项目写过、但本次优选结果已不含的旧条目
                stale = managed - desired_pairs
                failed_stale: set[tuple[str, str]] = set()
                for domain, answer in sorted(stale):
                    raw_pair = existing_by_norm.get((domain, answer))
                    if raw_pair is None:
                        continue
                    if self._delete(*raw_pair):
                        existing_by_norm.pop((domain, answer), None)
                        existing_pairs.discard((domain, answer))
                    else:
                        failed_stale.add((domain, answer))
                        self.last_warnings.append(f"清理旧记录失败：{domain} → {answer}")

                # 2) 写入缺失的优选记录
                added = 0
                for domain, answer in sorted(desired_pairs):
                    if (domain, answer) in existing_pairs:
                        continue
                    others = sorted(
                        a for (d, a) in existing_pairs if d == domain and a != answer
                    )
                    if others:
                        self.last_warnings.append(
                            f"域名 {domain} 已存在其他解析 {', '.join(others)}，已追加优选记录，"
                            "可能出现多值解析轮询"
                        )
                    if self._add(domain, answer):
                        added += 1
                        existing_pairs.add((domain, answer))
                        existing_by_norm[(domain, answer)] = (domain, answer)
                    else:
                        self.last_warnings.append(f"写入失败：{domain} → {answer}")

                # 3) 回读校验（规范化域名与 IP 表示，避免大小写或 IPv6 压缩格式误判）
                verified = {
                    self._normalize_pair(item.get("domain", ""), item.get("answer", ""))
                    for item in self._list_rewrites()
                    if isinstance(item, dict)
                }
                missing = desired_pairs - verified
                applied_pairs = desired_pairs - missing

                # 本次同步清单 = 实际已生效条目 + 清理失败的旧条目（留待下次继续清理）
                self._save_state(applied_pairs | failed_stale)
                self.last_sync_count = len(applied_pairs)

            if missing:
                preview = ", ".join(f"{d}→{a}" for d, a in sorted(missing)[:5])
                self.last_sync_error = (
                    f"{len(missing)} 条记录未能生效（回读校验失败）：{preview}"
                )
                return False

            logger.info(
                f"AdGuard Home 同步完成：新增 {added} 条，清理 {len(stale) - len(failed_stale)} 条，"
                f"当前共 {len(desired_pairs)} 条重写记录"
            )
            return True
        except Exception as exc:
            self.last_sync_error = f"AdGuard Home 同步异常：{exc}"
            logger.warning(f"AdGuard Home 同步异常：{type(exc).__name__}: {exc}")
            return False

    # ==================== 内部实现 ====================

    def _list_rewrites(self) -> list[dict[str, Any]]:
        response = self._request("GET", "/control/rewrite/list")
        if response.status_code != 200:
            raise RuntimeError(f"读取重写列表失败：HTTP {response.status_code}")
        data = response.json()
        return data if isinstance(data, list) else []

    def _add(self, domain: str, answer: str) -> bool:
        try:
            response = self._request(
                "POST", "/control/rewrite/add", json={"domain": domain, "answer": answer}
            )
            if response.status_code == 200:
                return True
            logger.warning(
                f"AdGuard Home 写入重写记录失败：{domain} → {answer}，HTTP {response.status_code}"
            )
            return False
        except Exception as exc:
            logger.warning(f"AdGuard Home 写入重写记录异常：{domain} → {answer}，{exc}")
            return False

    def _delete(self, domain: str, answer: str) -> bool:
        try:
            response = self._request(
                "POST", "/control/rewrite/delete", json={"domain": domain, "answer": answer}
            )
            if response.status_code == 200:
                return True
            logger.warning(
                f"AdGuard Home 删除重写记录失败：{domain} → {answer}，HTTP {response.status_code}"
            )
            return False
        except Exception as exc:
            logger.warning(f"AdGuard Home 删除重写记录异常：{domain} → {answer}，{exc}")
            return False

    def _normalize_hosts(self, hosts: list[dict]) -> dict[str, set[str]]:
        """过滤非法域名/IP，按域名聚合 IP 集合。"""
        result: dict[str, set[str]] = {}
        for item in hosts or []:
            if not isinstance(item, dict):
                continue
            domain = str(item.get("domain") or "").strip().lower().rstrip(".")
            ip = str(item.get("ip") or "").strip()
            if not domain or not ip:
                continue
            if not _DOMAIN_RE.match(domain):
                self.last_warnings.append(f"跳过非法域名：{domain}")
                continue
            try:
                canonical_ip = str(ipaddress.ip_address(ip))
            except ValueError:
                self.last_warnings.append(f"跳过非法 IP：{domain} → {ip}")
                continue
            result.setdefault(domain, set()).add(canonical_ip)
        return result

    def _load_state(self) -> dict[str, Any]:
        try:
            with open(self._state_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            return data if isinstance(data, dict) else {}
        except FileNotFoundError:
            return {}
        except Exception as exc:
            logger.warning(f"读取 AdGuard 同步清单失败，按空清单处理：{exc}")
            return {}

    def _save_state(self, entries: set[tuple[str, str]]) -> None:
        payload = {
            "updated_at": datetime.now().isoformat(timespec="seconds"),
            "entries": [
                {"domain": domain, "answer": answer}
                for domain, answer in sorted(entries)
            ],
        }
        try:
            directory = os.path.dirname(self._state_path)
            if directory:
                os.makedirs(directory, exist_ok=True)
            lock_path = f"{self._state_path}.lock"
            tmp_path = f"{self._state_path}.tmp"
            with file_lock(lock_path):
                with open(tmp_path, "w", encoding="utf-8") as f:
                    json.dump(payload, f, ensure_ascii=False, indent=2)
                    f.flush()
                    try:
                        os.fsync(f.fileno())
                    except OSError:
                        pass
                os.replace(tmp_path, self._state_path)
        except Exception as exc:
            logger.warning(f"保存 AdGuard 同步清单失败：{exc}")
