"""Authenticated JSON + SSE remote bridge server for the native Android companion app.

Security model:
- Random secret URL prefix (persisted in SQLite settings) + zero web UI exposed on root.
- Hardware-bound trusted devices: the Android app reads real device hardware info (ANDROID_ID,
  brand/model/OS/ABI) and creates a P-256 ECDSA keypair inside Android Keystore.
- First-time pairing requires a short-lived one-time pair code (from QR) AND explicit PC approval.
- Every post-pairing request is authenticated via ECDSA-SHA256 signature over:
      METHOD + "\n" + ROUTE + "\n" + TIMESTAMP + "\n" + NONCE + "\n" + SHA256_HEX(BODY)
  verified against the stored SPKI public key in `trusted_devices` (status == 'trusted').
"""
from __future__ import annotations

import base64
from collections import OrderedDict
import ctypes
from dataclasses import dataclass, field
from datetime import datetime
import gzip
import hashlib
import html
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import mimetypes
import os
from pathlib import Path
import queue
import re
import secrets
import shutil
import socket
import sys
import tempfile
import threading
import time
from typing import Any, Callable
from urllib.parse import parse_qs, unquote, unquote_plus, urlsplit

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
try:
    from PIL import Image, ImageOps
except Exception:  # pragma: no cover
    Image = None  # type: ignore[assignment]
    ImageOps = None  # type: ignore[assignment]

from .models import IMAGE_EXTS, TrustedDevice, now_iso, read_image_path, short_time
from .p2p_udp import P2PManager
from .paths import get_data_dir
from .remote_tunnel import (
    RemoteTunnelBridge,
    local_lan_ips,
    normalize_custom_remote_origin,
    verify_tunnel_ping,
)
from .tts_engine import DEFAULT_RATE, DEFAULT_VOICE, EdgeTtsEngine


MAX_JSON_BODY = 2 * 1024 * 1024
MAX_UPLOAD_BODY = 64 * 1024 * 1024
MAX_CHUNK_BODY = 4 * 1024 * 1024
MAX_CHUNKED_FILE_SIZE = 100 * 1024 * 1024
DEFAULT_UPLOAD_CHUNK = 512 * 1024
UPLOAD_SESSION_TTL = 1800.0  # 30 minutes
PAIR_CODE_TTL = 600  # 10 minutes
TIMESTAMP_SKEW = 600  # ±10 minutes tolerance for phone/PC clock drift
STREAM_CHUNK_SIZE = 64 * 1024
COMPRESSIBLE_EXTS = frozenset({
    ".txt", ".md", ".markdown", ".csv", ".tsv", ".json", ".html", ".htm",
    ".xml", ".svg", ".log", ".py", ".js", ".ts", ".css", ".yaml", ".yml", ".sql",
})
_MD_LINK_RE = re.compile(r"!?\[[^\]]+\]\(((?:[^()\n]|\([^()\n]*\))+)\)")
_MAX_THUMB_CACHE = 96


def _clean_file_path_str(raw_path: str) -> str:
    if not raw_path:
        return ""
    p_str = html.unescape(unquote(raw_path)).strip().strip("<>\"' ")
    if p_str.lower().startswith("file://"):
        p_str = unquote(p_str[7:]).strip()
        if p_str.startswith("/") and len(p_str) >= 3 and p_str[2] == ":":
            p_str = p_str[1:]
    p_str = re.sub(r"#L\d+(?:-L?\d+)?$", "", p_str).strip()
    return p_str


def compute_key_fingerprint(public_key_pem: str) -> str:
    """Compute a stable human-readable SHA-256 fingerprint for an ECDSA SPKI PEM public key."""
    pub = serialization.load_pem_public_key(public_key_pem.encode("utf-8"))
    der = pub.public_bytes(
        encoding=serialization.Encoding.DER,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    digest = hashlib.sha256(der).hexdigest().upper()
    return ":".join(digest[i:i + 2] for i in range(0, 32, 2))


def compute_device_id(android_id: str, public_key_pem: str) -> str:
    """Bind Android hardware ID + Keystore public key into a deterministic 32-hex device ID."""
    pub = serialization.load_pem_public_key(public_key_pem.encode("utf-8"))
    der = pub.public_bytes(
        encoding=serialization.Encoding.DER,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    h = hashlib.sha256()
    h.update((android_id or "").strip().encode("utf-8"))
    h.update(b"|")
    h.update(der)
    return h.hexdigest()[:32]


def verify_ecdsa_signature(public_key_pem: str, message: bytes, signature_b64: str) -> bool:
    """Verify Base64-encoded ASN.1 DER ECDSA-SHA256 signature (compatible with Android SHA256withECDSA)."""
    try:
        pub = serialization.load_pem_public_key(public_key_pem.encode("utf-8"))
        if not isinstance(pub, ec.EllipticCurvePublicKey):
            return False
        sig = base64.b64decode(signature_b64.strip(), validate=True)
        pub.verify(sig, message, ec.ECDSA(hashes.SHA256()))
        return True
    except (ValueError, TypeError, InvalidSignature):
        return False


@dataclass
class PendingPairRequest:
    req_id: str
    device: TrustedDevice
    ip: str
    created_at: float = field(default_factory=time.monotonic)
    decision: str = "pending"  # pending | approved | rejected


@dataclass
class ChunkedUploadSession:
    upload_id: str
    conv_id: str
    raw_name: str
    safe_name: str
    expected_size: int
    target_dir: Path
    part_path: Path
    received_bytes: int = 0
    created_at: float = field(default_factory=time.monotonic)
    updated_at: float = field(default_factory=time.monotonic)


class _MobileHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 64

    def __init__(self, server_address: tuple[str, int], bridge: "MobileRemoteBridge") -> None:
        self.bridge = bridge
        super().__init__(server_address, _MobileAPIHandler)

    def get_request(self):
        sock, addr = super().get_request()
        try:
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
            if hasattr(socket, "SIO_KEEPALIVE_VALS"):
                sock.ioctl(socket.SIO_KEEPALIVE_VALS, (1, 20000, 5000))
        except OSError:
            pass
        return sock, addr

    def handle_error(self, request, client_address) -> None:
        _, exc, _ = __import__("sys").exc_info()
        if isinstance(exc, (ConnectionError, BrokenPipeError, TimeoutError, OSError)):
            return
        super().handle_error(request, client_address)


class _MobileAPIHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    timeout = 120

    def log_message(self, *args) -> None:
        pass

    def _client_ip(self) -> str:
        fwd = (
            self.headers.get("CF-Connecting-IP")
            or self.headers.get("X-Forwarded-For", "").split(",")[0]
            or ""
        ).strip()
        return f"{fwd} (远程)" if fwd else self.client_address[0]

    def _send_bytes(
        self,
        code: int,
        data: bytes,
        mime: str,
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        gzipped = False
        if (
            len(data) >= 1024
            and mime.startswith(("text/", "application/json"))
            and "gzip" in (self.headers.get("Accept-Encoding") or "").lower()
        ):
            data = gzip.compress(data, compresslevel=5)
            gzipped = True
        self.send_response(code)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(data)))
        if gzipped:
            self.send_header("Content-Encoding", "gzip")
            self.send_header("Vary", "Accept-Encoding")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)
        self.wfile.flush()

    def _send_json(self, obj: Any, code: int = 200) -> None:
        raw = json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        self._send_bytes(code, raw, "application/json; charset=utf-8")

    def _read_body(self, max_bytes: int = MAX_JSON_BODY) -> bytes:
        cl = self.headers.get("Content-Length")
        if not cl:
            return b""
        n = int(cl)
        if n < 0 or n > max_bytes:
            raise ValueError(f"请求体过大（上限 {max_bytes // (1024 * 1024)} MB）")
        return self.rfile.read(n) if n else b""

    def do_GET(self) -> None:
        self._handle("GET")

    def do_POST(self) -> None:
        self._handle("POST")

    def _handle(self, method: str) -> None:
        bridge: MobileRemoteBridge = self.server.bridge  # type: ignore[attr-defined]
        parsed = urlsplit(self.path)
        prefix = bridge.prefix
        path = parsed.path
        if not path.startswith(prefix + "/"):
            if method == "POST":
                self.close_connection = True
            self._send_json({"error": "Not Found"}, 404)
            return

        route = path[len(prefix) + 1:].strip("/")
        query = parse_qs(parsed.query)
        client_ip = self._client_ip()

        try:
            # 1. Public health / pairing endpoints (protected by secret prefix + one-time pair_code + ECDSA)
            if method == "GET" and route == "api/ping":
                self._send_json({
                    "ok": True,
                    "pc": bridge.pc_name,
                    "v": 1,
                })
                return

            if method == "POST" and route == "api/pair/request":
                body = self._read_body(MAX_JSON_BODY)
                data = json.loads(body.decode("utf-8"))
                res, status = bridge.handle_pair_request(data, client_ip)
                self._send_json(res, status)
                return

            if method == "GET" and route == "api/pair/status":
                req_id = (query.get("req_id") or [""])[0].strip()
                res, status = bridge.handle_pair_status(req_id)
                self._send_json(res, status)
                return

            # 2. All other endpoints require trusted-device ECDSA authentication!
            is_upload = method == "POST" and route.endswith("/upload")
            is_chunk = method == "POST" and route.endswith("/upload/chunk")
            max_body = MAX_UPLOAD_BODY if is_upload else (MAX_CHUNK_BODY if is_chunk else MAX_JSON_BODY)
            body = self._read_body(max_body) if method == "POST" else b""

            dev, auth_err, auth_code = bridge.authenticate_request(
                method=method,
                route=route,
                headers=self.headers,
                body=body,
                client_ip=client_ip,
            )
            if dev is None:
                self._send_json({"error": auth_err, "code": auth_code}, 401)
                return

            # 3. SSE real-time stream
            if method == "GET" and route == "api/stream":
                self._serve_sse(bridge, dev)
                return

            # 4. Authenticated API routes
            if method == "GET" and route == "api/bootstrap":
                self._send_json(bridge.get_bootstrap_payload(dev))
                return

            m_msgs = re.fullmatch(r"api/conversations/([^/]+)/messages", route)
            if method == "GET" and m_msgs:
                conv_id = unquote(m_msgs.group(1))
                self._send_json(bridge.get_messages_payload(conv_id))
                return

            m_new_conv = re.fullmatch(r"api/projects/([^/]+)/conversations", route)
            if method == "POST" and m_new_conv:
                proj_id = unquote(m_new_conv.group(1))
                payload = json.loads(body.decode("utf-8")) if body else {}
                title = str(payload.get("title") or "新对话").strip() or "新对话"
                res = bridge.dispatch_create_conversation(proj_id, title)
                self._send_json(res, 200 if res.get("ok") else 400)
                return

            m_send = re.fullmatch(r"api/conversations/([^/]+)/send", route)
            if method == "POST" and m_send:
                conv_id = unquote(m_send.group(1))
                payload = json.loads(body.decode("utf-8")) if body else {}
                text = str(payload.get("text") or "").strip()
                attachments = [str(a) for a in (payload.get("attachments") or []) if a]
                client_msg_id = str(payload.get("client_msg_id") or "").strip()
                send_mode = str(payload.get("mode") or "auto").strip().lower()
                voice_mode = bool(payload.get("voice_mode", False))
                res = bridge.dispatch_send_message(
                    conv_id, text, attachments, dev,
                    client_msg_id=client_msg_id,
                    mode=send_mode,
                    voice_mode=voice_mode,
                )
                self._send_json(res, 200 if res.get("ok") else 400)
                return

            m_q_cancel = re.fullmatch(r"api/conversations/([^/]+)/queue/cancel", route)
            if method == "POST" and m_q_cancel:
                conv_id = unquote(m_q_cancel.group(1))
                payload = json.loads(body.decode("utf-8")) if body else {}
                queue_id = str(payload.get("queue_id") or "").strip()
                res = bridge.dispatch_queue_action(conv_id, "cancel", queue_id)
                self._send_json(res, 200 if res.get("ok") else 400)
                return

            m_q_promote = re.fullmatch(r"api/conversations/([^/]+)/queue/promote", route)
            if method == "POST" and m_q_promote:
                conv_id = unquote(m_q_promote.group(1))
                payload = json.loads(body.decode("utf-8")) if body else {}
                queue_id = str(payload.get("queue_id") or "").strip()
                res = bridge.dispatch_queue_action(conv_id, "promote", queue_id)
                self._send_json(res, 200 if res.get("ok") else 400)
                return

            m_stop = re.fullmatch(r"api/conversations/([^/]+)/stop", route)
            if method == "POST" and m_stop:
                conv_id = unquote(m_stop.group(1))
                res = bridge.dispatch_stop(conv_id)
                self._send_json(res)
                return

            m_read = re.fullmatch(r"api/conversations/([^/]+)/read", route)
            if method == "POST" and m_read:
                conv_id = unquote(m_read.group(1))
                res = bridge.dispatch_mark_read(conv_id)
                self._send_json(res, 200 if res.get("ok") else 400)
                return

            m_retry = re.fullmatch(r"api/conversations/([^/]+)/retry", route)
            if method == "POST" and m_retry:
                conv_id = unquote(m_retry.group(1))
                payload = json.loads(body.decode("utf-8")) if body else {}
                msg_id = str(payload.get("message_id") or "").strip()
                res = bridge.dispatch_retry(conv_id, msg_id)
                self._send_json(res, 200 if res.get("ok") else 400)
                return

            if method == "GET" and route == "api/interactions/pending":
                conv_id = (query.get("conv_id") or [""])[0].strip()
                self._send_json({"ok": True, "interactions": bridge.get_pending_interactions_payload(conv_id)})
                return

            m_ix_resp = re.fullmatch(r"api/interactions/([^/]+)/respond", route)
            if method == "POST" and m_ix_resp:
                ix_id = unquote(m_ix_resp.group(1))
                payload = json.loads(body.decode("utf-8")) if body else {}
                res = bridge.dispatch_respond_interaction(ix_id, payload, dev)
                code = 200 if res.get("ok") else (404 if res.get("code") == "NOT_FOUND" else 400)
                self._send_json(res, code)
                return

            m_up_init = re.fullmatch(r"api/conversations/([^/]+)/upload/init", route)
            if method == "POST" and m_up_init:
                conv_id = unquote(m_up_init.group(1))
                payload = json.loads(body.decode("utf-8")) if body else {}
                raw_name = str(payload.get("name") or "upload.bin")
                size = int(payload.get("size") or 0)
                res = bridge.init_chunked_upload(conv_id, raw_name, size)
                self._send_json(res, 200 if res.get("ok") else 400)
                return

            m_up_chunk = re.fullmatch(r"api/conversations/([^/]+)/upload/chunk", route)
            if method == "POST" and m_up_chunk:
                conv_id = unquote(m_up_chunk.group(1))
                upload_id = (self.headers.get("X-Upload-Id") or (query.get("upload_id") or [""])[0]).strip()
                offset_raw = (self.headers.get("X-Upload-Offset") or (query.get("offset") or ["0"])[0]).strip()
                try:
                    offset = int(offset_raw)
                except ValueError:
                    offset = -1
                res = bridge.write_upload_chunk(conv_id, upload_id, offset, body)
                self._send_json(res, 200 if res.get("ok") else 400)
                return

            m_up_fin = re.fullmatch(r"api/conversations/([^/]+)/upload/finish", route)
            if method == "POST" and m_up_fin:
                conv_id = unquote(m_up_fin.group(1))
                payload = json.loads(body.decode("utf-8")) if body else {}
                upload_id = str(payload.get("upload_id") or "").strip()
                sha256_hex = str(payload.get("sha256") or "").strip().lower()
                res = bridge.finish_chunked_upload(conv_id, upload_id, expected_sha256=sha256_hex)
                self._send_json(res, 200 if res.get("ok") else 400)
                return

            m_up_cancel = re.fullmatch(r"api/conversations/([^/]+)/upload/cancel", route)
            if method == "POST" and m_up_cancel:
                conv_id = unquote(m_up_cancel.group(1))
                payload = json.loads(body.decode("utf-8")) if body else {}
                upload_id = str(payload.get("upload_id") or "").strip()
                res = bridge.cancel_chunked_upload(conv_id, upload_id)
                self._send_json(res)
                return

            m_upload = re.fullmatch(r"api/conversations/([^/]+)/upload", route)
            if method == "POST" and m_upload:
                conv_id = unquote(m_upload.group(1))
                raw_name = unquote_plus(self.headers.get("X-File-Name", "") or (query.get("name") or ["upload.bin"])[0])
                res = bridge.save_uploaded_file(conv_id, raw_name, body)
                self._send_json(res, 200 if res.get("ok") else 400)
                return

            if method == "GET" and route == "api/external/list":
                eng = (query.get("engine") or ["all"])[0]
                q_str = (query.get("q") or [""])[0]
                refresh = (query.get("refresh") or ["0"])[0].lower() in ("1", "true", "yes")
                res = bridge.get_external_list_payload(engine=eng, query=q_str, force_refresh=refresh)
                self._send_json(res)
                return

            if method == "POST" and route == "api/external/open":
                payload = json.loads(body.decode("utf-8")) if body else {}
                res = bridge.dispatch_open_external(payload)
                self._send_json(res, 200 if res.get("ok") else 400)
                return

            m_quota = re.fullmatch(r"api/employees/([^/]+)/quota", route)
            if method == "POST" and m_quota:
                res = bridge.dispatch_query_quota(unquote(m_quota.group(1)))
                self._send_json(res, 200 if res.get("ok") else 400)
                return

            m_emp_cfg = re.fullmatch(r"api/employees/([^/]+)/config", route)
            if method == "POST" and m_emp_cfg:
                emp_id = unquote(m_emp_cfg.group(1))
                payload = json.loads(body.decode("utf-8")) if body else {}
                res = bridge.dispatch_update_employee(emp_id, payload)
                self._send_json(res, 200 if res.get("ok") else 400)
                return

            if method == "GET" and route == "api/tts/voices":
                self._send_json(bridge.get_tts_voices_payload())
                return

            if method == "POST" and route == "api/tts":
                payload = json.loads(body.decode("utf-8")) if body else {}
                tts_text = str(payload.get("text") or "").strip()
                voice = str(payload.get("voice") or "").strip()
                rate = payload.get("rate")
                audio, err = bridge.synthesize_tts(tts_text, voice=voice, rate=rate)
                if audio:
                    self._send_raw_bytes(200, audio, "audio/mpeg")
                else:
                    code = 400 if err == "无可朗读文本" else 503
                    self._send_json({"ok": False, "error": err or "TTS 合成失败"}, code)
                return

            if method == "POST" and route == "api/p2p/handshake":
                payload = json.loads(body.decode("utf-8") or "{}")
                res = bridge.p2p.handle_handshake(dev.device_id, payload)
                self._send_json(res)
                return

            if method == "GET" and route == "api/fs/list":
                req_path = (query.get("path") or [""])[0]
                sort_by = (query.get("sort") or ["name"])[0]
                q_str = (query.get("q") or [""])[0]
                show_hidden = (query.get("show_hidden") or ["0"])[0].lower() in ("1", "true", "yes")
                res = bridge.list_host_directory(req_path, sort_by=sort_by, query=q_str, show_hidden=show_hidden)
                self._send_json(res, 200 if res.get("ok") else int(res.get("code") or 400))
                return

            if method == "GET" and route == "api/files":
                req_path = (query.get("path") or [""])[0]
                conv_id = (query.get("conv_id") or [""])[0]
                scope = (query.get("scope") or [""])[0].strip().lower()
                want_thumb = (query.get("thumb") or [""])[0].lower() in ("1", "true", "yes")
                if scope == "host" or conv_id == "__host__":
                    fpath = bridge.resolve_host_file(req_path)
                else:
                    fpath = bridge.resolve_allowed_file(req_path, conv_id)
                if fpath is None or not fpath.is_file():
                    self._send_json({"error": "文件不存在或无权访问", "code": "FILE_NOT_FOUND"}, 404)
                    return
                mime, _ = mimetypes.guess_type(str(fpath))
                disp_fallback = re.sub(r"[^A-Za-z0-9._-]", "_", fpath.name) or "file"
                from urllib.parse import quote
                hdrs = {
                    "Content-Disposition": f"inline; filename=\"{disp_fallback}\"; filename*=UTF-8''{quote(fpath.name)}",
                }
                if want_thumb:
                    try:
                        max_w = int((query.get("w") or ["960"])[0])
                    except ValueError:
                        max_w = 960
                    max_w = max(240, min(2560, max_w))
                    thumb = bridge.build_image_thumbnail(fpath, max_edge=max_w)
                    if thumb is not None:
                        self._send_raw_bytes(200, thumb[0], thumb[1], extra_headers=hdrs)
                        return
                self._stream_file(fpath, mime or "application/octet-stream", extra_headers=hdrs)
                return

            self._send_json({"error": f"Unknown route: {route}"}, 404)
        except (ConnectionError, BrokenPipeError, TimeoutError):
            self.close_connection = True
        except Exception as exc:
            self.close_connection = True
            try:
                self._send_json({"error": str(exc)}, 400)
            except Exception:
                pass

    def _send_raw_bytes(
        self,
        code: int,
        data: bytes,
        content_type: str,
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)
        self.wfile.flush()

    def _stream_file(
        self,
        fpath: Path,
        mime: str,
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        """Stream a file in 64KB chunks (gzip only small compressible text files, raw stream binaries like .docx/.png)."""
        size = fpath.stat().st_size
        accept_gzip = "gzip" in (self.headers.get("Accept-Encoding") or "").lower()
        if (
            accept_gzip
            and size >= 1024
            and size <= 4 * 1024 * 1024
            and fpath.suffix.lower() in COMPRESSIBLE_EXTS
        ):
            self._send_bytes(200, fpath.read_bytes(), mime, extra_headers=extra_headers)
            return

        # Only append when the authenticated client has exactly this file prefix.
        # Older clients and proxies stripping either header receive a complete 200.
        match = re.fullmatch(r"bytes=([0-9]{1,18})-", self.headers.get("Range", ""))
        prefix = self.headers.get("X-Prefix-SHA256", "")
        with fpath.open("rb") as fh:
            size = fh.seek(0, 2)
            fh.seek(0)
            offset = int(match[1]) if match else 0
            if 0 < offset < size and re.fullmatch(r"[0-9a-f]{64}", prefix):
                digest = hashlib.sha256()
                left = offset
                while left:
                    chunk = fh.read(min(left, STREAM_CHUNK_SIZE))
                    if not chunk:
                        raise ConnectionError("File changed during resume")
                    digest.update(chunk)
                    left -= len(chunk)
                if digest.hexdigest() != prefix:
                    offset = 0
                    fh.seek(0)
            else:
                offset = 0
            self.send_response(206 if offset else 200)
            if offset:
                self.send_header("Content-Range", f"bytes {offset}-{size - 1}/{size}")
                self.send_header("X-Prefix-SHA256", prefix)
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(size - offset))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            for k, v in (extra_headers or {}).items():
                self.send_header(k, v)
            self.end_headers()
            left = size - offset
            while left:
                chunk = fh.read(min(left, STREAM_CHUNK_SIZE))
                if not chunk:
                    raise ConnectionError("File truncated during transfer")
                self.wfile.write(chunk)
                left -= len(chunk)
        self.wfile.flush()

    def _write_chunk(self, payload: bytes) -> None:
        """Write one HTTP/1.1 Transfer-Encoding: chunked frame and flush immediately."""
        if not payload:
            return
        self.wfile.write(f"{len(payload):x}\r\n".encode("ascii") + payload + b"\r\n")
        self.wfile.flush()

    def _serve_sse(self, bridge: "MobileRemoteBridge", dev: TrustedDevice) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Transfer-Encoding", "chunked")
        self.send_header("Cache-Control", "no-cache, no-store, no-transform")
        self.send_header("Connection", "keep-alive")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()

        # Send 2KB SSE padding comment immediately so Cloudflare/reverse proxies disable buffering at 0ms
        self._write_chunk(b": connected " + (b" " * 2048) + b"\n\n")

        q = bridge.subscribe_sse(dev.device_id)
        try:
            try:
                pending_ix = bridge.get_pending_interactions_payload("")
                sync_payload = json.dumps(
                    {"type": "interaction_sync", "interactions": pending_ix},
                    ensure_ascii=False,
                    separators=(",", ":"),
                )
                self._write_chunk(f"event: interaction_sync\ndata: {sync_payload}\n\n".encode("utf-8"))
            except Exception:
                pass
            while not bridge.stopping.is_set():
                try:
                    ev = q.get(timeout=8.0)
                except queue.Empty:
                    self._write_chunk(b": keepalive\n\n")
                    continue
                if ev is None:
                    break
                payload = json.dumps(ev, ensure_ascii=False, separators=(",", ":"))
                chunk = f"event: {ev.get('type', 'update')}\ndata: {payload}\n\n".encode("utf-8")
                self._write_chunk(chunk)
                if ev.get("type") == "device_revoked":
                    break
            try:
                self.wfile.write(b"0\r\n\r\n")
                self.wfile.flush()
            except Exception:
                pass
        except (ConnectionError, BrokenPipeError, OSError):
            pass
        finally:
            bridge.unsubscribe_sse(dev.device_id, q)
            self.close_connection = True


class MobileRemoteBridge:
    """Desktop-side controller managing local HTTP/SSE API, Cloudflare/SSH tunnel, and trusted phones."""

    def __init__(
        self,
        *,
        get_bootstrap: Callable[[TrustedDevice], dict[str, Any]],
        get_messages: Callable[[str], dict[str, Any]],
        get_trusted_device: Callable[[str], TrustedDevice | None],
        on_save_trusted_device: Callable[[TrustedDevice], None],
        on_touch_device: Callable[[str, str], None],
        on_pending_pair: Callable[[PendingPairRequest], None],
        on_send_message: Callable[..., dict[str, Any]],
        on_stop_conversation: Callable[[str], dict[str, Any]],
        on_retry_message: Callable[[str, str], dict[str, Any]],
        on_create_conversation: Callable[[str, str], dict[str, Any]],
        get_allowed_dirs: Callable[[str], list[str]],
        on_mark_read: Callable[[str], dict[str, Any]] | None = None,
        on_queue_action: Callable[[str, str, str], dict[str, Any]] | None = None,
        get_external_list: Callable[[str, str, bool], dict[str, Any]] | None = None,
        on_open_external: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
        on_update_employee: Callable[[str, dict[str, Any]], dict[str, Any]] | None = None,
        on_query_quota: Callable[[str], dict[str, Any]] | None = None,
        get_pending_interactions: Callable[[str], list[dict[str, Any]]] | None = None,
        on_respond_interaction: Callable[[str, dict[str, Any], TrustedDevice], dict[str, Any]] | None = None,
        get_proxy_url: Callable[[], str] | None = None,
        prefix: str = "",
        port: int = 18765,
        custom_remote_url: str = "",
        ssh_target: str = "",
        ssh_key: str = "",
        ssh_remote_port: int = 18765,
    ) -> None:
        self._get_bootstrap = get_bootstrap
        self._get_messages = get_messages
        self._get_trusted_device = get_trusted_device
        self._on_save_trusted_device = on_save_trusted_device
        self._on_touch_device = on_touch_device
        self._on_pending_pair = on_pending_pair
        self._on_send_message = on_send_message
        self._on_stop_conversation = on_stop_conversation
        self._on_retry_message = on_retry_message
        self._on_create_conversation = on_create_conversation
        self._get_allowed_dirs = get_allowed_dirs
        self._on_mark_read = on_mark_read
        self._on_queue_action = on_queue_action
        self._get_external_list = get_external_list
        self._on_open_external = on_open_external
        self._on_update_employee = on_update_employee
        self._on_query_quota = on_query_quota
        self._get_pending_interactions = get_pending_interactions
        self._on_respond_interaction = on_respond_interaction

        self.pc_name = socket.gethostname() or "AI-PC"
        self.prefix = prefix if prefix.startswith("/") and len(prefix) >= 8 else (
            "/" + "".join(secrets.choice("abcdefghjkmnpqrstuvwxyz23456789") for _ in range(10))
        )
        self.requested_port = int(port or 18765)
        self.actual_port: int = 0
        self.custom_remote_url: str = ""
        self.ssh_target: str = ""
        self.ssh_key: str = ""
        self.ssh_remote_port: int = 18765
        self.configure_custom_remote(
            custom_remote_url=custom_remote_url,
            ssh_target=ssh_target,
            ssh_key=ssh_key,
            ssh_remote_port=ssh_remote_port,
        )

        self._lock = threading.Lock()
        self._server: _MobileHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self.stopping = threading.Event()
        self.tunnel = RemoteTunnelBridge()
        self.tts = EdgeTtsEngine(get_proxy_url=get_proxy_url)
        self.p2p = P2PManager(self)

        self._pair_code: str = ""
        self._pair_code_expires: float = 0.0
        self._pending_pairs: dict[str, PendingPairRequest] = {}
        self._seen_nonces: dict[str, float] = {}
        self._sse_clients: dict[str, list["queue.Queue[dict[str, Any] | None]"]] = {}
        self._online_devices: dict[str, float] = {}
        self._last_db_touch: dict[str, float] = {}
        self._device_cache: dict[str, TrustedDevice] = {}
        self._conv_ref_files: dict[str, set[str]] = {}
        self._allowed_dirs_cache: dict[str, tuple[float, list[Path]]] = {}
        self._thumb_cache: OrderedDict[tuple[str, int, int, int], tuple[bytes, str]] = OrderedDict()
        self._upload_sessions: dict[str, ChunkedUploadSession] = {}
        self._client_msg_results: OrderedDict[tuple[str, str], dict[str, Any]] = OrderedDict()

    def sync_trusted_devices_cache(self, devices: list[TrustedDevice]) -> None:
        with self._lock:
            self._device_cache = {d.device_id: d for d in devices}

    def _lookup_trusted_device(self, device_id: str) -> TrustedDevice | None:
        with self._lock:
            cached = self._device_cache.get(device_id)
        if cached is not None:
            return cached
        dev = self._get_trusted_device(device_id)
        if dev is not None:
            with self._lock:
                self._device_cache[device_id] = dev
        return dev

    @property
    def running(self) -> bool:
        return self._server is not None and not self.stopping.is_set()

    def configure_custom_remote(
        self,
        *,
        custom_remote_url: str = "",
        ssh_target: str = "",
        ssh_key: str = "",
        ssh_remote_port: int = 18765,
    ) -> None:
        cleaned_url = ""
        if (custom_remote_url or "").strip():
            try:
                cleaned_url = normalize_custom_remote_origin(custom_remote_url)
            except ValueError:
                cleaned_url = (custom_remote_url or "").strip().rstrip("/")
        self.custom_remote_url = cleaned_url
        self.ssh_target = (ssh_target or "").strip()
        self.ssh_key = (ssh_key or "").strip().strip('"')
        self.ssh_remote_port = max(1, min(65535, int(ssh_remote_port or 18765)))

    @property
    def has_custom_remote(self) -> bool:
        return bool(self.custom_remote_url)

    @property
    def uses_custom_ssh(self) -> bool:
        return bool(self.custom_remote_url and self.ssh_target)

    def _join_origin_prefix(self, origin: str) -> str:
        clean = (origin or "").rstrip("/")
        if not clean:
            return ""
        if clean.endswith(self.prefix):
            return clean
        return f"{clean}{self.prefix}"

    def lan_base_url(self) -> str:
        if not self.running:
            return ""
        ip = local_lan_ips()[0]
        return f"http://{ip}:{self.actual_port}{self.prefix}"

    def wan_base_url(self) -> str:
        if not self.running:
            return ""
        if self.tunnel.active:
            return self._join_origin_prefix(self.tunnel.public_origin)
        if self.custom_remote_url:
            return self._join_origin_prefix(self.custom_remote_url)
        return ""

    def refresh_pair_code(self) -> str:
        with self._lock:
            self._pair_code = f"{secrets.randbelow(900000) + 100000}"
            self._pair_code_expires = time.monotonic() + PAIR_CODE_TTL
            return self._pair_code

    def get_pair_code(self) -> str:
        with self._lock:
            if not self._pair_code or time.monotonic() > self._pair_code_expires - 30:
                self._pair_code = f"{secrets.randbelow(900000) + 100000}"
                self._pair_code_expires = time.monotonic() + PAIR_CODE_TTL
            return self._pair_code

    def build_qr_payload(self) -> str:
        """Compact JSON encoded into the desktop QR code for the Android app to scan."""
        payload = {
            "v": 1,
            "pc": self.pc_name,
            "lan": self.lan_base_url(),
            "wan": self.wan_base_url(),
            "code": self.get_pair_code(),
        }
        return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))

    def start(self) -> int:
        with self._lock:
            if self._server is not None:
                return self.actual_port
            self.stopping.clear()
            srv: _MobileHTTPServer | None = None
            for port_try in (self.requested_port, 0):
                try:
                    srv = _MobileHTTPServer(("0.0.0.0", port_try), self)
                    break
                except OSError:
                    continue
            if srv is None:
                raise OSError("无法监听本地端口启动手机远程服务")
            self._server = srv
            self.actual_port = int(srv.server_port)
            self._thread = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.4}, daemon=True)
            self._thread.start()
            if not self._pair_code:
                self._pair_code = f"{secrets.randbelow(900000) + 100000}"
                self._pair_code_expires = time.monotonic() + PAIR_CODE_TTL
            return self.actual_port

    def stop(self) -> None:
        self.stopping.set()
        self.p2p.stop_all()
        self.tunnel.stop()
        self.tts.close()
        with self._lock:
            srv = self._server
            self._server = None
            self.actual_port = 0
            for qlist in self._sse_clients.values():
                for q in qlist:
                    try:
                        q.put_nowait(None)
                    except Exception:
                        pass
            self._sse_clients.clear()
            self._online_devices.clear()
        if srv is not None:
            try:
                srv.shutdown()
                srv.server_close()
            except Exception:
                pass

    def _ping_path_for(self, origin: str) -> str:
        base = self._join_origin_prefix(origin)
        rel = base[len(origin.rstrip("/")):]
        return f"{rel}/api/ping"

    def test_custom_remote(self, timeout: float = 6.0) -> tuple[bool, str]:
        if not self.running:
            return False, "请先开启「手机 App 远程服务」后再测试"
        if not self.custom_remote_url:
            return False, "尚未配置自定义固定远程地址"
        t0 = time.perf_counter()
        ok = verify_tunnel_ping(
            self.custom_remote_url,
            self._ping_path_for(self.custom_remote_url),
            timeout=timeout,
        )
        ms = round((time.perf_counter() - t0) * 1000)
        if ok:
            return True, f"外网固定地址连通正常（{ms} ms）：{self.wan_base_url()}"
        return False, "暂时无法通过固定地址访问本机服务（请检查 DNS 解析、HTTPS 证书及反向转发是否已启动）"

    def start_tunnel(self) -> tuple[str, str]:
        if not self.running:
            self.start()
        if self.custom_remote_url and self.ssh_target:
            return self.tunnel.start_custom_ssh(
                self.actual_port,
                custom_origin=self.custom_remote_url,
                ssh_target=self.ssh_target,
                ssh_key=self.ssh_key,
                remote_port=self.ssh_remote_port,
                ping_path=self._ping_path_for(self.custom_remote_url),
            )
        if self.custom_remote_url:
            ok, msg = self.test_custom_remote(timeout=6.0)
            if not ok:
                raise OSError(msg)
            return self.custom_remote_url, "自定义固定地址"
        return self.tunnel.start(self.actual_port, ping_path=f"{self.prefix}/api/ping")

    def restart_tunnel(self) -> tuple[str, str]:
        if not self.running:
            self.start()
        if self.custom_remote_url and self.ssh_target:
            return self.tunnel.start_custom_ssh(
                self.actual_port,
                custom_origin=self.custom_remote_url,
                ssh_target=self.ssh_target,
                ssh_key=self.ssh_key,
                remote_port=self.ssh_remote_port,
                ping_path=self._ping_path_for(self.custom_remote_url),
                replace=True,
            )
        if self.custom_remote_url:
            return self.start_tunnel()
        return self.tunnel.start(self.actual_port, ping_path=f"{self.prefix}/api/ping", replace=True)

    def stop_tunnel(self) -> None:
        self.tunnel.stop()

    def online_device_ids(self) -> set[str]:
        now = time.monotonic()
        with self._lock:
            active = {d for d, qs in self._sse_clients.items() if qs}
            for d, ts in list(self._online_devices.items()):
                if now - ts < 45:
                    active.add(d)
                else:
                    self._online_devices.pop(d, None)
            return active

    # ------------------------------------------------------------------
    # Pairing & Trusted Device Auth
    # ------------------------------------------------------------------
    def handle_pair_request(self, data: dict[str, Any], client_ip: str) -> tuple[dict[str, Any], int]:
        code = str(data.get("pair_code") or "").strip()
        pub_pem = str(data.get("public_key_pem") or "").strip()
        sig_b64 = str(data.get("signature") or "").strip()
        dev_info = data.get("device") if isinstance(data.get("device"), dict) else {}
        android_id = str(dev_info.get("android_id") or "").strip()

        if not pub_pem or not sig_b64 or not android_id:
            return {"error": "设备硬件信息或公钥签名缺失"}, 400

        with self._lock:
            valid_code = bool(self._pair_code and time.monotonic() <= self._pair_code_expires and secrets.compare_digest(code, self._pair_code))
        if not valid_code:
            return {"error": "配对码已过期或无效，请在电脑端刷新二维码后重扫"}, 403

        # Verify proof-of-possession: Android Keystore signed "PAIR\n{code}\n{android_id}"
        signed_msg = f"PAIR\n{code}\n{android_id}".encode("utf-8")
        if not verify_ecdsa_signature(pub_pem, signed_msg, sig_b64):
            return {"error": "设备密钥签名校验失败"}, 403

        dev_id = compute_device_id(android_id, pub_pem)
        fp = compute_key_fingerprint(pub_pem)
        brand = str(dev_info.get("brand") or "").strip()[:48]
        manufacturer = str(dev_info.get("manufacturer") or "").strip()[:48]
        model = str(dev_info.get("model") or "").strip()[:64]
        os_ver = str(dev_info.get("os_version") or "").strip()[:24]
        sdk_int = int(dev_info.get("sdk_int") or 0)
        abi = str(dev_info.get("abi") or "").strip()[:24]
        app_ver = str(dev_info.get("app_version") or "1.0").strip()[:24]
        default_name = str(dev_info.get("device_name") or "").strip()[:48]
        if not default_name:
            default_name = (
                f"{brand} {model}".strip()
                if brand and brand.lower() not in model.lower()
                else (model or brand or "Android 手机")
            )

        # Fast-path: if this EXACT hardware + Keystore public key is already trusted, approve immediately!
        existing = self._lookup_trusted_device(dev_id)
        if existing is not None and existing.status == "trusted" and existing.public_key_pem.strip() == pub_pem:
            self._on_touch_device(dev_id, client_ip)
            with self._lock:
                self._online_devices[dev_id] = time.monotonic()
            return {
                "status": "approved",
                "device_id": dev_id,
                "key_fingerprint": fp,
                "pc": self.pc_name,
                "device_name": existing.device_name,
            }, 200

        ts = now_iso()
        dev = TrustedDevice(
            device_id=dev_id,
            android_id=android_id,
            device_name=existing.device_name if (existing and existing.device_name) else default_name,
            brand=brand,
            manufacturer=manufacturer,
            model=model,
            os_version=os_ver,
            sdk_int=sdk_int,
            abi=abi,
            app_version=app_ver,
            public_key_pem=pub_pem,
            key_fingerprint=fp,
            status="trusted",
            last_ip=client_ip,
            paired_at=ts,
            last_seen=ts,
        )
        req_id = secrets.token_hex(12)
        pending = PendingPairRequest(req_id=req_id, device=dev, ip=client_ip)
        with self._lock:
            # Clean stale requests > 5 min
            now_m = time.monotonic()
            for k in [k for k, v in self._pending_pairs.items() if now_m - v.created_at > 300]:
                self._pending_pairs.pop(k, None)
            self._pending_pairs[req_id] = pending

        try:
            self._on_pending_pair(pending)
        except Exception:
            pass

        return {
            "status": "pending",
            "req_id": req_id,
            "device_id": dev_id,
            "key_fingerprint": fp,
            "pc": self.pc_name,
        }, 202

    def handle_pair_status(self, req_id: str) -> tuple[dict[str, Any], int]:
        with self._lock:
            req = self._pending_pairs.get(req_id)
            if req is None:
                return {"status": "expired", "error": "配对请求已失效"}, 404
            if time.monotonic() - req.created_at > 180 and req.decision == "pending":
                req.decision = "expired"
            return {
                "status": req.decision,
                "device_id": req.device.device_id,
                "key_fingerprint": req.device.key_fingerprint,
                "pc": self.pc_name,
                "device_name": req.device.device_name,
            }, 200

    def decide_pair_request(self, req_id: str, approve: bool) -> TrustedDevice | None:
        with self._lock:
            req = self._pending_pairs.get(req_id)
            if req is None or req.decision != "pending":
                return None
            req.decision = "approved" if approve else "rejected"
        if approve:
            with self._lock:
                self._device_cache[req.device.device_id] = req.device
                self._online_devices[req.device.device_id] = time.monotonic()
            self._on_save_trusted_device(req.device)
            return req.device
        return None

    def get_pending_requests(self) -> list[PendingPairRequest]:
        now_m = time.monotonic()
        with self._lock:
            return [r for r in self._pending_pairs.values() if r.decision == "pending" and now_m - r.created_at <= 180]

    def authenticate_request(
        self,
        *,
        method: str,
        route: str,
        headers: Any,
        body: bytes,
        client_ip: str,
    ) -> tuple[TrustedDevice | None, str, str]:
        dev_id = (headers.get("X-Device-Id") or "").strip()
        ts_str = (headers.get("X-Timestamp") or "").strip()
        nonce = (headers.get("X-Nonce") or "").strip()
        sig_b64 = (headers.get("X-Signature") or "").strip()
        if not dev_id or not ts_str or not nonce or not sig_b64:
            return None, "缺少设备身份认证头", "AUTH_HEADERS_MISSING"

        try:
            ts_val = int(ts_str)
        except ValueError:
            return None, "时间戳无效", "CLOCK_SKEW"
        if abs(time.time() - ts_val) > TIMESTAMP_SKEW:
            return None, "设备时间偏差过大，请检查手机系统时间", "CLOCK_SKEW"

        dev = self._lookup_trusted_device(dev_id)
        if dev is None:
            return None, "设备未配对或已被移除，请在电脑端重新扫码配对", "DEVICE_UNKNOWN"
        if dev.status != "trusted":
            return None, "该手机设备已被电脑端吊销信任权限", "DEVICE_REVOKED"

        body_hash = hashlib.sha256(body).hexdigest()
        canonical = f"{method.upper()}\n{route}\n{ts_str}\n{nonce}\n{body_hash}".encode("utf-8")
        if not verify_ecdsa_signature(dev.public_key_pem, canonical, sig_b64):
            return None, "设备密钥签名验证失败", "BAD_SIGNATURE"

        # Enforce strict single-use nonces on state-changing POST requests;
        # tolerate transparent OkHttp / Cloudflare tunnel retries of identical GET requests within 20s!
        nonce_key = f"{dev_id}:{method.upper()}:{route}:{nonce}"
        now_m = time.monotonic()
        with self._lock:
            if len(self._seen_nonces) > 512:
                self._seen_nonces = {k: t for k, t in self._seen_nonces.items() if now_m - t < 660}
            prev_t = self._seen_nonces.get(nonce_key)
            if prev_t is not None:
                if method.upper() != "GET" or (now_m - prev_t) > 20.0:
                    return None, "重复请求被拒绝", "NONCE_REPLAY"
            else:
                self._seen_nonces[nonce_key] = now_m
            last_db_t = self._last_db_touch.get(dev_id, 0.0)
            self._online_devices[dev_id] = now_m
            should_touch = (now_m - last_db_t) > 30.0
            if should_touch:
                self._last_db_touch[dev_id] = now_m

        if should_touch:
            threading.Thread(target=self._touch_async, args=(dev_id, client_ip), daemon=True).start()
        return dev, "", "OK"

    def _touch_async(self, device_id: str, client_ip: str) -> None:
        try:
            self._on_touch_device(device_id, client_ip)
        except Exception:
            pass

    # ------------------------------------------------------------------
    # SSE Real-Time Event Broadcast
    # ------------------------------------------------------------------
    def subscribe_sse(self, device_id: str) -> "queue.Queue[dict[str, Any] | None]":
        q: "queue.Queue[dict[str, Any] | None]" = queue.Queue(maxsize=256)
        with self._lock:
            self._sse_clients.setdefault(device_id, []).append(q)
            self._online_devices[device_id] = time.monotonic()
        return q

    def unsubscribe_sse(self, device_id: str, q: "queue.Queue[dict[str, Any] | None]") -> None:
        with self._lock:
            lst = self._sse_clients.get(device_id)
            if lst and q in lst:
                lst.remove(q)
            if lst is not None and not lst:
                self._sse_clients.pop(device_id, None)

    def broadcast_event(self, event_type: str, payload: dict[str, Any]) -> None:
        if event_type in ("message_start", "message_done") and isinstance(payload.get("message"), dict):
            cid = str(payload.get("conversation_id") or "")
            if cid:
                self._index_message_files(cid, [payload["message"]])
        msg = {"type": event_type, **payload}
        with self._lock:
            all_queues = [q for qs in self._sse_clients.values() for q in qs]
        for q in all_queues:
            try:
                q.put_nowait(msg)
            except queue.Full:
                try:
                    q.get_nowait()
                    q.put_nowait(msg)
                except Exception:
                    pass

    def notify_device_revoked(self, device_id: str) -> None:
        self.p2p.close_device(device_id)
        with self._lock:
            cached = self._device_cache.get(device_id)
            if cached is not None:
                cached.status = "revoked"
            qs = list(self._sse_clients.get(device_id, []))
            self._online_devices.pop(device_id, None)
        for q in qs:
            try:
                q.put_nowait({"type": "device_revoked", "device_id": device_id})
            except Exception:
                pass

    # ------------------------------------------------------------------
    # Delegated App Operations & Safe Scoped File Access
    # ------------------------------------------------------------------
    def get_bootstrap_payload(self, dev: TrustedDevice) -> dict[str, Any]:
        return self._get_bootstrap(dev)

    def get_messages_payload(self, conv_id: str) -> dict[str, Any]:
        payload = self._get_messages(conv_id)
        msgs = payload.get("messages") if isinstance(payload, dict) else None
        if conv_id and isinstance(msgs, list):
            self._index_message_files(conv_id, msgs)
        return payload

    def dispatch_create_conversation(self, proj_id: str, title: str) -> dict[str, Any]:
        return self._on_create_conversation(proj_id, title)

    def dispatch_send_message(
        self,
        conv_id: str,
        text: str,
        attachments: list[str],
        dev: TrustedDevice,
        *,
        client_msg_id: str = "",
        mode: str = "auto",
        voice_mode: bool = False,
    ) -> dict[str, Any]:
        key = (conv_id, client_msg_id) if client_msg_id else None
        if key is not None:
            with self._lock:
                prev = self._client_msg_results.get(key)
                if prev is not None:
                    self._client_msg_results.move_to_end(key)
                    return prev
        try:
            res = self._on_send_message(conv_id, text, attachments, dev, mode, voice_mode)
        except TypeError:
            try:
                res = self._on_send_message(conv_id, text, attachments, dev, mode)
            except TypeError:
                res = self._on_send_message(conv_id, text, attachments, dev)
        if key is not None and isinstance(res, dict) and res.get("ok"):
            with self._lock:
                self._client_msg_results[key] = res
                while len(self._client_msg_results) > 256:
                    self._client_msg_results.popitem(last=False)
        return res

    def get_tts_voices_payload(self) -> dict[str, Any]:
        return {
            "ok": True,
            "available": self.tts.available,
            "default_voice": DEFAULT_VOICE,
            "default_rate": DEFAULT_RATE,
            "voices": self.tts.list_voices(),
        }

    def synthesize_tts(
        self,
        text: str,
        *,
        voice: str = "",
        rate: Any = None,
    ) -> tuple[bytes | None, str]:
        return self.tts.synthesize(text, voice=voice, rate=rate)

    def dispatch_queue_action(self, conv_id: str, action: str, queue_id: str) -> dict[str, Any]:
        if self._on_queue_action is None:
            return {"ok": False, "error": "当前版本不支持队列操作"}
        return self._on_queue_action(conv_id, action, queue_id)

    def get_external_list_payload(
        self,
        *,
        engine: str = "all",
        query: str = "",
        force_refresh: bool = False,
    ) -> dict[str, Any]:
        if self._get_external_list is None:
            return {"ok": True, "projects": [], "total": 0}
        return self._get_external_list(engine, query, force_refresh)

    def dispatch_open_external(self, payload: dict[str, Any]) -> dict[str, Any]:
        if self._on_open_external is None:
            return {"ok": False, "error": "当前版本不支持打开本机外部对话"}
        return self._on_open_external(payload)

    def dispatch_query_quota(self, emp_id: str) -> dict[str, Any]:
        if self._on_query_quota is None:
            return {"ok": False, "error": "当前电脑端不支持额度查询"}
        return self._on_query_quota(emp_id)

    def dispatch_update_employee(self, emp_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        if self._on_update_employee is None:
            return {"ok": False, "error": "当前版本不支持远程修改员工配置"}
        return self._on_update_employee(emp_id, payload)

    def dispatch_stop(self, conv_id: str) -> dict[str, Any]:
        return self._on_stop_conversation(conv_id)

    def dispatch_mark_read(self, conv_id: str) -> dict[str, Any]:
        if self._on_mark_read is None:
            return {"ok": True, "conversation_id": conv_id, "unread": 0}
        return self._on_mark_read(conv_id)

    def dispatch_retry(self, conv_id: str, msg_id: str) -> dict[str, Any]:
        return self._on_retry_message(conv_id, msg_id)

    def get_pending_interactions_payload(self, conv_id: str = "") -> list[dict[str, Any]]:
        if self._get_pending_interactions is None:
            return []
        try:
            items = self._get_pending_interactions(conv_id)
            return list(items) if isinstance(items, list) else []
        except Exception:
            return []

    def dispatch_respond_interaction(
        self,
        interaction_id: str,
        payload: dict[str, Any],
        dev: TrustedDevice,
    ) -> dict[str, Any]:
        if self._on_respond_interaction is None:
            return {"ok": False, "error": "当前电脑端不支持远程交互确认"}
        return self._on_respond_interaction(interaction_id, payload, dev)

    def _resolve_upload_dir(self, conv_id: str) -> Path:
        roots = self._get_cached_allowed_roots(conv_id)
        if roots:
            base_dir = roots[0] / "_mobile_uploads"
        else:
            base_dir = get_data_dir() / "mobile_uploads"
        base_dir.mkdir(parents=True, exist_ok=True)
        return base_dir

    @staticmethod
    def _sanitize_upload_name(raw_name: str) -> str:
        base = Path(str(raw_name or "upload.bin")).name
        safe = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", base).strip(" .")
        return safe or "upload.bin"

    def _allocate_unique_target(self, base_dir: Path, safe_name: str) -> Path:
        target = base_dir / safe_name
        if target.exists():
            stem, suf = target.stem, target.suffix
            target = base_dir / f"{stem}_{int(time.time())}_{secrets.token_hex(2)}{suf}"
        return target

    def _cleanup_stale_uploads_locked(self) -> None:
        now_m = time.monotonic()
        stale = [uid for uid, s in self._upload_sessions.items() if now_m - s.updated_at > UPLOAD_SESSION_TTL]
        for uid in stale:
            sess = self._upload_sessions.pop(uid, None)
            if sess is not None:
                try:
                    if sess.part_path.exists():
                        sess.part_path.unlink()
                except OSError:
                    pass

    def init_chunked_upload(self, conv_id: str, raw_name: str, size: int) -> dict[str, Any]:
        if size < 0 or size > MAX_CHUNKED_FILE_SIZE:
            return {"ok": False, "error": f"文件大小超出上限（最大 {MAX_CHUNKED_FILE_SIZE // (1024 * 1024)} MB）"}
        safe_name = self._sanitize_upload_name(raw_name)
        base_dir = self._resolve_upload_dir(conv_id)
        staging = base_dir / ".uploading"
        staging.mkdir(parents=True, exist_ok=True)
        upload_id = "up_" + secrets.token_hex(10)
        part_path = staging / f"{upload_id}.part"
        try:
            part_path.write_bytes(b"")
        except OSError as exc:
            return {"ok": False, "error": f"无法创建临时上传文件：{exc}"}

        sess = ChunkedUploadSession(
            upload_id=upload_id,
            conv_id=conv_id,
            raw_name=raw_name,
            safe_name=safe_name,
            expected_size=int(size),
            target_dir=base_dir,
            part_path=part_path,
        )
        with self._lock:
            self._cleanup_stale_uploads_locked()
            self._upload_sessions[upload_id] = sess
        return {
            "ok": True,
            "upload_id": upload_id,
            "chunk_size": DEFAULT_UPLOAD_CHUNK,
            "max_size": MAX_CHUNKED_FILE_SIZE,
        }

    def write_upload_chunk(self, conv_id: str, upload_id: str, offset: int, chunk: bytes) -> dict[str, Any]:
        if not upload_id or offset < 0:
            return {"ok": False, "error": "分片参数无效"}
        with self._lock:
            sess = self._upload_sessions.get(upload_id)
        if sess is None or sess.conv_id != conv_id:
            return {"ok": False, "error": "上传任务不存在或已取消"}
        if offset + len(chunk) > MAX_CHUNKED_FILE_SIZE:
            return {"ok": False, "error": "文件体积超出上限"}
        try:
            with sess.part_path.open("r+b") as fh:
                fh.seek(offset)
                fh.write(chunk)
        except OSError as exc:
            return {"ok": False, "error": f"写入分片失败：{exc}"}

        end_pos = offset + len(chunk)
        with self._lock:
            sess.received_bytes = max(sess.received_bytes, end_pos)
            sess.updated_at = time.monotonic()
            rec = sess.received_bytes
        return {"ok": True, "upload_id": upload_id, "offset": offset, "chunk_len": len(chunk), "received": rec}

    def finish_chunked_upload(
        self,
        conv_id: str,
        upload_id: str,
        *,
        expected_sha256: str = "",
    ) -> dict[str, Any]:
        with self._lock:
            sess = self._upload_sessions.get(upload_id)
            if sess is None or sess.conv_id != conv_id:
                return {"ok": False, "error": "上传任务不存在或已取消"}
            self._upload_sessions.pop(upload_id, None)

        if not sess.part_path.is_file():
            return {"ok": False, "error": "临时文件已丢失"}

        actual_size = sess.part_path.stat().st_size
        if actual_size <= 0:
            try:
                sess.part_path.unlink()
            except OSError:
                pass
            return {"ok": False, "error": "上传文件为空"}

        if sess.expected_size > 0 and actual_size != sess.expected_size:
            try:
                sess.part_path.unlink()
            except OSError:
                pass
            return {"ok": False, "error": f"文件大小校验不一致（预期 {sess.expected_size} B，实收 {actual_size} B）"}

        if expected_sha256:
            h = hashlib.sha256()
            with sess.part_path.open("rb") as fh:
                while True:
                    buf = fh.read(256 * 1024)
                    if not buf:
                        break
                    h.update(buf)
            if h.hexdigest().lower() != expected_sha256:
                try:
                    sess.part_path.unlink()
                except OSError:
                    pass
                return {"ok": False, "error": "文件完整性校验失败，请重试"}

        target = self._allocate_unique_target(sess.target_dir, sess.safe_name)
        try:
            sess.part_path.replace(target)
        except OSError:
            target.write_bytes(sess.part_path.read_bytes())
            try:
                sess.part_path.unlink()
            except OSError:
                pass

        resolved_str = str(target.resolve())
        with self._lock:
            self._conv_ref_files.setdefault(conv_id, set()).add(resolved_str.lower())
        return {"ok": True, "path": resolved_str, "name": target.name, "size": actual_size}

    def cancel_chunked_upload(self, conv_id: str, upload_id: str) -> dict[str, Any]:
        with self._lock:
            sess = self._upload_sessions.pop(upload_id, None)
        if sess is not None and sess.conv_id == conv_id:
            try:
                if sess.part_path.exists():
                    sess.part_path.unlink()
            except OSError:
                pass
        return {"ok": True, "cancelled": True}

    def save_uploaded_file(self, conv_id: str, raw_name: str, data: bytes) -> dict[str, Any]:
        if not data:
            return {"ok": False, "error": "上传文件为空"}
        safe_name = self._sanitize_upload_name(raw_name)
        base_dir = self._resolve_upload_dir(conv_id)
        target = self._allocate_unique_target(base_dir, safe_name)
        target.write_bytes(data)
        resolved_str = str(target.resolve())
        with self._lock:
            self._conv_ref_files.setdefault(conv_id, set()).add(resolved_str.lower())
        return {"ok": True, "path": resolved_str, "name": target.name, "size": len(data)}

    def index_read_image(self, conv_id: str, step: dict[str, Any]) -> None:
        """Register this one successful read before a live phone thumbnail request can arrive."""
        self._index_message_files(conv_id, [{"timeline": [step]}])

    def _index_message_files(self, conv_id: str, messages: list[dict[str, Any]]) -> None:
        """Record normalized file paths explicitly linked in a conversation so AI-generated
        artifacts outside the workspace (e.g. ~/.codex/generated_images, ~/.gemini) are served safely."""
        found: set[str] = set()
        for m in messages:
            if not isinstance(m, dict):
                continue
            for step in m.get("timeline") or []:
                if not isinstance(step, dict) or not (raw := read_image_path(step)):
                    continue
                p = Path(_clean_file_path_str(raw))
                if p.is_absolute() and not p.drive.startswith("\\\\"):
                    try:
                        resolved = p.resolve()
                        if resolved.suffix.lower() in IMAGE_EXTS:
                            found.add(str(resolved).lower())
                    except (ValueError, OSError, RuntimeError):
                        continue
            for raw in (m.get("attachments") or []):
                cleaned = _clean_file_path_str(str(raw or ""))
                if cleaned and not cleaned.lower().startswith(("http://", "https://")):
                    try:
                        found.add(str(Path(cleaned).resolve()).lower())
                    except OSError:
                        pass
            content = str(m.get("content") or "")
            for raw in _MD_LINK_RE.findall(content):
                cleaned = _clean_file_path_str(raw)
                if cleaned and not cleaned.lower().startswith(("http://", "https://")):
                    try:
                        p = Path(cleaned)
                        if p.is_absolute():
                            found.add(str(p.resolve()).lower())
                    except OSError:
                        pass
        if found:
            with self._lock:
                self._conv_ref_files.setdefault(conv_id, set()).update(found)

    def _get_cached_allowed_roots(self, conv_id: str) -> list[Path]:
        now = time.monotonic()
        key = conv_id or "*"
        with self._lock:
            cached = self._allowed_dirs_cache.get(key)
        if cached is not None and (now - cached[0]) < 10.0:
            return cached[1]
        roots: list[Path] = []
        try:
            dirs = self._get_allowed_dirs(conv_id)
        except Exception:
            dirs = []
        for d in dirs:
            if d:
                try:
                    p = Path(d).resolve()
                    if p.exists():
                        roots.append(p)
                except OSError:
                    pass
        with self._lock:
            self._allowed_dirs_cache[key] = (now, roots)
        return roots

    @staticmethod
    def _static_agent_output_roots() -> list[Path]:
        cands = [
            get_data_dir() / "mobile_uploads",
            get_data_dir() / "clipboard",
            Path.home() / ".codex" / "generated_images",
            Path.home() / ".gemini",
            Path(tempfile.gettempdir()),
        ]
        out: list[Path] = []
        for c in cands:
            try:
                if c.exists():
                    out.append(c.resolve())
            except OSError:
                pass
        return out

    def resolve_allowed_file(self, raw_path: str, conv_id: str) -> Path | None:
        p_str = _clean_file_path_str(raw_path)
        if not p_str:
            return None
        cand = Path(p_str)

        if not cand.is_absolute():
            allowed_roots = self._get_cached_allowed_roots(conv_id) + self._static_agent_output_roots()
            for root in allowed_roots:
                try:
                    attempt = (root / cand).resolve()
                    if attempt.is_file() and self._is_within(attempt, root):
                        return attempt
                except OSError:
                    continue
            return None

        try:
            resolved = cand.resolve()
        except OSError:
            return None
        if not resolved.is_file():
            return None

        res_key = str(resolved).lower()
        # 1. Fast path: explicitly linked in this conversation's messages/attachments (zero UI-thread wait!)
        if conv_id:
            with self._lock:
                ref_set = self._conv_ref_files.get(conv_id)
                is_ref = ref_set is not None and res_key in ref_set
            if is_ref:
                return resolved

        # 2. Fast path: standard AI tool output directories (Codex imagegen, Antigravity brain, uploads, temp)
        for root in self._static_agent_output_roots():
            if self._is_within(resolved, root):
                return resolved

        # 3. Cached project workspace directories
        for root in self._get_cached_allowed_roots(conv_id):
            if self._is_within(resolved, root):
                return resolved

        # 4. Cold-server fallback: if phone reopened cached conv before calling /messages, index conv once now
        if conv_id:
            with self._lock:
                already_indexed = conv_id in self._conv_ref_files
            if not already_indexed:
                try:
                    self.get_messages_payload(conv_id)
                except Exception:
                    pass
                with self._lock:
                    ref_set = self._conv_ref_files.get(conv_id)
                    if ref_set is not None and res_key in ref_set:
                        return resolved
        return None

    def resolve_host_file(self, raw_path: str) -> Path | None:
        """Resolve an arbitrary readable host file for authenticated trusted mobile remote browsing."""
        p_str = _clean_file_path_str(raw_path)
        if not p_str:
            return None
        try:
            resolved = Path(p_str).resolve()
        except OSError:
            return None
        if not resolved.is_file():
            return None
        return resolved

    @staticmethod
    def _win_known_folder(csidl: int, fallback: Path) -> Path:
        if sys.platform == "win32":
            try:
                buf = ctypes.create_unicode_buffer(1024)
                if ctypes.windll.shell32.SHGetFolderPathW(None, csidl, None, 0, buf) == 0 and buf.value:
                    p = Path(buf.value)
                    if p.is_dir():
                        return p
            except Exception:
                pass
        return fallback

    @staticmethod
    def _win_downloads_folder() -> Path:
        if sys.platform == "win32":
            try:
                import winreg
                with winreg.OpenKey(
                    winreg.HKEY_CURRENT_USER,
                    r"Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders",
                ) as k:
                    val, _ = winreg.QueryValueEx(k, "{374DE290-123F-4565-9164-39C4925E467B}")
                    p = Path(os.path.expandvars(str(val)))
                    if p.is_dir():
                        return p
            except Exception:
                pass
        return Path.home() / "Downloads"

    @staticmethod
    def _list_host_drives() -> list[dict[str, Any]]:
        drives: list[dict[str, Any]] = []
        if sys.platform == "win32":
            try:
                mask = int(ctypes.windll.kernel32.GetLogicalDrives())
            except Exception:
                mask = 0
            for idx in range(26):
                if not (mask & (1 << idx)):
                    continue
                letter = chr(ord("A") + idx)
                root = f"{letter}:\\"
                label = ""
                try:
                    vol_buf = ctypes.create_unicode_buffer(261)
                    if ctypes.windll.kernel32.GetVolumeInformationW(
                        root, vol_buf, 261, None, None, None, None, 0
                    ):
                        label = vol_buf.value.strip()
                except Exception:
                    pass
                total_b = 0
                free_b = 0
                try:
                    usage = shutil.disk_usage(root)
                    total_b = int(usage.total)
                    free_b = int(usage.free)
                except OSError:
                    continue
                used_pct = round(((total_b - free_b) * 100.0) / total_b, 1) if total_b > 0 else 0.0
                drives.append({
                    "letter": f"{letter}:",
                    "name": f"{label} ({letter}:)" if label else f"本地磁盘 ({letter}:)",
                    "label": label,
                    "path": root,
                    "total_bytes": total_b,
                    "free_bytes": free_b,
                    "used_pct": used_pct,
                })
        else:
            root = "/"
            try:
                usage = shutil.disk_usage(root)
                total_b, free_b = int(usage.total), int(usage.free)
                used_pct = round(((total_b - free_b) * 100.0) / total_b, 1) if total_b > 0 else 0.0
            except OSError:
                total_b, free_b, used_pct = 0, 0, 0.0
            drives.append({
                "letter": "/",
                "name": "根目录 (/)",
                "label": "",
                "path": root,
                "total_bytes": total_b,
                "free_bytes": free_b,
                "used_pct": used_pct,
            })
        return drives

    @staticmethod
    def _build_breadcrumbs(dir_path: Path) -> list[dict[str, str]]:
        crumbs: list[dict[str, str]] = [{"label": "主机", "path": ""}]
        parts = dir_path.parts
        if not parts:
            return crumbs
        cur = Path(parts[0])
        first_lbl = parts[0].rstrip("\\/") or parts[0]
        crumbs.append({"label": first_lbl, "path": str(cur)})
        for part in parts[1:]:
            cur = cur / part
            crumbs.append({"label": part, "path": str(cur)})
        return crumbs

    @staticmethod
    def _is_hidden_entry(entry: os.DirEntry[str]) -> bool:
        name = entry.name
        if name.startswith(".") or name in (
            "$RECYCLE.BIN",
            "System Volume Information",
            "Recovery",
            "pagefile.sys",
            "hiberfil.sys",
            "swapfile.sys",
            "DumpStack.log.tmp",
            "desktop.ini",
            "Thumbs.db",
        ):
            return True
        if sys.platform == "win32":
            try:
                st = entry.stat(follow_symlinks=False)
                attrs = getattr(st, "st_file_attributes", 0)
                # FILE_ATTRIBUTE_HIDDEN (0x2) | FILE_ATTRIBUTE_SYSTEM (0x4)
                if attrs & 0x6:
                    return True
            except OSError:
                pass
        return False

    def list_host_directory(
        self,
        raw_path: str = "",
        *,
        sort_by: str = "name",
        query: str = "",
        show_hidden: bool = False,
        max_items: int = 500,
    ) -> dict[str, Any]:
        """List host quick-access/drives (when path is empty) or entries inside a local directory."""
        cleaned = _clean_file_path_str(raw_path)
        if not cleaned:
            quick: list[dict[str, str]] = []
            seen_q: set[str] = set()

            def _add_quick(label: str, path_obj: Path, kind: str) -> None:
                try:
                    rp = path_obj.resolve()
                    if not rp.is_dir():
                        return
                    key = str(rp).lower()
                    if key in seen_q:
                        return
                    seen_q.add(key)
                    quick.append({"label": label, "path": str(rp), "kind": kind})
                except OSError:
                    pass

            _add_quick("桌面", self._win_known_folder(0x0010, Path.home() / "Desktop"), "desktop")
            _add_quick("下载", self._win_downloads_folder(), "downloads")
            _add_quick("文档", self._win_known_folder(0x0005, Path.home() / "Documents"), "documents")
            _add_quick("用户目录", Path.home(), "home")
            for root in self._get_cached_allowed_roots(""):
                _add_quick(root.name or str(root), root, "project")
                if len(quick) >= 10:
                    break

            return {
                "ok": True,
                "is_root": True,
                "pc_name": self.pc_name,
                "path": "",
                "parent": "",
                "breadcrumbs": [{"label": "主机", "path": ""}],
                "quick": quick,
                "drives": self._list_host_drives(),
                "items": [],
            }

        # Normalize bare drive letter like "E:" -> "E:\\"
        if sys.platform == "win32" and re.fullmatch(r"[A-Za-z]:", cleaned):
            cleaned = cleaned + "\\"

        try:
            target = Path(cleaned).resolve()
        except OSError as exc:
            return {"ok": False, "code": 400, "error": f"无效路径：{exc}"}
        if not target.exists():
            return {"ok": False, "code": 404, "error": "目录不存在"}
        if not target.is_dir():
            return {"ok": False, "code": 400, "error": "目标不是文件夹"}

        kw = (query or "").strip().lower()
        entries: list[dict[str, Any]] = []
        try:
            with os.scandir(target) as it:
                for entry in it:
                    try:
                        if not show_hidden and self._is_hidden_entry(entry):
                            continue
                        name = entry.name
                        if kw and kw not in name.lower():
                            continue
                        is_dir = entry.is_dir(follow_symlinks=True)
                        st = entry.stat(follow_symlinks=True)
                        mtime_val = float(st.st_mtime or 0.0)
                        ts_str = datetime.fromtimestamp(mtime_val).strftime("%Y-%m-%d %H:%M:%S") if mtime_val > 0 else ""
                        ext = "" if is_dir else Path(name).suffix.lower()
                        entries.append({
                            "name": name,
                            "path": str(Path(entry.path)),
                            "is_dir": is_dir,
                            "size": 0 if is_dir else int(st.st_size or 0),
                            "mtime": mtime_val,
                            "time_str": ts_str,
                            "time_short": short_time(ts_str),
                            "ext": ext,
                            "is_image": (not is_dir) and (ext in IMAGE_EXTS),
                        })
                    except OSError:
                        continue
        except PermissionError:
            return {"ok": False, "code": 403, "error": "没有权限访问该文件夹"}
        except OSError as exc:
            return {"ok": False, "code": 400, "error": f"读取目录失败：{exc}"}

        mode = (sort_by or "name").strip().lower()
        if mode == "mtime":
            entries.sort(key=lambda x: (0 if x["is_dir"] else 1, -x["mtime"], x["name"].lower()))
        elif mode == "size":
            entries.sort(key=lambda x: (0 if x["is_dir"] else 1, -x["size"], x["name"].lower()))
        else:
            entries.sort(key=lambda x: (0 if x["is_dir"] else 1, x["name"].lower()))

        total_count = len(entries)
        truncated = total_count > max_items
        if truncated:
            entries = entries[:max_items]
        for row in entries:
            row.pop("mtime", None)

        parent_str = ""
        if target.parent != target:
            parent_str = str(target.parent)

        return {
            "ok": True,
            "is_root": False,
            "pc_name": self.pc_name,
            "path": str(target),
            "parent": parent_str,
            "breadcrumbs": self._build_breadcrumbs(target),
            "total_count": total_count,
            "truncated": truncated,
            "items": entries,
        }

    def build_image_thumbnail(self, fpath: Path, max_edge: int = 960) -> tuple[bytes, str] | None:
        """Build a crisp, lightweight WebP/JPEG preview thumbnail (with RAM LRU) for fast mobile WAN loading."""
        if Image is None or ImageOps is None:
            return None
        if fpath.suffix.lower() not in IMAGE_EXTS:
            return None
        try:
            st = fpath.stat()
        except OSError:
            return None
        # Small images (<= 120 KB) are already fast — serve original untouched
        if st.st_size <= 120 * 1024:
            return None
        cache_key = (str(fpath).lower(), st.st_mtime_ns, st.st_size, max_edge)
        with self._lock:
            hit = self._thumb_cache.get(cache_key)
            if hit is not None:
                self._thumb_cache.move_to_end(cache_key)
                return hit
        try:
            with Image.open(fpath) as im:
                im = ImageOps.exif_transpose(im)
                if max(im.size) > max_edge:
                    im.thumbnail((max_edge, max_edge), Image.Resampling.LANCZOS)
                buf = io.BytesIO()
                mime = "image/webp"
                try:
                    save_im = im if im.mode in ("RGB", "RGBA") else im.convert("RGBA" if "A" in im.getbands() else "RGB")
                    save_im.save(buf, format="WEBP", quality=82, method=4)
                except Exception:
                    buf = io.BytesIO()
                    if "A" in im.getbands():
                        im.convert("RGBA").save(buf, format="PNG", optimize=True)
                        mime = "image/png"
                    else:
                        im.convert("RGB").save(buf, format="JPEG", quality=84, optimize=True)
                        mime = "image/jpeg"
                data = buf.getvalue()
            if not data or len(data) >= st.st_size:
                return None
            with self._lock:
                self._thumb_cache[cache_key] = (data, mime)
                while len(self._thumb_cache) > _MAX_THUMB_CACHE:
                    self._thumb_cache.popitem(last=False)
            return data, mime
        except Exception:
            return None

    @staticmethod
    def _is_within(child: Path, parent: Path) -> bool:
        try:
            child.relative_to(parent)
            return True
        except ValueError:
            return False
