from __future__ import annotations

import asyncio
from collections import OrderedDict
import os
import re
import threading
from typing import Any, Callable
from urllib.parse import urlsplit

try:
    import edge_tts  # type: ignore[import-not-found]
    HAS_EDGE_TTS = True
except Exception:  # pragma: no cover
    edge_tts = None
    HAS_EDGE_TTS = False


DEFAULT_VOICE = "zh-CN-XiaoxiaoNeural"
DEFAULT_RATE = "+10%"
MAX_TTS_CHARS = 800

VOICE_PRESETS: list[dict[str, str]] = [
    {"id": "zh-CN-XiaoxiaoNeural", "label": "晓晓 · 温柔女声", "gender": "female"},
    {"id": "zh-CN-YunxiNeural", "label": "云希 · 阳光男声", "gender": "male"},
    {"id": "zh-CN-XiaoyiNeural", "label": "晓伊 · 甜美女声", "gender": "female"},
    {"id": "zh-CN-YunjianNeural", "label": "云健 · 沉稳男声", "gender": "male"},
    {"id": "zh-CN-YunyangNeural", "label": "云扬 · 清晰男声", "gender": "male"},
]

_VOICE_RE = re.compile(r"^[a-zA-Z]{2,3}-[a-zA-Z]{2,4}-[A-Za-z0-9]+Neural$")
_RATE_RE = re.compile(r"^([+-]?)(\d{1,3})%$")
_SPEAKABLE_RE = re.compile(r"[\u4e00-\u9fffA-Za-z0-9]")


def normalize_voice(voice: str | None) -> str:
    v = (voice or "").strip()
    if v and _VOICE_RE.match(v):
        return v
    return DEFAULT_VOICE


def normalize_rate(rate: str | float | int | None) -> str:
    if rate is None:
        return DEFAULT_RATE
    if isinstance(rate, (int, float)):
        pct = round((float(rate) - 1.0) * 100)
        pct = max(-50, min(100, pct))
        return f"+{pct}%" if pct >= 0 else f"{pct}%"
    raw = str(rate).strip()
    if not raw:
        return DEFAULT_RATE
    m = _RATE_RE.match(raw)
    if m:
        sign = m.group(1) or "+"
        val = int(m.group(2))
        if sign == "-":
            val = min(50, val)
            return f"-{val}%" if val > 0 else "+0%"
        val = min(100, val)
        return f"+{val}%"
    try:
        flt = float(raw.rstrip("xX"))
        if 0.4 <= flt <= 2.5:
            pct = max(-50, min(100, round((flt - 1.0) * 100)))
            return f"+{pct}%" if pct >= 0 else f"{pct}%"
    except ValueError:
        pass
    return DEFAULT_RATE


def clean_tts_text(text: str) -> str:
    cleaned = str(text or "")
    cleaned = cleaned.replace("\u200b", "").replace("\ufeff", "").replace("\r", " ")
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    if len(cleaned) > MAX_TTS_CHARS:
        cleaned = cleaned[:MAX_TTS_CHARS]
    return cleaned


def _to_http_proxy(raw_url: str) -> str | None:
    """Convert an HTTP(S) proxy URL or localhost mixed-port SOCKS proxy URL to an HTTP proxy for aiohttp."""
    raw = (raw_url or "").strip()
    if not raw:
        return None
    if "://" not in raw:
        raw = "http://" + raw
    try:
        parsed = urlsplit(raw)
    except Exception:
        return None
    scheme = (parsed.scheme or "").lower()
    host = (parsed.hostname or "").strip()
    port = parsed.port
    if not host or not port:
        return None
    if scheme in ("http", "https"):
        return f"{scheme}://{host}:{port}"
    # Local proxy tools (V2rayN / Clash / Mihomo) typically serve mixed HTTP + SOCKS on 127.0.0.1
    if scheme.startswith("socks") and host in ("127.0.0.1", "localhost"):
        return f"http://{host}:{port}"
    return None


class EdgeTtsEngine:
    """Thread-safe host-side Edge Neural TTS synthesizer with LRU cache & automatic proxy/direct fallback."""

    def __init__(
        self,
        *,
        get_proxy_url: Callable[[], str] | None = None,
        cache_size: int = 96,
        attempt_timeout: float = 8.5,
    ) -> None:
        self._get_proxy_url = get_proxy_url
        self._cache_size = max(16, int(cache_size))
        self._attempt_timeout = max(3.0, float(attempt_timeout))

        self._lock = threading.Lock()
        self._cache: OrderedDict[tuple[str, str, str], bytes] = OrderedDict()
        self._preferred_proxy: str | None = None
        self._preferred_proxy_set: bool = False

        self._loop: asyncio.AbstractEventLoop | None = None
        self._loop_thread: threading.Thread | None = None
        self._loop_ready = threading.Event()

    @property
    def available(self) -> bool:
        return HAS_EDGE_TTS

    def list_voices(self) -> list[dict[str, str]]:
        return [dict(v) for v in VOICE_PRESETS]

    def _ensure_loop(self) -> asyncio.AbstractEventLoop:
        with self._lock:
            if self._loop is not None and self._loop_thread is not None and self._loop_thread.is_alive():
                return self._loop
            self._loop_ready.clear()

            def _runner() -> None:
                loop = asyncio.new_event_loop()
                asyncio.set_event_loop(loop)
                self._loop = loop
                self._loop_ready.set()
                try:
                    loop.run_forever()
                finally:
                    try:
                        loop.close()
                    except Exception:
                        pass

            self._loop_thread = threading.Thread(target=_runner, name="edge-tts-loop", daemon=True)
            self._loop_thread.start()

        self._loop_ready.wait(timeout=3.0)
        if self._loop is None:
            raise RuntimeError("TTS 异步引擎启动失败")
        return self._loop

    def _proxy_candidates(self) -> list[str | None]:
        candidates: list[str | None] = []
        with self._lock:
            if self._preferred_proxy_set:
                candidates.append(self._preferred_proxy)

        raw_sources: list[str] = []
        if self._get_proxy_url is not None:
            try:
                val = self._get_proxy_url() or ""
                if val:
                    raw_sources.append(val)
            except Exception:
                pass
        for env_key in ("HTTPS_PROXY", "HTTP_PROXY", "ALL_PROXY", "https_proxy", "http_proxy", "all_proxy"):
            val = os.environ.get(env_key, "").strip()
            if val:
                raw_sources.append(val)

        for raw in raw_sources:
            http_p = _to_http_proxy(raw)
            if http_p and http_p not in candidates:
                candidates.append(http_p)

        if None not in candidates:
            candidates.append(None)
        return candidates

    async def _synth_once(self, text: str, voice: str, rate: str, proxy: str | None) -> bytes:
        assert edge_tts is not None
        comm = edge_tts.Communicate(text, voice=voice, rate=rate, proxy=proxy)
        chunks: list[bytes] = []
        async for item in comm.stream():
            if item.get("type") == "audio":
                data = item.get("data")
                if data:
                    chunks.append(data)
        audio = b"".join(chunks)
        if not audio:
            raise RuntimeError("NoAudioReceived")
        return audio

    async def _synth_with_fallback(self, text: str, voice: str, rate: str) -> bytes:
        candidates = self._proxy_candidates()
        # Try each candidate; if only 1 candidate exists (e.g. direct only), allow 1 fast retry on transient errors
        attempts: list[str | None] = list(candidates)
        if len(attempts) == 1:
            attempts.append(attempts[0])

        last_err: Exception | None = None
        for idx, proxy in enumerate(attempts[:3]):
            try:
                audio = await asyncio.wait_for(
                    self._synth_once(text, voice, rate, proxy),
                    timeout=self._attempt_timeout,
                )
                with self._lock:
                    self._preferred_proxy = proxy
                    self._preferred_proxy_set = True
                return audio
            except Exception as exc:
                last_err = exc
                if idx == 0:
                    await asyncio.sleep(0.15)
        raise RuntimeError(f"Edge TTS 合成失败：{last_err}")

    def synthesize(
        self,
        text: str,
        *,
        voice: str | None = None,
        rate: str | float | int | None = None,
    ) -> tuple[bytes | None, str]:
        """Synthesize text into MP3 bytes. Returns `(mp3_bytes, error_message)`."""
        if not HAS_EDGE_TTS:
            return None, "电脑端未安装 edge-tts 模块"

        cleaned = clean_tts_text(text)
        if not cleaned or not _SPEAKABLE_RE.search(cleaned):
            return None, "无可朗读文本"

        v = normalize_voice(voice)
        r = normalize_rate(rate)
        cache_key = (v, r, cleaned)

        with self._lock:
            cached = self._cache.get(cache_key)
            if cached is not None:
                self._cache.move_to_end(cache_key)
                return cached, ""

        try:
            loop = self._ensure_loop()
            fut = asyncio.run_coroutine_threadsafe(
                self._synth_with_fallback(cleaned, v, r),
                loop,
            )
            audio = fut.result(timeout=self._attempt_timeout * 2.5 + 2.0)
        except Exception as exc:
            return None, str(exc)

        with self._lock:
            self._cache[cache_key] = audio
            while len(self._cache) > self._cache_size:
                self._cache.popitem(last=False)
        return audio, ""

    def close(self) -> None:
        with self._lock:
            loop = self._loop
            self._loop = None
        if loop is not None:
            try:
                loop.call_soon_threadsafe(loop.stop)
            except Exception:
                pass
