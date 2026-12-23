"""Public HTTPS tunnel bridge (parallel Cloudflare + OpenSSH race, DoH-verified) & LAN IP helper."""
from __future__ import annotations

import http.client
import ipaddress
import json
import os
from pathlib import Path
import re
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
from typing import Callable
import urllib.error
import urllib.parse
import urllib.request

from .paths import get_app_dir

_PROXY_ENV_KEYS = (
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "http_proxy",
    "https_proxy",
    "all_proxy",
)

_CF_HOST_RE = re.compile(r"https://([a-z0-9-]+\.trycloudflare\.com)")
_DOH_ENDPOINTS = (
    "https://223.5.5.5/resolve",
    "https://1.1.1.1/dns-query",
)


def _clean_tunnel_env() -> dict[str, str]:
    """Return process env with proxy variables removed so cloudflared/ssh connect directly."""
    env = os.environ.copy()
    for key in _PROXY_ENV_KEYS:
        env.pop(key, None)
    return env


def _doh_resolve_ipv4(host: str, timeout: float = 2.5) -> list[str]:
    """Resolve fresh tunnel hostnames via IP-literal DoH so Windows Dnscache never caches NXDOMAIN."""
    if not host:
        return []
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    qname = urllib.parse.quote(host, safe="")
    for base in _DOH_ENDPOINTS:
        try:
            req = urllib.request.Request(
                f"{base}?name={qname}&type=A",
                headers={"Accept": "application/dns-json", "User-Agent": "AITeamTunnelCheck/1.0"},
            )
            with opener.open(req, timeout=max(0.8, timeout)) as resp:
                if resp.status != 200:
                    continue
                data = json.loads(resp.read(8192))
            answers = data.get("Answer") if isinstance(data, dict) else None
            if not isinstance(answers, list):
                continue
            ips: list[str] = []
            for row in answers:
                if not isinstance(row, dict) or row.get("type") != 1:
                    continue
                ip = str(row.get("data") or "").strip()
                try:
                    ipaddress.IPv4Address(ip)
                    if ip not in ips:
                        ips.append(ip)
                except ValueError:
                    continue
            if ips:
                return ips
        except (OSError, ValueError):
            continue
    return []


def _https_ping_pinned(host: str, ip: str, ping_path: str, timeout: float = 4.5) -> bool:
    """Verify /api/ping over TLS directly to a DoH-resolved IP (with proper SNI + cert verification)."""
    path = "/" + ping_path.lstrip("/")
    ctx = ssl.create_default_context()
    raw_sock: socket.socket | None = None
    tls_sock: ssl.SSLSocket | None = None
    try:
        raw_sock = socket.create_connection((ip, 443), timeout=max(1.0, timeout))
        raw_sock.settimeout(max(1.0, timeout))
        tls_sock = ctx.wrap_socket(raw_sock, server_hostname=host)
        conn = http.client.HTTPSConnection(host, 443, timeout=max(1.0, timeout), context=ctx)
        conn.sock = tls_sock
        conn.request(
            "GET",
            path,
            headers={
                "Host": host,
                "X-Pinggy-No-Screen": "1",
                "User-Agent": "AITeamTunnelCheck/1.0",
                "Connection": "close",
            },
        )
        resp = conn.getresponse()
        body = resp.read(2048)
        conn.close()
        if resp.status != 200:
            return False
        info = json.loads(body)
        return isinstance(info, dict) and info.get("ok") is True and info.get("v") == 1 and "pc" in info
    except (OSError, ValueError, ssl.SSLError, http.client.HTTPException):
        return False
    finally:
        for s in (tls_sock, raw_sock):
            if s is not None:
                try:
                    s.close()
                except OSError:
                    pass


def _verify_tunnel_ping(
    origin: str,
    ping_path: str,
    timeout: float = 12.0,
    cancel_event: threading.Event | None = None,
) -> bool:
    """Probe the application itself using DoH + pinned-IP TLS first to avoid Windows negative DNS caching."""
    if not origin or not ping_path:
        return True
    parsed = urllib.parse.urlsplit(origin)
    host = parsed.hostname or ""
    url = origin.rstrip("/") + "/" + ping_path.lstrip("/")
    req = urllib.request.Request(
        url,
        headers={
            "X-Pinggy-No-Screen": "1",
            "User-Agent": "AITeamTunnelCheck/1.0",
        },
    )
    direct = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    started = time.monotonic()
    deadline = started + max(2.5, timeout)

    while time.monotonic() < deadline:
        if cancel_event is not None and cancel_event.is_set():
            return False
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False

        # 1. Prefer DoH IPv4 resolution + pinned-IP TLS verify (avoids poisoning Windows Dnscache with NXDOMAIN)
        ips = _doh_resolve_ipv4(host, timeout=min(2.2, remaining)) if (parsed.scheme == "https" and host) else []
        if cancel_event is not None and cancel_event.is_set():
            return False
        if ips:
            rem2 = deadline - time.monotonic()
            if rem2 > 0 and _https_ping_pinned(host, ips[0], ping_path, timeout=min(4.5, rem2)):
                return True
        elif (time.monotonic() - started) >= 2.0 or parsed.scheme != "https":
            # 2. Fallback to direct OS resolver only after giving fresh DNS a brief grace window
            rem2 = deadline - time.monotonic()
            if rem2 > 0:
                try:
                    with direct.open(req, timeout=min(4.5, rem2)) as resp:
                        if resp.status == 200 and resp.geturl() == url:
                            info = json.loads(resp.read(2048))
                            if isinstance(info, dict) and info.get("ok") is True and info.get("v") == 1 and "pc" in info:
                                return True
                except (OSError, ValueError):
                    pass

        sleep_s = min(0.45, max(0.0, deadline - time.monotonic()))
        if sleep_s <= 0:
            break
        if cancel_event is not None:
            if cancel_event.wait(sleep_s):
                return False
        else:
            time.sleep(sleep_s)
    return False


def local_lan_ips() -> list[str]:
    """Return ordered list of non-loopback local IPv4 addresses for LAN mobile pairing."""
    candidates: list[str] = []
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            probe.connect(("192.0.2.1", 9))
            candidates.append(probe.getsockname()[0])
    except OSError:
        pass
    try:
        for row in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            candidates.append(row[4][0])
    except OSError:
        pass

    cleaned: list[str] = []
    for ip in candidates:
        if not ip or ip in cleaned or ip == "0.0.0.0":
            continue
        try:
            addr = ipaddress.ip_address(ip)
            if addr.is_loopback or addr.is_link_local:
                continue
        except ValueError:
            continue
        cleaned.append(ip)
    return cleaned or ["127.0.0.1"]


def _kill_proc(proc: subprocess.Popen | None) -> None:
    if proc is None:
        return
    try:
        if proc.poll() is None:
            proc.terminate()
            proc.wait(timeout=1.5)
    except Exception:
        try:
            proc.kill()
            proc.wait(timeout=1.0)
        except Exception:
            pass


def find_cloudflared() -> str | None:
    """Locate cloudflared binary in app dir, app bin/ dir, or PATH."""
    names = (
        ("cloudflared.exe", "cloudflared-windows-amd64.exe", "cloudflared-windows-arm64.exe")
        if sys.platform == "win32"
        else ("cloudflared",)
    )
    app_dir = get_app_dir()
    search_dirs = [
        app_dir,
        app_dir / "bin",
    ]
    for folder in search_dirs:
        if not folder.is_dir():
            continue
        for name in names:
            cand = folder / name
            if cand.is_file():
                return str(cand)
    return shutil.which("cloudflared")


def _find_ssh_bin() -> str | None:
    ssh_bin = shutil.which("ssh")
    if not ssh_bin and sys.platform == "win32":
        cand = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "OpenSSH" / "ssh.exe"
        if cand.is_file():
            ssh_bin = str(cand)
    return ssh_bin


def _wait_event_cancellable(
    ev: threading.Event,
    timeout: float,
    cancel_event: threading.Event | None,
) -> bool:
    deadline = time.monotonic() + max(0.0, timeout)
    while not ev.is_set():
        if cancel_event is not None and cancel_event.is_set():
            return False
        rem = deadline - time.monotonic()
        if rem <= 0:
            return False
        ev.wait(min(0.2, rem))
    return True


def _launch_cloudflared_once(
    cf_bin: str,
    local_port: int,
    *,
    ping_path: str = "",
    timeout: int = 14,
    cancel_event: threading.Event | None = None,
    on_exit: Callable[[subprocess.Popen], None] | None = None,
) -> tuple[subprocess.Popen, str]:
    flags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
    proc = subprocess.Popen(
        [
            cf_bin,
            "tunnel",
            "--no-autoupdate",
            "--protocol",
            "http2",
            "--edge-ip-version",
            "4",
            "--url",
            f"http://127.0.0.1:{int(local_port)}",
        ],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        creationflags=flags,
        env=_clean_tunnel_env(),
    )
    host_box: list[str | None] = [None]
    url_ready = threading.Event()
    conn_ready = threading.Event()
    failed = threading.Event()
    logs: list[str] = []

    def _reader() -> None:
        assert proc.stdout is not None
        try:
            for line in proc.stdout:
                s = line.strip()
                if s and len(logs) < 60:
                    logs.append(s)
                if (
                    "status 429" in line
                    or "Tunnelstore request failed" in line
                    or "failed to request quick Tunnel" in line
                ):
                    failed.set()
                    url_ready.set()
                    continue
                m = _CF_HOST_RE.search(line)
                if m and m.group(1) != "api.trycloudflare.com" and host_box[0] is None:
                    host_box[0] = m.group(1)
                    url_ready.set()
                if "Registered tunnel connection" in line:
                    conn_ready.set()
        except Exception:
            pass
        finally:
            url_ready.set()
            conn_ready.set()
            if on_exit is not None:
                try:
                    on_exit(proc)
                except Exception:
                    pass

    threading.Thread(target=_reader, daemon=True).start()
    _wait_event_cancellable(url_ready, min(timeout, 10), cancel_event)
    if (cancel_event is not None and cancel_event.is_set()) or failed.is_set() or not host_box[0] or proc.poll() is not None:
        _kill_proc(proc)
        tail = logs[-1] if logs else "Cloudflare 隧道超时"
        raise OSError(f"Cloudflare 隧道建立失败：{tail[:140]}")

    # Wait for edge connector registration before verifying URL
    _wait_event_cancellable(conn_ready, min(8.0, timeout), cancel_event)
    if (cancel_event is not None and cancel_event.is_set()) or not conn_ready.is_set() or proc.poll() is not None:
        _kill_proc(proc)
        tail = logs[-1] if logs else "Cloudflare 隧道注册连接超时"
        raise OSError(f"Cloudflare 隧道建立失败：{tail[:140]}")

    host = host_box[0]
    if ping_path and not _verify_tunnel_ping(
        f"https://{host}",
        ping_path,
        timeout=12.0,
        cancel_event=cancel_event,
    ):
        _kill_proc(proc)
        raise OSError("Cloudflare 隧道已分配域名但外网连通性探测超时")
    if cancel_event is not None and cancel_event.is_set():
        _kill_proc(proc)
        raise OSError("隧道启动已取消")
    return proc, host


def _ssh_base_opts() -> list[str]:
    null_file = "NUL" if sys.platform == "win32" else "/dev/null"
    return [
        "-T",
        "-o", "StrictHostKeyChecking=no",
        "-o", f"UserKnownHostsFile={null_file}",
        "-o", "ServerAliveInterval=15",
        "-o", "ServerAliveCountMax=3",
        "-o", "TCPKeepAlive=yes",
        "-o", "ExitOnForwardFailure=yes",
        "-o", "ConnectTimeout=8",
        "-o", "GSSAPIAuthentication=no",
    ]


def _launch_ssh_provider(
    cmd: list[str],
    pattern: str,
    p_env: dict[str, str],
    wait_s: float,
    *,
    ping_path: str = "",
    verify_timeout: float = 9.0,
    on_origin_change: Callable[[subprocess.Popen, str], None] | None = None,
    on_exit: Callable[[subprocess.Popen], None] | None = None,
    cancel_event: threading.Event | None = None,
) -> tuple[subprocess.Popen, str]:
    flags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        creationflags=flags,
        env=p_env,
    )
    host_box: list[str | None] = [None]
    ready = threading.Event()
    logs: list[str] = []

    def _reader() -> None:
        assert proc.stdout is not None
        try:
            for line in proc.stdout:
                s = line.strip()
                if s and len(logs) < 40:
                    logs.append(s)
                m = re.search(pattern, line)
                if m:
                    new_host = m.group(1)
                    if host_box[0] is None:
                        host_box[0] = new_host
                        ready.set()
                    elif new_host != host_box[0]:
                        host_box[0] = new_host
                        if on_origin_change is not None:
                            try:
                                on_origin_change(proc, f"https://{new_host}")
                            except Exception:
                                pass
        except Exception:
            pass
        finally:
            ready.set()
            if on_exit is not None:
                try:
                    on_exit(proc)
                except Exception:
                    pass

    threading.Thread(target=_reader, daemon=True).start()
    _wait_event_cancellable(ready, wait_s, cancel_event)
    if cancel_event is not None and cancel_event.is_set():
        _kill_proc(proc)
        raise OSError("隧道启动已取消")
    if host_box[0] and proc.poll() is None:
        host = host_box[0]
        if not ping_path or _verify_tunnel_ping(
            f"https://{host}",
            ping_path,
            timeout=verify_timeout,
            cancel_event=cancel_event,
        ):
            if cancel_event is not None and cancel_event.is_set():
                _kill_proc(proc)
                raise OSError("隧道启动已取消")
            return proc, host
        _kill_proc(proc)
        raise OSError(f"{host} 外网探测不可达")
    _kill_proc(proc)
    tail = logs[-1] if logs else "SSH 隧道连接超时"
    raise OSError(tail[:140])


def _launch_localhost_run(
    local_port: int,
    *,
    ping_path: str = "",
    timeout: float = 12.0,
    on_origin_change: Callable[[subprocess.Popen, str], None] | None = None,
    on_exit: Callable[[subprocess.Popen], None] | None = None,
    cancel_event: threading.Event | None = None,
) -> tuple[subprocess.Popen, str]:
    ssh_bin = _find_ssh_bin()
    if not ssh_bin:
        raise FileNotFoundError("未找到系统自带 ssh 客户端")
    cmd = [ssh_bin, *_ssh_base_opts(), "-R", f"80:127.0.0.1:{int(local_port)}", "nokey@localhost.run"]
    return _launch_ssh_provider(
        cmd,
        r"https://([a-z0-9.-]+\.lhr\.life)",
        _clean_tunnel_env(),
        timeout,
        ping_path=ping_path,
        verify_timeout=9.0,
        on_origin_change=on_origin_change,
        on_exit=on_exit,
        cancel_event=cancel_event,
    )


def _launch_ssh_fallbacks(
    local_port: int,
    *,
    ping_path: str = "",
    on_origin_change: Callable[[subprocess.Popen, str], None] | None = None,
    on_exit: Callable[[subprocess.Popen], None] | None = None,
    cancel_event: threading.Event | None = None,
) -> tuple[subprocess.Popen, str]:
    ssh_bin = _find_ssh_bin()
    if not ssh_bin:
        raise FileNotFoundError("未找到系统自带 ssh 客户端")

    base_opts = _ssh_base_opts()
    clean_env = _clean_tunnel_env()
    askpass = None
    pinggy_env = clean_env.copy()
    try:
        if sys.platform == "win32":
            tf = tempfile.NamedTemporaryFile("w", suffix=".bat", prefix="aiteam-ssh-", delete=False)
            tf.write("@echo.\n")
            tf.close()
            askpass = tf.name
        else:
            tf = tempfile.NamedTemporaryFile("w", suffix=".sh", prefix="aiteam-ssh-", delete=False)
            tf.write("#!/bin/sh\necho\n")
            tf.close()
            os.chmod(tf.name, 0o700)
            askpass = tf.name
        pinggy_env["SSH_ASKPASS"] = askpass
        pinggy_env["SSH_ASKPASS_REQUIRE"] = "force"
        pinggy_env["DISPLAY"] = "none"

        pinggy_opts = [
            "-o", "PubkeyAuthentication=no",
            "-o", "IdentitiesOnly=yes",
            "-o", "PreferredAuthentications=password,keyboard-interactive,none",
        ]
        providers = [
            (
                [ssh_bin, *base_opts, "-R", f"80:127.0.0.1:{int(local_port)}", "serveo.net"],
                r"https://([a-z0-9.-]+\.(?:serveousercontent\.com|serveo\.net))",
                clean_env,
                9.0,
            ),
            (
                [
                    ssh_bin, "-p", "443", *base_opts, *pinggy_opts,
                    f"-R0:127.0.0.1:{int(local_port)}", "x:pass@a.pinggy.io",
                ],
                r"https://([a-z0-9.-]+\.(?:pinggy-free\.link|free\.pinggy\.net|pinggy\.link))",
                pinggy_env,
                11.0,
            ),
        ]
        last_err = "请检查网络连接"
        for cmd, pattern, p_env, wait_s in providers:
            if cancel_event is not None and cancel_event.is_set():
                raise OSError("隧道启动已取消")
            try:
                return _launch_ssh_provider(
                    cmd,
                    pattern,
                    p_env,
                    wait_s,
                    ping_path=ping_path,
                    verify_timeout=8.0,
                    on_origin_change=on_origin_change,
                    on_exit=on_exit,
                    cancel_event=cancel_event,
                )
            except OSError as exc:
                last_err = str(exc)
        raise OSError(f"未能建立外网 HTTPS 隧道：{last_err[:140]}")
    finally:
        if askpass:
            try:
                os.unlink(askpass)
            except OSError:
                pass


class RemoteTunnelBridge:
    """Manages an optional public HTTPS tunnel pointing to the local remote API server."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._generation = 0
        self._proc: subprocess.Popen | None = None
        self.public_origin: str = ""  # e.g. https://xxxx.trycloudflare.com
        self.tunnel_kind: str = ""  # "Cloudflare" | "内置 SSH"
        self.last_error: str = ""
        self._on_state_change: Callable[[], None] | None = None

    def set_on_state_change(self, cb: Callable[[], None] | None) -> None:
        self._on_state_change = cb

    def _notify_state_change(self) -> None:
        cb = self._on_state_change
        if cb is not None:
            try:
                cb()
            except Exception:
                pass

    @property
    def active(self) -> bool:
        with self._lock:
            return bool(self._proc and self._proc.poll() is None and self.public_origin)

    def _on_rotated_origin(self, proc: subprocess.Popen, new_origin: str) -> None:
        changed = False
        with self._lock:
            if self._proc is proc and new_origin and new_origin != self.public_origin:
                self.public_origin = new_origin
                changed = True
        if changed:
            self._notify_state_change()

    def _on_proc_exit(self, proc: subprocess.Popen) -> None:
        changed = False
        with self._lock:
            if self._proc is proc:
                self._proc = None
                self.public_origin = ""
                self.tunnel_kind = ""
                self.last_error = "外网隧道连接已断开，请重新开启或重建隧道"
                changed = True
        if changed:
            self._notify_state_change()

    def verify_alive(self, ping_path: str, timeout: float = 6.0) -> bool:
        with self._lock:
            if not (self._proc and self._proc.poll() is None and self.public_origin):
                return False
            origin = self.public_origin
        return _verify_tunnel_ping(origin, ping_path, timeout=timeout)

    def start(self, local_port: int, *, ping_path: str = "", replace: bool = False) -> tuple[str, str]:
        with self._lock:
            if not replace and self._proc and self._proc.poll() is None and self.public_origin:
                return self.public_origin, self.tunnel_kind
            self._generation += 1
            generation = self._generation

        cf_bin = find_cloudflared()
        ssh_bin = _find_ssh_bin()
        if not cf_bin and not ssh_bin:
            raise FileNotFoundError("未找到 cloudflared 或系统自带 ssh 客户端")

        # Race Cloudflare and localhost.run in parallel:
        # - If Cloudflare wins (or finishes within a 3.5s preference grace after SSH), pick Cloudflare (multi-edge, stable URL).
        # - If Cloudflare hits 429 or stalls, localhost.run is already ready in ~3-5s with zero sequential wait!
        race_cond = threading.Condition()
        winners: dict[str, tuple[subprocess.Popen, str]] = {}
        errors: dict[str, str] = {}
        finished: set[str] = set()
        cancel_cf = threading.Event()
        cancel_lhr = threading.Event()
        expected: set[str] = set()

        def _cf_worker() -> None:
            assert cf_bin is not None
            try:
                p, h = _launch_cloudflared_once(
                    cf_bin,
                    local_port,
                    ping_path=ping_path,
                    timeout=14,
                    cancel_event=cancel_cf,
                    on_exit=self._on_proc_exit,
                )
                with race_cond:
                    if cancel_cf.is_set():
                        _kill_proc(p)
                    else:
                        winners["cf"] = (p, h)
                    finished.add("cf")
                    race_cond.notify_all()
            except Exception as exc:
                with race_cond:
                    errors["cf"] = str(exc)
                    finished.add("cf")
                    race_cond.notify_all()

        def _lhr_worker() -> None:
            try:
                p, h = _launch_localhost_run(
                    local_port,
                    ping_path=ping_path,
                    timeout=12.0,
                    on_origin_change=self._on_rotated_origin,
                    on_exit=self._on_proc_exit,
                    cancel_event=cancel_lhr,
                )
                with race_cond:
                    if cancel_lhr.is_set():
                        _kill_proc(p)
                    else:
                        winners["lhr"] = (p, h)
                    finished.add("lhr")
                    race_cond.notify_all()
            except Exception as exc:
                with race_cond:
                    errors["lhr"] = str(exc)
                    finished.add("lhr")
                    race_cond.notify_all()

        if cf_bin:
            expected.add("cf")
            threading.Thread(target=_cf_worker, daemon=True).start()
        if ssh_bin:
            expected.add("lhr")
            threading.Thread(target=_lhr_worker, daemon=True).start()

        chosen_proc: subprocess.Popen | None = None
        chosen_host = ""
        chosen_kind = ""
        cf_note = ""

        with race_cond:
            lhr_ready_at: float | None = None
            cf_grace_sec = 3.5
            while True:
                if "cf" in winners:
                    chosen_proc, chosen_host = winners.pop("cf")
                    chosen_kind = "Cloudflare"
                    cancel_lhr.set()
                    break
                if "lhr" in winners:
                    cf_still_running = ("cf" in expected) and ("cf" not in finished)
                    if not cf_still_running:
                        chosen_proc, chosen_host = winners.pop("lhr")
                        chosen_kind = "内置 SSH"
                        cf_note = errors.get("cf", "")
                        break
                    if lhr_ready_at is None:
                        lhr_ready_at = time.monotonic()
                    rem_grace = cf_grace_sec - (time.monotonic() - lhr_ready_at)
                    if rem_grace <= 0:
                        chosen_proc, chosen_host = winners.pop("lhr")
                        chosen_kind = "内置 SSH"
                        cf_note = errors.get("cf") or "Cloudflare 响应较慢，已优先启用快速通道"
                        cancel_cf.set()
                        break
                    race_cond.wait(timeout=rem_grace)
                    continue
                if expected.issubset(finished):
                    break
                race_cond.wait(timeout=0.5)

            # Kill any other winner that arrived concurrently
            extras = list(winners.values())
            winners.clear()

        for extra_proc, _ in extras:
            threading.Thread(target=_kill_proc, args=(extra_proc,), daemon=True).start()

        if chosen_proc is None or not chosen_host:
            # Both primary providers failed -> try serveo / pinggy fallback
            fallback_cancel = threading.Event()
            try:
                chosen_proc, chosen_host = _launch_ssh_fallbacks(
                    local_port,
                    ping_path=ping_path,
                    on_origin_change=self._on_rotated_origin,
                    on_exit=self._on_proc_exit,
                    cancel_event=fallback_cancel,
                )
                chosen_kind = "内置 SSH"
                cf_note = errors.get("cf", "")
            except OSError as exc:
                parts = [e for e in (errors.get("cf"), errors.get("lhr"), str(exc)) if e]
                raise OSError("；".join(parts)[:240]) from exc

        origin = f"https://{chosen_host}"
        with self._lock:
            if generation != self._generation:
                _kill_proc(chosen_proc)
                raise OSError("隧道启动已取消")
            previous = self._proc
            self._proc = chosen_proc
            self.public_origin = origin
            self.tunnel_kind = chosen_kind
            self.last_error = cf_note if chosen_kind != "Cloudflare" else ""
        if previous is not None:
            threading.Thread(target=_kill_proc, args=(previous,), daemon=True).start()
        return origin, chosen_kind

    def _stop_locked(self) -> None:
        self._generation += 1
        proc = self._proc
        self._proc = None
        self.public_origin = ""
        self.tunnel_kind = ""
        self.last_error = ""
        if proc is not None:
            threading.Thread(target=_kill_proc, args=(proc,), daemon=True).start()

    def stop(self) -> None:
        with self._lock:
            self._stop_locked()
