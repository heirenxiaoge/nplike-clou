#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""给 Cloudflare 前置的资源站 API 钉一个能连通的边缘 IP。

问题：7 个采集站里有 5 个（wujin/zuidazy/yinghua/niuniu/jisu）走 Cloudflare，
而本机网络对 CF 的**部分边缘 IP** 是「SYN 发出去没回包」的状态——系统 DNS
正好返回那种 IP 时，requests 会一直挂到 25s 超时，采集看起来就是「卡住不动」。
（这个结论和 App 端 workers.dev 的坑是同一个：同网段内部分 IP 通、部分被 RST/黑洞。）

做法：
- 每个 host 先看系统 DNS 给的 IP，逐个 TCP 443 探测（3s），第一个连通的就用；
- 全都不通（或解析失败）就从 `CF_EDGE` 里挑一个连通性最好的边缘 IP 顶上
  —— CF 的边缘是 anycast，SNI 还是原域名，所以随便哪个可用边缘 IP 都能服务任何 CF 站点；
- 用 `socket.getaddrinfo` 补丁生效，进程内所有 requests/urllib 调用自动走钉住的 IP。

只影响本进程；失败静默回落到系统 DNS，不会让采集直接失败。
"""
from __future__ import annotations

import socket
import time

# 实测在本机能连通的 CF 边缘 IP（2026-11-26，App 端 CloudEdgeDns 同一批实测结论）
CF_EDGE = [
    "104.21.32.1",
    "172.64.80.1",
    "104.21.0.1",
    "104.21.64.1",
    "104.21.96.1",
    "104.21.192.1",
    "172.64.16.1",
    "172.64.112.1",
]

_orig_getaddrinfo = socket.getaddrinfo
_pinned: dict[str, str] = {}


def _tcp_ok(ip: str, port: int = 443, timeout: float = 3.0) -> bool:
    try:
        with socket.create_connection((ip, port), timeout=timeout):
            return True
    except OSError:
        return False


def _system_ips(host: str) -> list[str]:
    try:
        infos = _orig_getaddrinfo(host, 443, socket.AF_INET, socket.SOCK_STREAM)
    except OSError:
        return []
    out: list[str] = []
    for info in infos:
        ip = info[4][0]
        if ip not in out:
            out.append(ip)
    return out


def pick_ip(host: str) -> str | None:
    """给 host 挑一个能连的 IP：优先系统 DNS 的地址，其次 CF 边缘。"""
    for ip in _system_ips(host):
        if _tcp_ok(ip):
            return ip
    for ip in CF_EDGE:
        if _tcp_ok(ip):
            return ip
    return None


def _install_patch() -> None:
    if getattr(socket.getaddrinfo, "_cfpin", False):
        return

    def patched(host, port, family=0, type=0, proto=0, flags=0):
        ip = _pinned.get(host)
        if ip is None:
            return _orig_getaddrinfo(host, port, family, type, proto, flags)
        return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (ip, port))]

    patched._cfpin = True  # type: ignore[attr-defined]
    socket.getaddrinfo = patched  # type: ignore[assignment]


def from_url(url: str) -> str:
    from urllib.parse import urlparse

    return (urlparse(url).hostname or "").strip()


def pin_hosts(hosts: list[str], log=print) -> dict[str, str]:
    """探测并钉住一批 host；返回 {host: ip}。"""
    _install_patch()
    started = time.time()
    for host in hosts:
        if not host or host in _pinned:
            continue
        ip = pick_ip(host)
        if ip:
            _pinned[host] = ip
        else:
            log(f"[cfpin] {host} 没有可用 IP，回落到系统 DNS")
    if _pinned:
        detail = "，".join(f"{h}→{ip}" for h, ip in _pinned.items())
        log(f"[cfpin] 钉住 {len(_pinned)} 个域名（{time.time() - started:.1f}s）：{detail}")
    return dict(_pinned)


def status() -> dict[str, str]:
    return dict(_pinned)


def repin(host: str, log=print) -> str | None:
    """原来的 IP 挂了：重新探一个（系统 DNS 里换一个，或换边缘 IP）。"""
    _pinned.pop(host, None)
    ip = pick_ip(host)
    if ip:
        _pinned[host] = ip
        log(f"[cfpin] {host} 换到 {ip}")
    return ip


if __name__ == "__main__":
    import sys

    pin_hosts(sys.argv[1:])
