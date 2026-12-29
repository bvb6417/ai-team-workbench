"""Native AES-256-GCM encrypted reliable UDP P2P transport (PC side, zero new deps).

Uses the existing authenticated VPS/HTTPS tunnel ONLY for lightweight one-shot signaling
(exchanging STUN/LAN candidates + per-session AES-256-GCM key), then punches a direct
domestic UDP tunnel between PC and Android for high-speed images and file transfers.
"""
from __future__ import annotations

import base64
from dataclasses import dataclass, field
import hashlib
import ipaddress
import json
import mimetypes
from pathlib import Path
import secrets
import socket
import struct
import threading
import time
from typing import TYPE_CHECKING, Any

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from .remote_tunnel import local_lan_ips

if TYPE_CHECKING:
    from .remote_server import MobileRemoteBridge


# Protocol constants (must match Android P2pClient.java byte-for-byte)
P2P_MAGIC = 0xA7
HEADER_FMT = "!BBBBIIII"
HEADER_SIZE = struct.calcsize(HEADER_FMT)  # 20 bytes
NONCE_FMT = "!B3sII"  # 12 bytes: dir(1) + pad(3) + sid(4) + nonce_seq(4)

DIR_C2S = 0  # phone -> PC
DIR_S2C = 1  # PC -> phone

PTYPE_PUNCH = 1
PTYPE_PUNCH_ACK = 2
PTYPE_PING = 3
PTYPE_PONG = 4
PTYPE_CLOSE = 5

PTYPE_GET_REQ = 10
PTYPE_GET_META = 11
PTYPE_DATA = 12
PTYPE_SACK = 13
PTYPE_STREAM_DONE = 14
PTYPE_STREAM_CANCEL = 15

PTYPE_PUT_REQ = 20
PTYPE_PUT_READY = 21
PTYPE_PUT_FINISH = 22
PTYPE_PUT_RESULT = 23

CHUNK_SIZE = 1200  # 20B hdr + 16B GCM tag + 1200B payload = 1236B UDP (< 1280B min MTU, zero IP frag)
SACK_BITMAP_BYTES = 128  # 1024 bits
SACK_FMT = "!II"  # base_seq, recv_win
MAX_CWND = 320
INIT_CWND = 28
MIN_CWND = 12
MAX_RECV_WIN = 512
SESSION_IDLE_TIMEOUT = 240.0  # seconds

STUN_SERVERS: tuple[tuple[str, int], ...] = (
    ("stun.hitv.com", 3478),
    ("stun.chat.bilibili.com", 3478),
    ("stun.miwifi.com", 3478),
    ("stun.l.google.com", 19302),
)


def _create_udp_socket() -> socket.socket:
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    for opt in (socket.SO_SNDBUF, socket.SO_RCVBUF):
        try:
            sock.setsockopt(socket.SOL_SOCKET, opt, 4 * 1024 * 1024)
        except OSError:
            pass
    return sock


def stun_discover_on_socket(sock: socket.socket, timeout: float = 0.85) -> tuple[str, int] | None:
    """Discover NAT-mapped public (ip, port) on an existing bound UDP socket via parallel STUN."""
    txid = secrets.token_bytes(12)
    req = struct.pack("!HHI12s", 0x0001, 0, 0x2112A442, txid)

    resolved: list[tuple[str, int]] = []
    lock = threading.Lock()

    def _resolve_one(host: str, port: int) -> None:
        try:
            infos = socket.getaddrinfo(host, port, socket.AF_INET, socket.SOCK_DGRAM)
            if infos:
                addr = (infos[0][4][0], int(infos[0][4][1]))
                with lock:
                    if addr not in resolved:
                        resolved.append(addr)
                try:
                    sock.sendto(req, addr)
                except OSError:
                    pass
        except OSError:
            pass

    threads = [threading.Thread(target=_resolve_one, args=(h, p), daemon=True) for h, p in STUN_SERVERS]
    for t in threads:
        t.start()

    deadline = time.monotonic() + max(0.25, timeout)
    prev_to = sock.gettimeout()
    try:
        while time.monotonic() < deadline:
            rem = deadline - time.monotonic()
            sock.settimeout(min(0.12, max(0.02, rem)))
            try:
                data, _ = sock.recvfrom(2048)
            except (socket.timeout, ConnectionResetError):
                continue
            except OSError:
                return None
            if len(data) < 20:
                continue
            msg_type, _msg_len, magic = struct.unpack_from("!HHI", data, 0)
            if msg_type != 0x0101 or magic != 0x2112A442 or data[8:20] != txid:
                continue
            idx = 20
            while idx + 4 <= len(data):
                atype, alen = struct.unpack_from("!HH", data, idx)
                val = data[idx + 4 : idx + 4 + alen]
                idx += 4 + ((alen + 3) & ~3)
                if atype == 0x0020 and len(val) >= 8 and val[1] == 1:
                    xport = struct.unpack_from("!H", val, 2)[0] ^ 0x2112
                    xip = struct.unpack_from("!I", val, 4)[0] ^ 0x2112A442
                    ip_str = socket.inet_ntoa(struct.pack("!I", xip))
                    if 0 < xport < 65536:
                        return ip_str, xport
                if atype == 0x0001 and len(val) >= 8 and val[1] == 1:
                    mport = struct.unpack_from("!H", val, 2)[0]
                    ip_str = socket.inet_ntoa(val[4:8])
                    if 0 < mport < 65536:
                        return ip_str, mport
    finally:
        try:
            sock.settimeout(prev_to)
        except OSError:
            pass
    return None


def gather_local_candidates(sock: socket.socket, *, include_stun: bool = True) -> list[list[Any]]:
    """Return ordered list of [ip, port] candidates (STUN public first, then LAN IPv4s)."""
    port = int(sock.getsockname()[1])
    out: list[list[Any]] = []
    if include_stun:
        srflx = stun_discover_on_socket(sock, timeout=0.9)
        if srflx:
            pair = [srflx[0], int(srflx[1])]
            if pair not in out:
                out.append(pair)
    for ip in local_lan_ips():
        if ip and ip != "127.0.0.1":
            pair = [ip, port]
            if pair not in out:
                out.append(pair)
    if not out:
        out.append(["127.0.0.1", port])
    return out


def _normalize_candidates(raw: Any) -> list[tuple[str, int]]:
    out: list[tuple[str, int]] = []
    if not isinstance(raw, list):
        return out
    for item in raw:
        if isinstance(item, (list, tuple)) and len(item) == 2:
            ip = str(item[0] or "").strip()
            try:
                port = int(item[1])
                ipaddress.IPv4Address(ip)
            except (ValueError, TypeError):
                continue
            if 0 < port < 65536 and (ip, port) not in out:
                out.append((ip, port))
    return out


@dataclass
class _InflightPkt:
    pkt: bytes
    length: int
    sent_at: float
    retransmits: int = 0


class _DownloadSenderStream:
    """Sends one file or compressed image thumbnail from PC -> Android over reliable UDP."""

    def __init__(
        self,
        session: "P2PPeerSession",
        stream_id: int,
        meta: dict[str, Any],
        raw_bytes: bytes | None,
        file_path: Path | None,
    ) -> None:
        self.session = session
        self.stream_id = stream_id
        self.meta = meta
        self.meta_payload = json.dumps(meta, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        self.raw_bytes = raw_bytes
        self.file_path = file_path
        self.total_size = int(meta.get("size", 0))
        self.chunk_size = int(meta.get("chunk_size", CHUNK_SIZE))
        self.total_chunks = int(meta.get("chunks", 0))

        self.lock = threading.Lock()
        self.wake = threading.Event()
        self.done = threading.Event()
        self.cancelled = threading.Event()
        self.meta_acked = False

        self.base_seq = 0
        self.next_seq = 0
        self.max_sacked = -1
        self.peer_win = MAX_RECV_WIN
        self.cwnd = float(INIT_CWND)
        self.ssthresh = 140.0
        self.srtt = max(0.015, min(0.25, session.srtt))
        self._last_cc_drop = 0.0
        self.inflight: dict[int, _InflightPkt] = {}
        self.last_progress = time.monotonic()

    def start(self) -> None:
        threading.Thread(target=self._run, name=f"p2p-tx-{self.stream_id}", daemon=True).start()

    def resend_meta(self) -> None:
        self.session.send_packet(PTYPE_GET_META, self.stream_id, 0, self.meta_payload)

    def on_sack(self, base_seq: int, recv_win: int, bitmap: bytes) -> None:
        now = time.monotonic()
        newly_acked = 0
        with self.lock:
            self.meta_acked = True
            self.peer_win = max(16, min(MAX_RECV_WIN, recv_win))
            if base_seq > self.base_seq:
                for s in range(self.base_seq, base_seq):
                    entry = self.inflight.pop(s, None)
                    if entry is not None:
                        newly_acked += 1
                        if entry.retransmits == 0:
                            sample = max(0.002, min(1.0, now - entry.sent_at))
                            self.srtt = 0.85 * self.srtt + 0.15 * sample
                            self.session.srtt = self.srtt
                self.base_seq = base_seq
                if base_seq - 1 > self.max_sacked:
                    self.max_sacked = base_seq - 1

            for bi, bval in enumerate(bitmap):
                if not bval:
                    continue
                bit_base = base_seq + bi * 8
                for bit in range(8):
                    if bval & (1 << bit):
                        s = bit_base + bit
                        if s > self.max_sacked:
                            self.max_sacked = s
                        entry = self.inflight.pop(s, None)
                        if entry is not None:
                            newly_acked += 1
                            if entry.retransmits == 0:
                                sample = max(0.002, min(1.0, now - entry.sent_at))
                                self.srtt = 0.85 * self.srtt + 0.15 * sample

            if newly_acked > 0:
                self.last_progress = now
                if self.cwnd < self.ssthresh:
                    self.cwnd = min(float(MAX_CWND), self.cwnd + newly_acked * 0.6)
                else:
                    self.cwnd = min(float(MAX_CWND), self.cwnd + max(0.5, newly_acked / max(1.0, self.cwnd)))

            if self.base_seq >= self.total_chunks and not self.inflight:
                self.done.set()
        if newly_acked > 0 or self.done.is_set():
            self.wake.set()

    def on_done(self) -> None:
        self.done.set()
        self.wake.set()

    def on_cancel(self) -> None:
        self.cancelled.set()
        self.wake.set()

    def _run(self) -> None:
        fh = None
        try:
            # Send GET_META immediately; also immediately start sending first burst so 0 extra RTT wasted!
            self.resend_meta()
            if not self.meta.get("ok"):
                return
            if self.total_chunks == 0:
                # 0-byte file: send STREAM_DONE and wait briefly for client ack
                for _ in range(3):
                    self.session.send_packet(PTYPE_STREAM_DONE, self.stream_id, 0, b"DONE")
                    if self.done.wait(0.15) or self.cancelled.is_set():
                        break
                return

            if self.raw_bytes is None and self.file_path is not None:
                fh = self.file_path.open("rb")

            last_meta_resend = time.monotonic()
            last_done_ping = 0.0

            while not self.done.is_set() and not self.cancelled.is_set() and not self.session.closed:
                now = time.monotonic()
                if now - self.last_progress > 14.0:
                    break

                # If receiver hasn't sent any SACK yet, periodically re-send GET_META in case first was dropped
                if not self.meta_acked and (now - last_meta_resend) >= 0.15:
                    self.resend_meta()
                    last_meta_resend = now

                rto = max(0.045, min(0.65, self.srtt * 2.5))
                fast_rto = max(0.020, self.srtt * 0.85)

                to_resend: list[_InflightPkt] = []
                with self.lock:
                    cur_max = self.max_sacked
                    for s, entry in list(self.inflight.items()):
                        age = now - entry.sent_at
                        gap_lost = (s < cur_max - 1) and (age >= fast_rto)
                        if age >= rto or gap_lost:
                            to_resend.append(entry)
                            if len(to_resend) >= 24:
                                break
                    if to_resend and (now - self._last_cc_drop) >= max(0.04, self.srtt):
                        self.ssthresh = max(float(MIN_CWND), self.cwnd * 0.72)
                        self.cwnd = max(float(MIN_CWND), self.cwnd * 0.72)
                        self._last_cc_drop = now

                if to_resend:
                    for entry in to_resend:
                        if self.session.send_raw(entry.pkt):
                            entry.sent_at = now
                            entry.retransmits += 1

                # Send fresh chunks up to min(cwnd, peer_win); self-clocked by SACK arrivals (no OS timer-quantum sleep!)
                sent_fresh = 0
                while sent_fresh < 64 and not self.done.is_set() and not self.cancelled.is_set():
                    with self.lock:
                        if self.next_seq >= self.total_chunks:
                            break
                        win_lim = min(int(self.cwnd), self.peer_win, MAX_CWND)
                        in_flight_span = self.next_seq - self.base_seq
                        if in_flight_span >= win_lim or len(self.inflight) >= win_lim:
                            break
                        seq = self.next_seq
                        self.next_seq += 1

                    if self.raw_bytes is not None:
                        off = seq * self.chunk_size
                        chunk = self.raw_bytes[off : off + self.chunk_size]
                    else:
                        assert fh is not None
                        chunk = fh.read(self.chunk_size)

                    pkt = self.session.seal_packet(PTYPE_DATA, self.stream_id, seq, chunk)
                    t_now = time.monotonic()
                    with self.lock:
                        self.inflight[seq] = _InflightPkt(pkt=pkt, length=len(chunk), sent_at=t_now)
                    self.session.send_raw(pkt)
                    sent_fresh += 1

                # Check completion
                with self.lock:
                    all_sent = self.next_seq >= self.total_chunks
                    all_acked = self.base_seq >= self.total_chunks and not self.inflight
                if all_sent and all_acked:
                    if now - last_done_ping >= 0.08:
                        self.session.send_packet(PTYPE_STREAM_DONE, self.stream_id, self.total_chunks, b"DONE")
                        last_done_ping = now
                    if self.done.wait(0.05):
                        break
                    continue

                if sent_fresh == 0 and not to_resend:
                    self.wake.wait(0.005)
                    self.wake.clear()
        except Exception:
            pass
        finally:
            if fh is not None:
                try:
                    fh.close()
                except OSError:
                    pass
            self.session.remove_sender(self.stream_id)


class _UploadReceiverStream:
    """Receives one file uploaded from Android -> PC over reliable UDP and commits it cleanly."""

    def __init__(
        self,
        session: "P2PPeerSession",
        stream_id: int,
        conv_id: str,
        raw_name: str,
        total_size: int,
        total_chunks: int,
        chunk_size: int,
    ) -> None:
        self.session = session
        self.stream_id = stream_id
        self.conv_id = conv_id
        self.raw_name = raw_name
        self.total_size = total_size
        self.total_chunks = total_chunks
        self.chunk_size = chunk_size

        self.lock = threading.Lock()
        self.base_seq = 0
        self.ooo: dict[int, bytes] = {}
        self.written_bytes = 0
        self.since_sack = 0
        self.last_sack = time.monotonic()
        self.last_rx = time.monotonic()
        self.finished = False
        self.cancelled = False
        self.result_payload: bytes | None = None

        self.upload_id = ""
        self.part_path: Path | None = None
        self._fh = None
        self._sha = hashlib.sha256()

    def init_storage(self) -> dict[str, Any]:
        res = self.session.bridge.init_chunked_upload(self.conv_id, self.raw_name, self.total_size)
        if not res.get("ok"):
            return res
        self.upload_id = str(res.get("upload_id") or "")
        sess = self.session.bridge._upload_sessions.get(self.upload_id)
        if sess is None:
            return {"ok": False, "error": "上传会话创建失败"}
        self.part_path = sess.part_path
        self._fh = self.part_path.open("wb")
        return {"ok": True, "upload_id": self.upload_id}

    def send_ready(self, ok_dict: dict[str, Any]) -> None:
        payload = json.dumps(ok_dict, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        self.session.send_packet(PTYPE_PUT_READY, self.stream_id, 0, payload)

    def on_data(self, seq: int, payload: bytes) -> None:
        send_sack_now = False
        with self.lock:
            if self.cancelled or self.finished or self._fh is None:
                return
            self.last_rx = time.monotonic()
            if seq < self.base_seq:
                self.since_sack += 1
            elif seq == self.base_seq:
                self._fh.write(payload)
                self._sha.update(payload)
                self.written_bytes += len(payload)
                self.base_seq += 1
                while self.base_seq in self.ooo:
                    nxt = self.ooo.pop(self.base_seq)
                    self._fh.write(nxt)
                    self._sha.update(nxt)
                    self.written_bytes += len(nxt)
                    self.base_seq += 1
                self.since_sack += 1
            elif seq < self.base_seq + SACK_BITMAP_BYTES * 8:
                if seq not in self.ooo:
                    self.ooo[seq] = payload
                self.since_sack += 1
                # Gap detected -> send SACK promptly (rate-limited)
                if self.last_rx - self.last_sack >= 0.015:
                    send_sack_now = True

            if self.since_sack >= 8 or (self.last_rx - self.last_sack >= 0.02) or self.base_seq >= self.total_chunks:
                send_sack_now = True

            if send_sack_now:
                sack_bytes = self._build_sack_locked()
                self.since_sack = 0
                self.last_sack = self.last_rx
            else:
                sack_bytes = None

        if sack_bytes is not None:
            self.session.send_packet(PTYPE_SACK, self.stream_id, 0, sack_bytes)

    def _build_sack_locked(self) -> bytes:
        bm = bytearray(SACK_BITMAP_BYTES)
        base = self.base_seq
        for s in self.ooo:
            d = s - base
            if 0 <= d < SACK_BITMAP_BYTES * 8:
                bm[d >> 3] |= 1 << (d & 7)
        avail_win = max(32, MAX_RECV_WIN - len(self.ooo))
        return struct.pack(SACK_FMT, base, avail_win) + bytes(bm)

    def send_periodic_sack_if_needed(self) -> None:
        with self.lock:
            if self.cancelled or self.finished:
                return
            now = time.monotonic()
            if self.since_sack > 0 and (now - self.last_sack) >= 0.03:
                sack_bytes = self._build_sack_locked()
                self.since_sack = 0
                self.last_sack = now
            else:
                sack_bytes = None
        if sack_bytes is not None:
            self.session.send_packet(PTYPE_SACK, self.stream_id, 0, sack_bytes)

    def on_finish(self, expected_sha256: str) -> None:
        with self.lock:
            if self.result_payload is not None:
                res_bytes = self.result_payload
                self.session.send_packet(PTYPE_PUT_RESULT, self.stream_id, 0, res_bytes)
                return
            if self.cancelled:
                return
            if self.base_seq < self.total_chunks:
                sack_bytes = self._build_sack_locked()
                self.session.send_packet(PTYPE_SACK, self.stream_id, 0, sack_bytes)
                return
            if self._fh is not None:
                try:
                    self._fh.flush()
                    self._fh.close()
                finally:
                    self._fh = None
            self.finished = True
            written = self.written_bytes
            upload_id = self.upload_id

        # Update upload session received_bytes and finalize through MobileRemoteBridge
        sess = self.session.bridge._upload_sessions.get(upload_id)
        if sess is not None:
            sess.received_bytes = written
        res = self.session.bridge.finish_chunked_upload(
            self.conv_id,
            upload_id,
            expected_sha256=expected_sha256,
        )
        res_bytes = json.dumps(res, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        with self.lock:
            self.result_payload = res_bytes
        for _ in range(2):
            self.session.send_packet(PTYPE_PUT_RESULT, self.stream_id, 0, res_bytes)

    def cancel(self) -> None:
        with self.lock:
            self.cancelled = True
            fh = self._fh
            self._fh = None
            uid = self.upload_id
            self.ooo.clear()
        if fh is not None:
            try:
                fh.close()
            except OSError:
                pass
        if uid and not self.finished:
            try:
                self.session.bridge.cancel_chunked_upload(self.conv_id, uid)
            except Exception:
                pass


class P2PPeerSession:
    """One persistent AES-256-GCM UDP P2P session for a trusted Android device."""

    def __init__(
        self,
        bridge: "MobileRemoteBridge",
        device_id: str,
        peer_candidates: list[tuple[str, int]],
        *,
        include_stun: bool = True,
    ) -> None:
        self.bridge = bridge
        self.device_id = device_id
        self.sid = secrets.randbits(31) or 1
        self.key = secrets.token_bytes(32)
        self.aead = AESGCM(self.key)

        self.sock = _create_udp_socket()
        self.sock.bind(("0.0.0.0", 0))
        self.local_port = int(self.sock.getsockname()[1])
        self.local_candidates = gather_local_candidates(self.sock, include_stun=include_stun)
        self.peer_candidates = list(peer_candidates)

        self._tx_lock = threading.Lock()
        self._nonce_ctr = 0
        self._peer_lock = threading.Lock()
        self.peer_addr: tuple[str, int] | None = None
        self.punched = threading.Event()
        self.srtt = 0.04
        self.created_at = time.monotonic()
        self.last_active = self.created_at
        self.closed = False

        self._streams_lock = threading.Lock()
        self._senders: dict[int, _DownloadSenderStream] = {}
        self._receivers: dict[int, _UploadReceiverStream] = {}
        self._pending_get_ids: set[int] = set()
        self._pending_put_ids: set[int] = set()
        self._recent_meta: dict[int, bytes] = {}

        self._rx_thread = threading.Thread(target=self._rx_loop, name=f"p2p-rx-{self.sid}", daemon=True)
        self._rx_thread.start()
        if self.peer_candidates:
            threading.Thread(target=self._punch_loop, name=f"p2p-punch-{self.sid}", daemon=True).start()

    def handshake_response(self) -> dict[str, Any]:
        return {
            "ok": True,
            "sid": self.sid,
            "key": base64.b64encode(self.key).decode("ascii"),
            "candidates": self.local_candidates,
            "chunk_size": CHUNK_SIZE,
            "v": 1,
        }

    def seal_packet(self, ptype: int, stream_id: int, seq: int, payload: bytes, flags: int = 0) -> bytes:
        with self._tx_lock:
            self._nonce_ctr = (self._nonce_ctr + 1) & 0xFFFFFFFF
            if self._nonce_ctr == 0:
                self._nonce_ctr = 1
            nseq = self._nonce_ctr
        dir_flags = (DIR_S2C & 1) | (flags & 0xFE)
        hdr = struct.pack(HEADER_FMT, P2P_MAGIC, ptype, dir_flags, 0, self.sid, stream_id, seq, nseq)
        nonce = struct.pack(NONCE_FMT, DIR_S2C, b"\x00\x00\x00", self.sid, nseq)
        ct = self.aead.encrypt(nonce, payload, hdr)
        return hdr + ct

    def open_packet(self, raw: bytes) -> tuple[int, int, int, int, bytes] | None:
        if len(raw) < HEADER_SIZE + 16:
            return None
        magic, ptype, dir_flags, _res, sid, stream_id, seq, nseq = struct.unpack_from(HEADER_FMT, raw, 0)
        if magic != P2P_MAGIC or sid != self.sid:
            return None
        direction = dir_flags & 1
        if direction != DIR_C2S:
            return None
        hdr = raw[:HEADER_SIZE]
        nonce = struct.pack(NONCE_FMT, direction, b"\x00\x00\x00", sid, nseq)
        try:
            plain = self.aead.decrypt(nonce, raw[HEADER_SIZE:], hdr)
        except Exception:
            return None
        return ptype, dir_flags, stream_id, seq, plain

    def send_raw(self, pkt: bytes, addr: tuple[str, int] | None = None) -> bool:
        if self.closed:
            return False
        target = addr
        if target is None:
            with self._peer_lock:
                target = self.peer_addr
        if target is None:
            return False
        try:
            self.sock.sendto(pkt, target)
            return True
        except OSError:
            return False

    def send_packet(
        self,
        ptype: int,
        stream_id: int,
        seq: int,
        payload: bytes,
        *,
        addr: tuple[str, int] | None = None,
    ) -> bool:
        pkt = self.seal_packet(ptype, stream_id, seq, payload)
        return self.send_raw(pkt, addr=addr)

    def _punch_loop(self) -> None:
        deadline = time.monotonic() + 10.0
        while not self.closed and not self.punched.is_set() and time.monotonic() < deadline:
            for cand in self.peer_candidates:
                if self.closed or self.punched.is_set():
                    return
                self.send_packet(PTYPE_PUNCH, 0, 0, b"PUNCH", addr=cand)
            self.punched.wait(0.12)
        if not self.punched.is_set():
            self.close()

    def remove_sender(self, stream_id: int) -> None:
        with self._streams_lock:
            self._senders.pop(stream_id, None)

    def _handle_get_req(self, stream_id: int, payload: bytes) -> None:
        with self._streams_lock:
            existing = self._senders.get(stream_id)
            cached_err = self._recent_meta.get(stream_id)
            if existing is None and cached_err is None:
                if stream_id in self._pending_get_ids:
                    return
                self._pending_get_ids.add(stream_id)
        if existing is not None:
            existing.resend_meta()
            return
        if cached_err is not None:
            self.send_packet(PTYPE_GET_META, stream_id, 0, cached_err)
            return

        try:
            try:
                req = json.loads(payload.decode("utf-8"))
            except Exception:
                err = json.dumps({"ok": False, "code": 400, "error": "无效请求"}).encode("utf-8")
                self.send_packet(PTYPE_GET_META, stream_id, 0, err)
                return

            req_path = str(req.get("path") or "")
            conv_id = str(req.get("conv_id") or "")
            scope = str(req.get("scope") or "").strip().lower()
            want_thumb = bool(req.get("thumb", False))
            try:
                max_w = int(req.get("w") or 960)
            except (ValueError, TypeError):
                max_w = 960
            max_w = max(240, min(2560, max_w))

            if scope == "host" or conv_id == "__host__":
                fpath = self.bridge.resolve_host_file(req_path)
            else:
                fpath = self.bridge.resolve_allowed_file(req_path, conv_id)
            if fpath is None or not fpath.is_file():
                err = json.dumps(
                    {"ok": False, "code": 404, "error": "文件不存在或无权访问"},
                    ensure_ascii=False,
                    separators=(",", ":"),
                ).encode("utf-8")
                with self._streams_lock:
                    self._recent_meta[stream_id] = err
                    if len(self._recent_meta) > 64:
                        self._recent_meta.pop(next(iter(self._recent_meta)))
                self.send_packet(PTYPE_GET_META, stream_id, 0, err)
                return

            raw_bytes: bytes | None = None
            mime, _ = mimetypes.guess_type(str(fpath))
            mime = mime or "application/octet-stream"
            size = fpath.stat().st_size

            if want_thumb:
                thumb = self.bridge.build_image_thumbnail(fpath, max_edge=max_w)
                if thumb is not None:
                    raw_bytes, mime = thumb
                    size = len(raw_bytes)

            chunks = (size + CHUNK_SIZE - 1) // CHUNK_SIZE if size > 0 else 0
            meta = {
                "ok": True,
                "size": size,
                "chunks": chunks,
                "chunk_size": CHUNK_SIZE,
                "mime": mime,
                "name": fpath.name,
            }
            sender = _DownloadSenderStream(
                self,
                stream_id,
                meta,
                raw_bytes=raw_bytes,
                file_path=None if raw_bytes is not None else fpath,
            )
            with self._streams_lock:
                self._senders[stream_id] = sender
            sender.start()
        finally:
            with self._streams_lock:
                self._pending_get_ids.discard(stream_id)

    def _handle_put_req(self, stream_id: int, payload: bytes) -> None:
        with self._streams_lock:
            existing = self._receivers.get(stream_id)
            if existing is None:
                if stream_id in self._pending_put_ids:
                    return
                self._pending_put_ids.add(stream_id)
        if existing is not None:
            existing.send_ready({"ok": True, "upload_id": existing.upload_id})
            return

        try:
            try:
                req = json.loads(payload.decode("utf-8"))
            except Exception:
                err = json.dumps({"ok": False, "code": 400, "error": "无效上传请求"}).encode("utf-8")
                self.send_packet(PTYPE_PUT_READY, stream_id, 0, err)
                return

            conv_id = str(req.get("conv_id") or "")
            raw_name = str(req.get("name") or "file.bin")
            total_size = int(req.get("size") or 0)
            chunk_size = max(512, min(CHUNK_SIZE, int(req.get("chunk_size") or CHUNK_SIZE)))
            total_chunks = int(req.get("chunks") or ((total_size + chunk_size - 1) // chunk_size if total_size else 0))

            rec = _UploadReceiverStream(self, stream_id, conv_id, raw_name, total_size, total_chunks, chunk_size)
            init_res = rec.init_storage()
            if not init_res.get("ok"):
                rec.send_ready(init_res)
                return
            with self._streams_lock:
                self._receivers[stream_id] = rec
            rec.send_ready(init_res)
        finally:
            with self._streams_lock:
                self._pending_put_ids.discard(stream_id)

    def _rx_loop(self) -> None:
        self.sock.settimeout(0.05)
        last_housekeep = time.monotonic()
        while not self.closed:
            try:
                raw, addr = self.sock.recvfrom(4096)
            except ConnectionResetError:
                # Windows can report ICMP errors from a different STUN or LAN candidate.
                continue
            except socket.timeout:
                now = time.monotonic()
                if now - last_housekeep >= 0.04:
                    last_housekeep = now
                    if now - self.last_active > SESSION_IDLE_TIMEOUT:
                        self.close()
                        return
                    with self._streams_lock:
                        recs = list(self._receivers.values())
                    for rec in recs:
                        rec.send_periodic_sack_if_needed()
                        if rec.finished and (now - rec.last_rx) > 30.0:
                            with self._streams_lock:
                                self._receivers.pop(rec.stream_id, None)
                        elif not rec.finished and (now - rec.last_rx) > 25.0:
                            rec.cancel()
                            with self._streams_lock:
                                self._receivers.pop(rec.stream_id, None)
                continue
            except OSError:
                self.close()
                break

            parsed = self.open_packet(raw)
            if parsed is None:
                continue

            ptype, _flags, stream_id, seq, plain = parsed
            self.last_active = time.monotonic()
            with self._peer_lock:
                self.peer_addr = addr

            if ptype == PTYPE_PUNCH:
                self.punched.set()
                for _ in range(2):
                    self.send_packet(PTYPE_PUNCH_ACK, 0, 0, b"ACK", addr=addr)
            elif ptype == PTYPE_PUNCH_ACK:
                self.punched.set()
            elif ptype == PTYPE_PING:
                self.punched.set()
                self.send_packet(PTYPE_PONG, 0, seq, plain, addr=addr)
            elif ptype == PTYPE_CLOSE:
                self.close()
                break
            elif ptype == PTYPE_GET_REQ:
                self.punched.set()
                threading.Thread(
                    target=self._handle_get_req,
                    args=(stream_id, plain),
                    daemon=True,
                ).start()
            elif ptype == PTYPE_SACK:
                if len(plain) >= 8:
                    base_seq, recv_win = struct.unpack_from(SACK_FMT, plain, 0)
                    bitmap = plain[8:]
                    with self._streams_lock:
                        sender = self._senders.get(stream_id)
                    if sender is not None:
                        sender.on_sack(base_seq, recv_win, bitmap)
            elif ptype == PTYPE_STREAM_DONE:
                with self._streams_lock:
                    sender = self._senders.get(stream_id)
                if sender is not None:
                    sender.on_done()
            elif ptype == PTYPE_STREAM_CANCEL:
                with self._streams_lock:
                    sender = self._senders.pop(stream_id, None)
                    rec = self._receivers.pop(stream_id, None)
                if sender is not None:
                    sender.on_cancel()
                if rec is not None:
                    rec.cancel()
            elif ptype == PTYPE_PUT_REQ:
                self.punched.set()
                threading.Thread(
                    target=self._handle_put_req,
                    args=(stream_id, plain),
                    daemon=True,
                ).start()
            elif ptype == PTYPE_DATA:
                with self._streams_lock:
                    rec = self._receivers.get(stream_id)
                if rec is not None:
                    rec.on_data(seq, plain)
            elif ptype == PTYPE_PUT_FINISH:
                with self._streams_lock:
                    rec = self._receivers.get(stream_id)
                if rec is not None:
                    try:
                        exp = str(json.loads(plain.decode("utf-8")).get("sha256") or "")
                    except Exception:
                        exp = ""
                    threading.Thread(target=rec.on_finish, args=(exp,), daemon=True).start()

    def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        self.punched.set()
        with self._streams_lock:
            senders = list(self._senders.values())
            recs = list(self._receivers.values())
            self._senders.clear()
            self._receivers.clear()
        for s in senders:
            s.on_cancel()
        for r in recs:
            r.cancel()
        try:
            self.sock.close()
        except OSError:
            pass


class P2PManager:
    """Manages active per-device UDP P2P sessions for MobileRemoteBridge."""

    def __init__(self, bridge: "MobileRemoteBridge") -> None:
        self.bridge = bridge
        self._lock = threading.Lock()
        self._sessions: dict[str, P2PPeerSession] = {}

    def _prune_stale_locked(self) -> None:
        now = time.monotonic()
        stale = [
            did for did, s in self._sessions.items()
            if s.closed or (now - s.last_active) > SESSION_IDLE_TIMEOUT
        ]
        for did in stale:
            sess = self._sessions.pop(did, None)
            if sess is not None:
                sess.close()

    def handle_handshake(
        self,
        device_id: str,
        payload: dict[str, Any],
        *,
        include_stun: bool = True,
    ) -> dict[str, Any]:
        peer_cands = _normalize_candidates(payload.get("candidates"))
        sess = P2PPeerSession(
            self.bridge,
            device_id,
            peer_cands,
            include_stun=include_stun,
        )
        old: P2PPeerSession | None = None
        with self._lock:
            self._prune_stale_locked()
            old = self._sessions.get(device_id)
            self._sessions[device_id] = sess
        if old is not None:
            threading.Thread(target=old.close, daemon=True).start()
        return sess.handshake_response()

    def close_device(self, device_id: str) -> None:
        with self._lock:
            sess = self._sessions.pop(device_id, None)
        if sess is not None:
            sess.close()

    def stop_all(self) -> None:
        with self._lock:
            sessions = list(self._sessions.values())
            self._sessions.clear()
        for sess in sessions:
            sess.close()
