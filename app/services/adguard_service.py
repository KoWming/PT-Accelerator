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

from app.utils.logger import get_logger

logger = get_logger(__name__)

# 上次同步清单（用于识别"本项目写入过"的条目）
STATE_PATH = os.path.join("cache", "adguard_synced.json")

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
        try:
            self._multi_ip = max(1, min(10, int(multi_ip)))
        except (TypeError, ValueError):
            self._multi_ip = 1
        self._lock = threading.Lock()
        self._logged_in = False
        self.last_sync_error = ""
        self.last_sync_count = 0
        self.last_warnings: list[str] = []

        self._client = None
        if self._base_url:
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

    def delete_dns_record(self, domain: str, answer: str) -> bool:
        """删除单条重写记录。"""
        with self._lock:
            deleted = self._delete(domain, answer)
        if deleted:
            # 同步更新本地清单，避免下次同步误判
            state = self._load_state()
            entries = {
                (str(item.get("domain", "")), str(item.get("answer", "")))
                for item in state.get("entries", [])
                if isinstance(item, dict)
            }
            entries.discard((domain, answer))
            self._save_state(entries)
        return deleted

    def _expand_multi_ip(self, hosts: list[dict]) -> list[dict]:
        """为每个域名补齐多个优选 IP，降低单 IP 失效导致的整体不可用。

        CFST 每次优选会产出多条候选（result.csv，按下载速度降序），原逻辑只写最优 1 条，
        该 IP 一旦被墙或拥塞，域名即整体不可用。这里按 multi_ip 为每个域名追加 Top N 候选，
        AdGuard 会返回多条 A 记录，客户端可自行切换。
        """
        if self._multi_ip <= 1 or not hosts:
            return hosts
        try:
            from app.services.cfst_service import cfst_service
            rows = cfst_service.get_results() or []
        except Exception as exc:
            logger.warning(f"读取 CFST 优选结果失败，按单 IP 同步：{exc}")
            return hosts

        ranked: list[tuple[float, str]] = []
        for row in rows:
            if not isinstance(row, dict) or row.get("error"):
                continue
            ip = str(row.get("ip") or "").strip()
            if not ip:
                continue
            try:
                loss = float(row.get("loss_rate") or 0)
                speed = float(row.get("download_speed") or 0)
            except (TypeError, ValueError):
                loss, speed = 0.0, 0.0
            if loss >= 1:
                continue
            ranked.append((speed, ip))
        ranked.sort(key=lambda item: -item[0])

        candidates: list[str] = []
        for _, ip in ranked:
            if ip not in candidates:
                candidates.append(ip)
        if len(candidates) < 2:
            return hosts

        expanded: list[dict] = []
        seen: set[tuple[str, str]] = set()
        for host in hosts:
            domain = str(host.get("domain") or "").strip()
            ip = str(host.get("ip") or "").strip()
            if not domain or not ip:
                continue
            picks = [ip]
            for cand in candidates:
                if len(picks) >= self._multi_ip:
                    break
                if cand not in picks:
                    picks.append(cand)
            for pick in picks:
                key = (domain, pick)
                if key in seen:
                    continue
                seen.add(key)
                expanded.append({"domain": domain, "ip": pick})
        return expanded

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
            with self._lock:
                self._ensure_login()

                existing = self._list_rewrites()
                existing_pairs = {
                    (str(item.get("domain", "")), str(item.get("answer", "")))
                    for item in existing
                }

                state = self._load_state()
                managed = {
                    (str(item.get("domain", "")), str(item.get("answer", "")))
                    for item in state.get("entries", [])
                    if isinstance(item, dict)
                }

                # 1) 清理本项目写过、但本次优选结果已不含的旧条目
                stale = managed - desired_pairs
                failed_stale: set[tuple[str, str]] = set()
                for domain, answer in sorted(stale):
                    if (domain, answer) not in existing_pairs:
                        continue
                    if self._delete(domain, answer):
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
                    else:
                        self.last_warnings.append(f"写入失败：{domain} → {answer}")

                # 3) 回读校验
                verified = {
                    (str(item.get("domain", "")), str(item.get("answer", "")))
                    for item in self._list_rewrites()
                }
                missing = desired_pairs - verified

                # 本次同步清单 = 已生效条目 + 清理失败的旧条目（留待下次继续清理）
                self._save_state(desired_pairs | failed_stale)
                self.last_sync_count = len(desired_pairs) - len(missing)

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
                ipaddress.ip_address(ip)
            except ValueError:
                self.last_warnings.append(f"跳过非法 IP：{domain} → {ip}")
                continue
            result.setdefault(domain, set()).add(ip)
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
            tmp_path = f"{self._state_path}.tmp"
            with open(tmp_path, "w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=False, indent=2)
            os.replace(tmp_path, self._state_path)
        except Exception as exc:
            logger.warning(f"保存 AdGuard 同步清单失败：{exc}")
