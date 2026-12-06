"""Public HTTPS tunnel bridge (reuses local/sibling cloudflared or falls back to Windows OpenSSH) & LAN IP helper."""
from __future__ import annotations

import ipaddress
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from typing import Callable
import urllib.error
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


def _clean_tunnel_env() -> dict[str, str]:
    """Return process env with proxy variables removed so cloudflared/ssh connect directly."""
    env = os.environ.copy()
    for key in _PROXY_ENV_KEYS:
        env.pop(key, None)
    return env


def _verify_tunnel_ping(origin: str, ping_path: str, timeout: float = 14.0) -> bool:
    """Verify end-to-end HTTPS reachability of a public tunnel directly (bypassing local proxy)."""
    if not origin or not ping_path:
        return True
    url = origin.rstrip("/") + "/" + ping_path.lstrip("/")
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    deadline = time.monotonic() + max(3.0, timeout)
    while time.monotonic() < deadline:
        rem = deadline - time.monotonic()
        if rem <= 0:
            break
        try:
            req = urllib.request.Request(
                url,
                headers={"X-Pinggy-No-Screen": "1", "User-Agent": "AITeamTunnelCheck/1.0"},
            )
            with opener.open(req, timeout=min(6.0, max(1.5, rem))) as resp:
                if getattr(resp, "status", 200) == 200:
                    return True
        except Exception:
            pass
        sleep_s = min(1.5, max(0.0, deadline - time.monotonic()))
        if sleep_s > 0:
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
        proc.terminate()
        proc.wait(timeout=2)
    except Exception:
        try:
            proc.kill()
            proc.wait(timeout=1)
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


def _launch_cloudflared_once(
    cf_bin: str,
    local_port: int,
    *,
    ping_path: str = "",
    timeout: int = 22,
) -> tuple[subprocess.Popen, str]:
    flags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
    proc = subprocess.Popen(
        [
            cf_bin,
            "tunnel",
            "--no-autoupdate",
            "--protocol",
            "http2",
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
                m = re.search(r"https://([a-z0-9-]+\.trycloudflare\.com)", line)
                if m and host_box[0] is None:
                    host_box[0] = m.group(1)
                    url_ready.set()
                if "Registered tunnel connection" in line:
                    conn_ready.set()
                if "status 429" in line or "Tunnelstore request failed" in line:
                    failed.set()
                    url_ready.set()
        except Exception:
            pass
        finally:
            url_ready.set()
            conn_ready.set()

    threading.Thread(target=_reader, daemon=True).start()
    url_ready.wait(min(timeout, 18))
    if failed.is_set() or not host_box[0] or proc.poll() is not None:
        _kill_proc(proc)
        tail = logs[-1] if logs else "Cloudflare 隧道超时"
        raise OSError(f"Cloudflare 隧道建立失败：{tail[:140]}")

    # Wait for edge connector registration before handing out URL
    conn_ready.wait(10.0)
    if proc.poll() is not None:
        _kill_proc(proc)
        tail = logs[-1] if logs else "Cloudflare 隧道注册连接失败"
        raise OSError(f"Cloudflare 隧道建立失败：{tail[:140]}")

    host = host_box[0]
    if ping_path and not _verify_tunnel_ping(f"https://{host}", ping_path, timeout=14.0):
        _kill_proc(proc)
        raise OSError("Cloudflare 隧道已分配域名但外网连通性探测超时")
    return proc, host


def _launch_cloudflared(
    cf_bin: str,
    local_port: int,
    *,
    ping_path: str = "",
    timeout: int = 22,
    retries: int = 3,
) -> tuple[subprocess.Popen, str]:
    last_exc: Exception | None = None
    for attempt in range(max(1, retries)):
        try:
            return _launch_cloudflared_once(
                cf_bin,
                local_port,
                ping_path=ping_path,
                timeout=timeout,
            )
        except Exception as exc:
            last_exc = exc
            if attempt + 1 < retries:
                # Shared campus NAT occasionally gets transient 429; short backoff recovers cleanly
                time.sleep(2.5 if attempt == 0 else 4.5)
    assert last_exc is not None
    raise last_exc


def _launch_ssh_tunnel(
    local_port: int,
    *,
    ping_path: str = "",
    timeout: int = 22,
    on_origin_change: Callable[[subprocess.Popen, str], None] | None = None,
) -> tuple[subprocess.Popen, str]:
    ssh_bin = shutil.which("ssh")
    if not ssh_bin and sys.platform == "win32":
        cand = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "OpenSSH" / "ssh.exe"
        if cand.is_file():
            ssh_bin = str(cand)
    if not ssh_bin:
        raise FileNotFoundError("未找到系统自带 ssh 客户端")

    null_file = "NUL" if sys.platform == "win32" else "/dev/null"
    flags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
    base_opts = [
        "-o", "StrictHostKeyChecking=no",
        "-o", f"UserKnownHostsFile={null_file}",
        "-o", "ServerAliveInterval=25",
        "-o", "ServerAliveCountMax=3",
        "-o", "ExitOnForwardFailure=yes",
        "-o", "ConnectTimeout=10",
        "-o", "GSSAPIAuthentication=no",
    ]
    askpass = None
    clean_env = _clean_tunnel_env()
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
                [ssh_bin, *base_opts, "-R", f"80:127.0.0.1:{int(local_port)}", "nokey@localhost.run"],
                r"https://([a-z0-9.-]+\.lhr\.life)",
                clean_env,
                min(15, timeout),
            ),
            (
                [
                    ssh_bin, "-p", "443", *base_opts, *pinggy_opts,
                    f"-R0:127.0.0.1:{int(local_port)}", "x:pass@a.pinggy.io",
                ],
                r"https://([a-z0-9.-]+\.(?:pinggy-free\.link|free\.pinggy\.net|pinggy\.link))",
                pinggy_env,
                max(18, timeout),
            ),
        ]
        last_err = "请检查网络连接"
        for cmd, pattern, p_env, wait_s in providers:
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

            def _reader(p=proc, pat=pattern, hb=host_box, r=ready, lg=logs) -> None:
                assert p.stdout is not None
                try:
                    for line in p.stdout:
                        if len(lg) < 40 and line.strip():
                            lg.append(line.strip())
                        m = re.search(pat, line)
                        if m:
                            new_host = m.group(1)
                            if hb[0] is None:
                                hb[0] = new_host
                                r.set()
                            elif new_host != hb[0]:
                                hb[0] = new_host
                                if on_origin_change is not None:
                                    try:
                                        on_origin_change(p, f"https://{new_host}")
                                    except Exception:
                                        pass
                except Exception:
                    pass
                finally:
                    r.set()

            threading.Thread(target=_reader, daemon=True).start()
            ready.wait(wait_s)
            if host_box[0] and proc.poll() is None:
                host = host_box[0]
                if not ping_path or _verify_tunnel_ping(f"https://{host}", ping_path, timeout=12.0):
                    return proc, host
                last_err = f"{host} 外网探测不可达"
            _kill_proc(proc)
            if logs:
                last_err = logs[-1]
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
        self._proc: subprocess.Popen | None = None
        self.public_origin: str = ""  # e.g. https://xxxx.trycloudflare.com
        self.tunnel_kind: str = ""  # "Cloudflare" | "内置 SSH"
        self.last_error: str = ""

    @property
    def active(self) -> bool:
        with self._lock:
            return bool(self._proc and self._proc.poll() is None and self.public_origin)

    def _on_rotated_origin(self, proc: subprocess.Popen, new_origin: str) -> None:
        with self._lock:
            if self._proc is proc and new_origin:
                self.public_origin = new_origin

    def verify_alive(self, ping_path: str, timeout: float = 6.0) -> bool:
        with self._lock:
            if not (self._proc and self._proc.poll() is None and self.public_origin):
                return False
            origin = self.public_origin
        return _verify_tunnel_ping(origin, ping_path, timeout=timeout)

    def start(self, local_port: int, *, ping_path: str = "") -> tuple[str, str]:
        with self._lock:
            if self._proc and self._proc.poll() is None and self.public_origin:
                return self.public_origin, self.tunnel_kind
            self._stop_locked()

        proc: subprocess.Popen | None = None
        host = ""
        kind = ""
        cf_err = ""
        cf_bin = find_cloudflared()
        if cf_bin:
            try:
                proc, host = _launch_cloudflared(cf_bin, local_port, ping_path=ping_path)
                kind = "Cloudflare"
            except Exception as exc:
                cf_err = str(exc)
                proc = None
                host = ""
        if not host:
            proc, host = _launch_ssh_tunnel(
                local_port,
                ping_path=ping_path,
                on_origin_change=self._on_rotated_origin,
            )
            kind = "内置 SSH"

        origin = f"https://{host}"
        with self._lock:
            self._proc = proc
            self.public_origin = origin
            self.tunnel_kind = kind
            self.last_error = cf_err if kind != "Cloudflare" else ""
        return origin, kind

    def _stop_locked(self) -> None:
        proc = self._proc
        self._proc = None
        self.public_origin = ""
        self.tunnel_kind = ""
        self.last_error = ""
        _kill_proc(proc)

    def stop(self) -> None:
        with self._lock:
            self._stop_locked()
