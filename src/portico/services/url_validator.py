"""
IT Context Platform — SSRF (Server-Side Request Forgery) Prevention Validator
外部 MCP サーバー等の登録・接続先 URL を検査し、プライベート/メタデータ IP への通信を阻止する。
"""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import socket
from urllib.parse import urlparse

from portico.core.config import ALLOWED_PRIVATE_HOSTS, ALLOWED_PRIVATE_NETWORKS

logger = logging.getLogger(__name__)

# 明示的にブロックする危険なメタデータ IP
BLOCKED_EXACT_IPS = {
    "169.254.169.254",  # AWS/GCP/Azure Instance Metadata
    "100.100.100.200",  # Alibaba Cloud Metadata
}


class SSRFValidationError(ValueError):
    """SSRF 脆弱性リスクを含む不正な URL が指定された場合の例外。"""

    pass


def _is_ip_allowed_in_networks(ip: ipaddress.IPv4Address | ipaddress.IPv6Address, networks: list[str]) -> bool:
    for net_str in networks:
        try:
            net = ipaddress.ip_network(net_str, strict=False)
            if ip in net:
                return True
        except ValueError:
            continue
    return False


def _parse_and_precheck_url(url: str, allow_local: bool) -> tuple[str, str]:
    """URL 構文・スキーム・ホスト名禁止リストを検査し、(hostname, lower_host) を返す。"""
    if not url or not isinstance(url, str):
        raise SSRFValidationError("URL cannot be empty")

    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise SSRFValidationError(f"Invalid URL scheme '{parsed.scheme}'. Only http/https are allowed.")

    hostname = parsed.hostname
    if not hostname:
        raise SSRFValidationError("URL must include a valid hostname")

    lower_host = hostname.lower()
    if not allow_local and lower_host in ("localhost", "127.0.0.1", "::1", "metadata.google.internal"):
        raise SSRFValidationError(f"Access to localhost/internal host '{hostname}' is strictly forbidden (SSRF)")

    return hostname, lower_host


def _try_parse_ip_literal(hostname: str) -> str | None:
    """hostname が IP リテラルであれば正規化文字列を返す。ドメイン名なら None。"""
    try:
        ipaddress.ip_address(hostname)
        return hostname
    except ValueError:
        return None


def _validate_ip_addresses(
    url: str,
    lower_host: str,
    ip_strings: list[str],
    allow_local: bool,
    effective_networks: list[str],
    effective_hosts: list[str],
) -> None:
    """解決済み IP アドレス文字列リストを SSRF ポリシーに従って検証する。"""
    lower_effective_hosts = [h.lower() for h in effective_hosts]

    for ip_str in ip_strings:
        try:
            ip = ipaddress.ip_address(ip_str)
        except ValueError:
            continue

        if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
            ip = ip.ipv4_mapped
            ip_str = str(ip)

        # メタデータ IP は許可リストの有無にかかわらず常時ブロック (絶対拒否)
        if ip_str in BLOCKED_EXACT_IPS:
            raise SSRFValidationError(f"Access to cloud metadata IP '{ip_str}' is strictly forbidden (SSRF)")

        if not allow_local:
            # SECURITY: Unspecified IPs (0.0.0.0, ::) evaluate to False for is_private in some cases
            # and must be explicitly blocked to prevent SSRF bypass.
            if getattr(ip, "is_unspecified", False) and ip.is_unspecified:
                raise SSRFValidationError(f"Access to unspecified IP '{ip_str}' is forbidden (SSRF)")
            if ip.is_loopback:
                raise SSRFValidationError(f"Access to loopback IP '{ip_str}' is forbidden (SSRF)")

            # プライベート接続の許可判定 (P-3: VPC 内ラッパー型 MCP)
            is_host_whitelisted = lower_host in lower_effective_hosts
            is_net_whitelisted = _is_ip_allowed_in_networks(ip, effective_networks)

            if is_host_whitelisted or is_net_whitelisted:
                # 許可リストにマッチしたプライベート IP は通過
                continue

            if ip.is_private:
                raise SSRFValidationError(f"Access to private network IP '{ip_str}' is forbidden (SSRF)")
            if ip.is_link_local:
                raise SSRFValidationError(f"Access to link-local IP '{ip_str}' is forbidden (SSRF)")
            if ip.is_multicast or ip.is_reserved:
                raise SSRFValidationError(f"Access to reserved/multicast IP '{ip_str}' is forbidden (SSRF)")
            if not getattr(ip, "is_global", False):
                raise SSRFValidationError(f"Access to non-global IP '{ip_str}' is forbidden (SSRF)")

    logger.debug("✅ MCP URL '%s' passed SSRF validation", url)


def validate_mcp_url(
    url: str,
    allow_local: bool = False,
    allowed_networks: list[str] | None = None,
    allowed_hosts: list[str] | None = None,
) -> None:
    """
    指定された URL のホスト名および解決先 IP アドレスを検査する。

    :param url: 検証対象の URL (e.g. "https://mcp.external.example.com/sse")
    :param allow_local: ローカル開発環境シミュレータでのプライベート/ループバック IP 許可フラグ
    :param allowed_networks: VPC内等の許可プライベート CIDR リスト (P-3)
    :param allowed_hosts: 許可プライベートホスト名リスト (P-3)
    :raises SSRFValidationError: 禁止された IP 帯またはスキーマの場合
    """
    hostname, lower_host = _parse_and_precheck_url(url, allow_local)
    effective_networks = allowed_networks if allowed_networks is not None else ALLOWED_PRIVATE_NETWORKS
    effective_hosts = allowed_hosts if allowed_hosts is not None else ALLOWED_PRIVATE_HOSTS

    ip_literal = _try_parse_ip_literal(hostname)
    if ip_literal is not None:
        ip_strings = [ip_literal]
    else:
        try:
            addr_info = socket.getaddrinfo(hostname, None)
        except socket.gaierror as exc:
            raise SSRFValidationError(f"Could not resolve hostname '{hostname}': {exc}") from exc
        ip_strings = [str(item[4][0]) for item in addr_info]

    _validate_ip_addresses(url, lower_host, ip_strings, allow_local, effective_networks, effective_hosts)


async def validate_mcp_url_async(
    url: str,
    allow_local: bool = False,
    allowed_networks: list[str] | None = None,
    allowed_hosts: list[str] | None = None,
) -> None:
    """
    validate_mcp_url の非同期版。
    IP リテラルは即座に検証し、ドメイン名のみ asyncio.to_thread でイベントループをブロックせず DNS 解決する。
    """
    hostname, lower_host = _parse_and_precheck_url(url, allow_local)
    effective_networks = allowed_networks if allowed_networks is not None else ALLOWED_PRIVATE_NETWORKS
    effective_hosts = allowed_hosts if allowed_hosts is not None else ALLOWED_PRIVATE_HOSTS

    ip_literal = _try_parse_ip_literal(hostname)
    if ip_literal is not None:
        ip_strings = [ip_literal]
    else:
        try:
            addr_info = await asyncio.to_thread(socket.getaddrinfo, hostname, None)
        except socket.gaierror as exc:
            raise SSRFValidationError(f"Could not resolve hostname '{hostname}': {exc}") from exc
        ip_strings = [str(item[4][0]) for item in addr_info]

    _validate_ip_addresses(url, lower_host, ip_strings, allow_local, effective_networks, effective_hosts)
