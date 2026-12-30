package com.aiteam.workbench;

import android.content.ContentResolver;
import android.content.ContentValues;
import android.content.Context;
import android.content.SharedPreferences;
import android.net.Uri;
import android.os.Build;
import android.os.Environment;
import android.provider.MediaStore;
import android.util.Base64;

import org.json.JSONObject;

import java.io.BufferedReader;
import java.io.ByteArrayOutputStream;
import java.io.File;
import java.io.FileInputStream;
import java.io.FileOutputStream;
import java.io.InputStream;
import java.io.InputStreamReader;
import java.io.OutputStream;
import java.net.HttpURLConnection;
import java.net.URL;
import java.net.URLEncoder;
import java.nio.charset.StandardCharsets;
import java.security.MessageDigest;
import java.security.SecureRandom;
import java.util.Arrays;
import java.util.HashMap;
import java.util.Map;
import java.util.concurrent.CountDownLatch;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.atomic.AtomicBoolean;
import java.util.concurrent.atomic.AtomicReference;
import java.util.zip.GZIPInputStream;

/**
 * High-speed lock-free signed HTTP + chunked SSE client with parallel LAN/WAN probing,
 * gzip compression, instant foreground wake-up, and hardware Android Keystore ECDSA auth.
 */
public final class ApiClient {
    private static final String PREFS = "aiteam_remote_host";
    private static final SecureRandom RNG = new SecureRandom();

    public interface PairListener {
        void onState(String status, String message, JSONObject info);
    }

    public interface SseListener {
        void onConnectionState(String mode, String activeUrl);
        void onEvent(String eventType, String jsonData);
    }

    public interface DownloadProgress {
        void onProgress(long downloaded, long total, String route);
    }

    public interface UploadProgress {
        void onProgress(long sent, long total, long bytesPerSec, String phase, String detail);
    }

    public static final class UploadHandle {
        public final String clientUploadId;
        public final AtomicBoolean cancelled = new AtomicBoolean(false);
        public final AtomicReference<HttpURLConnection> activeConn = new AtomicReference<>(null);
        public volatile String serverUploadId = "";
        public volatile String convId = "";

        public UploadHandle(String clientUploadId, String convId) {
            this.clientUploadId = clientUploadId;
            this.convId = convId == null ? "" : convId;
        }

        public void cancel() {
            cancelled.set(true);
            HttpURLConnection c = activeConn.getAndSet(null);
            if (c != null) {
                Thread t = new Thread(() -> {
                    try { c.disconnect(); } catch (Exception ignored) {}
                }, "upload-abort");
                t.setDaemon(true);
                t.start();
            }
        }
    }

    public static final class DownloadResult {
        public final Uri contentUri;
        public final String displayPath;
        public final String fileName;
        public final String mime;
        public final long bytes;

        public DownloadResult(Uri contentUri, String displayPath, String fileName, String mime, long bytes) {
            this.contentUri = contentUri;
            this.displayPath = displayPath;
            this.fileName = fileName;
            this.mime = mime;
            this.bytes = bytes;
        }
    }

    /**
     * Returns true ONLY when the PC server explicitly confirms this device was revoked or deleted.
     * Transient 401s (OkHttp GET retry nonce replay, proxy hiccup, Keystore sleep glitch) return false.
     */
    public static boolean isTrulyRevoked(int code, String bodyText) {
        if (code != 401 || bodyText == null || bodyText.isEmpty()) return false;
        try {
            JSONObject obj = new JSONObject(bodyText);
            String c = obj.optString("code", "");
            return "DEVICE_REVOKED".equals(c) || "DEVICE_UNKNOWN".equals(c);
        } catch (Exception ignored) {
            return false;
        }
    }

    public static String cleanRemotePath(String raw) {
        if (raw == null) return "";
        String s = raw.trim()
                .replace("&lt;", "<")
                .replace("&gt;", ">")
                .replace("&amp;", "&")
                .replace("&quot;", "\"");
        while (s.length() >= 2 && ((s.startsWith("<") && s.endsWith(">"))
                || (s.startsWith("\"") && s.endsWith("\""))
                || (s.startsWith("'") && s.endsWith("'")))) {
            s = s.substring(1, s.length() - 1).trim();
        }
        if (s.toLowerCase().startsWith("file:///") && s.length() > 10 && s.charAt(9) == ':') {
            s = s.substring(8);
        } else if (s.toLowerCase().startsWith("file://")) {
            s = s.substring(7);
        }
        return s.trim();
    }

    public static final class HttpResult {
        public final int code;
        public final byte[] body;
        public final String contentType;
        public final String error;

        public HttpResult(int code, byte[] body, String contentType, String error) {
            this.code = code;
            this.body = body;
            this.contentType = contentType;
            this.error = error;
        }

        public String bodyText() {
            return body == null ? "" : new String(body, StandardCharsets.UTF_8);
        }
    }

    private final Context ctx;
    private final DeviceIdentity identity;
    private final SharedPreferences prefs;

    private final Object probeLock = new Object();
    private CountDownLatch inFlightProbe = null;
    private volatile String activeBaseUrl = "";
    private volatile String activeMode = ""; // "lan" | "wan"
    private volatile long lastProbeMs = 0L;
    private volatile long freshSocketUntilMs = 0L;
    private volatile boolean sseConnected = false;
    private volatile int consecutiveProbeFailures = 0;
    private volatile boolean networkChangePending = false;
    private final AtomicBoolean sseRunning = new AtomicBoolean(false);
    private final AtomicBoolean wakeRequested = new AtomicBoolean(false);
    private volatile HttpURLConnection sseConn = null;
    private volatile Thread sseThread = null;
    private volatile SseListener activeSseListener = null;
    private final P2pClient p2p;

    public ApiClient(Context context, DeviceIdentity identity) {
        this.ctx = context.getApplicationContext();
        this.identity = identity;
        this.prefs = this.ctx.getSharedPreferences(PREFS, Context.MODE_PRIVATE);
        this.p2p = new P2pClient((p2pUp, rttMs, peerIp) -> {
            SseListener listener = activeSseListener;
            if (listener != null && sseConnected && "wan".equals(activeMode)) {
                listener.onConnectionState(p2pUp ? "p2p" : "wan", activeBaseUrl);
            }
        });
    }

    public boolean isP2pActive() {
        return "wan".equals(activeMode) && p2p.isConnected();
    }

    public String getEffectiveMode() {
        if ("wan".equals(activeMode) && p2p.isConnected()) return "p2p";
        return activeMode;
    }

    public void resetP2pCooldown() {
        p2p.resetCooldown();
    }

    private void ensureP2pIfWan(boolean force) {
        if (!"wan".equals(activeMode)) {
            if (p2p.isConnected()) p2p.disconnect();
            return;
        }
        if (force) p2p.resetCooldown();
        p2p.connectAsync(bodyJson -> {
            HttpResult res = signedRequest("POST", "api/p2p/handshake",
                    bodyJson.getBytes(StandardCharsets.UTF_8), null, 8000, false);
            if (res == null || res.code != 200) return null;
            return new JSONObject(res.bodyText());
        }, force);
    }

    public boolean isPaired() {
        return prefs.getBoolean("paired", false);
    }

    public JSONObject getSavedHostJson() {
        JSONObject o = new JSONObject();
        try {
            o.put("paired", prefs.getBoolean("paired", false));
            o.put("pc_name", prefs.getString("pc_name", ""));
            o.put("lan", prefs.getString("lan", ""));
            o.put("wan", prefs.getString("wan", ""));
            o.put("device_name", prefs.getString("device_name", identity.getDefaultDeviceName()));
            o.put("mode", getEffectiveMode());
            o.put("active_url", activeBaseUrl);
            o.put("p2p_active", isP2pActive());
            o.put("p2p_rtt_ms", p2p.getRttMs());
            o.put("p2p_status", p2p.getStatus());
            o.put("p2p_peer", p2p.getPeerIp());
        } catch (Exception ignored) {
        }
        return o;
    }

    public void saveHost(String pcName, String lan, String wan, String deviceName, boolean paired) {
        prefs.edit()
                .putString("pc_name", trimSlash(pcName))
                .putString("lan", trimSlash(lan))
                .putString("wan", trimSlash(wan))
                .putString("device_name", deviceName == null ? "" : deviceName)
                .putBoolean("paired", paired)
                .apply();
    }

    public void clearHost() {
        stopSse();
        p2p.disconnect();
        activeBaseUrl = "";
        activeMode = "";
        lastProbeMs = 0L;
        consecutiveProbeFailures = 0;
        networkChangePending = false;
        sseConnected = false;
        prefs.edit().clear().apply();
    }

    public String getActiveMode() {
        return activeMode;
    }

    public void prepareFreshSockets() {
        freshSocketUntilMs = System.currentTimeMillis() + 2000L;
    }

    private static String trimSlash(String s) {
        if (s == null) return "";
        String t = s.trim();
        while (t.endsWith("/")) t = t.substring(0, t.length() - 1);
        return t;
    }

    private static String randomNonce() {
        byte[] b = new byte[12];
        RNG.nextBytes(b);
        StringBuilder sb = new StringBuilder(24);
        for (byte x : b) sb.append(String.format("%02x", x & 0xFF));
        return sb.toString();
    }

    private static HttpURLConnection openConnection(URL url) throws Exception {
        HttpURLConnection conn = (HttpURLConnection) ("http".equals(url.getProtocol())
                ? url.openConnection(java.net.Proxy.NO_PROXY) : url.openConnection());
        conn.setInstanceFollowRedirects(false);
        conn.setRequestProperty("X-Pinggy-No-Screen", "1");
        return conn;
    }

    private boolean pingBase(String baseUrl, int timeoutMs) {
        if (baseUrl == null || baseUrl.isEmpty()) return false;
        HttpURLConnection conn = null;
        try {
            URL url = new URL(baseUrl + "/api/ping");
            conn = openConnection(url);
            conn.setRequestMethod("GET");
            conn.setConnectTimeout(timeoutMs);
            conn.setReadTimeout(timeoutMs);
            conn.setRequestProperty("Connection", "close");
            conn.setRequestProperty("X-Pinggy-No-Screen", "1");
            int code = conn.getResponseCode();
            if (code != 200) return false;
            JSONObject info = new JSONObject(readSmallStream(conn.getInputStream()));
            return info.optBoolean("ok") && info.optInt("v") == 1 && info.has("pc");
        } catch (Exception e) {
            return false;
        } finally {
            if (conn != null) conn.disconnect();
        }
    }

    private boolean pingWanWithQuickRetry(String wan, int totalBudgetMs) {
        long start = System.currentTimeMillis();
        int firstTimeout = Math.min(totalBudgetMs, 7000);
        if (pingBase(wan, firstTimeout)) {
            return true;
        }
        long elapsed = System.currentTimeMillis() - start;
        long rem = totalBudgetMs - elapsed;
        // Fast failure (e.g. transient TLS reset or stale NAT) -> immediate 2nd attempt within budget
        if (rem >= 2500L) {
            try { Thread.sleep(200); } catch (InterruptedException ignored) { return false; }
            return pingBase(wan, (int) Math.min(rem - 200L, 6500L));
        }
        return false;
    }

    /**
     * Lock-free parallel LAN/WAN race: gives LAN a tiny 120ms head-start so Wi-Fi always wins
     * in ~15ms, while 4G/5G or slow tunnels get a generous 10.5s WAN window without false timeouts.
     * Returns [url, mode, reachable("1"|"0")].
     */
    private String[] raceFastestEndpoint(String lan, String wan) {
        if (lan.isEmpty() && wan.isEmpty()) return new String[]{"", "", "0"};
        if (wan.isEmpty()) {
            boolean ok = pingBase(lan, 2000);
            return new String[]{ok ? lan : "", ok ? "lan" : "", ok ? "1" : "0"};
        }
        if (lan.isEmpty()) {
            boolean ok = pingWanWithQuickRetry(wan, 10500);
            return new String[]{ok ? wan : "", ok ? "wan" : "", ok ? "1" : "0"};
        }

        AtomicReference<String[]> winner = new AtomicReference<>(null);
        CountDownLatch latch = new CountDownLatch(1);
        CountDownLatch bothDone = new CountDownLatch(2);

        Thread tLan = new Thread(() -> {
            try {
                if (pingBase(lan, 1800)) {
                    if (winner.compareAndSet(null, new String[]{lan, "lan", "1"})) {
                        latch.countDown();
                    }
                }
            } finally {
                bothDone.countDown();
            }
        }, "probe-lan");

        Thread tWan = new Thread(() -> {
            try {
                try { Thread.sleep(120); } catch (InterruptedException ignored) {}
                if (winner.get() != null) return;
                if (pingWanWithQuickRetry(wan, 10500)) {
                    if (winner.compareAndSet(null, new String[]{wan, "wan", "1"})) {
                        latch.countDown();
                    }
                }
            } finally {
                bothDone.countDown();
            }
        }, "probe-wan");

        tLan.setDaemon(true);
        tWan.setDaemon(true);
        tLan.start();
        tWan.start();

        try {
            // Wait until either succeeds or both finish (max 10.8s)
            long end = System.currentTimeMillis() + 10800L;
            while (winner.get() == null && bothDone.getCount() > 0 && System.currentTimeMillis() < end) {
                latch.await(150, TimeUnit.MILLISECONDS);
            }
        } catch (InterruptedException ignored) {
        }
        String[] res = winner.get();
        if (res != null) return res;
        return new String[]{"", "", "0"};
    }

    public String resolveBaseUrl(boolean forceProbe) {
        String cur = activeBaseUrl;
        if (!forceProbe && !cur.isEmpty()) {
            return cur;
        }
        String lan = trimSlash(prefs.getString("lan", ""));
        String wan = trimSlash(prefs.getString("wan", ""));
        if (lan.isEmpty() && wan.isEmpty()) return "";

        CountDownLatch waitLatch = null;
        CountDownLatch myLatch = null;
        synchronized (probeLock) {
            cur = activeBaseUrl;
            if (!forceProbe && !cur.isEmpty()) {
                return cur;
            }
            if (inFlightProbe != null) {
                waitLatch = inFlightProbe;
            } else {
                long now = System.currentTimeMillis();
                long minGap = cur.isEmpty() ? 800L : 1500L;
                if (!forceProbe && (now - lastProbeMs) < minGap) {
                    return cur;
                }
                myLatch = new CountDownLatch(1);
                inFlightProbe = myLatch;
            }
        }

        if (waitLatch != null) {
            try {
                waitLatch.await(11200L, TimeUnit.MILLISECONDS);
            } catch (InterruptedException ignored) {
                Thread.currentThread().interrupt();
            }
            return activeBaseUrl;
        }

        try {
            String[] best = raceFastestEndpoint(lan, wan);
            boolean reachable = best.length >= 3 && "1".equals(best[2]) && !best[0].isEmpty();
            synchronized (probeLock) {
                lastProbeMs = System.currentTimeMillis();
                if (reachable) {
                    activeBaseUrl = best[0];
                    activeMode = best[1];
                    consecutiveProbeFailures = 0;
                    networkChangePending = false;
                } else {
                    consecutiveProbeFailures++;
                    // Preserve last known base URL across a single transient WAN hiccup unless network switched
                    if (consecutiveProbeFailures >= 2 || networkChangePending) {
                        activeBaseUrl = "";
                        activeMode = "";
                    }
                }
                return activeBaseUrl;
            }
        } finally {
            synchronized (probeLock) {
                if (inFlightProbe == myLatch) {
                    inFlightProbe = null;
                }
            }
            myLatch.countDown();
        }
    }

    public void pairWithPayload(String rawPayload, PairListener listener) {
        try {
            JSONObject qr = new JSONObject(rawPayload.trim());
            String pc = qr.optString("pc", "电脑工作台");
            String lan = trimSlash(qr.optString("lan", ""));
            String wan = trimSlash(qr.optString("wan", ""));
            String code = qr.optString("code", "").trim();
            if (code.isEmpty() || (lan.isEmpty() && wan.isEmpty())) {
                listener.onState("error", "二维码格式无效，请扫描电脑端「手机远程」页面中的配对二维码。", null);
                return;
            }

            listener.onState("connecting", "正在探测电脑连接通道…", null);
            String[] best = raceFastestEndpoint(lan, wan);
            String base = best[0];
            String mode = best[1];
            boolean reachable = best.length >= 3 && "1".equals(best[2]);
            if (base.isEmpty() || !reachable) {
                String hint = wan.isEmpty()
                        ? "无法连接到电脑局域网地址。若校园网隔离设备或手机使用 4G/5G，请在电脑端先开启「外网公网 HTTPS 隧道」后重扫。"
                        : "无法连接到电脑（局域网与外网隧道均超时）。请在电脑端点击「重建隧道」刷新二维码后重试。";
                listener.onState("error", hint, null);
                return;
            }

            listener.onState("requesting", "正在上报设备硬件信息与 Keystore 公钥…", null);
            String signMsg = "PAIR\n" + code + "\n" + identity.getAndroidId();
            String sig = identity.signBase64(signMsg.getBytes(StandardCharsets.UTF_8));

            JSONObject bodyObj = new JSONObject();
            bodyObj.put("pair_code", code);
            bodyObj.put("public_key_pem", identity.getPublicKeyPem());
            bodyObj.put("signature", sig);
            bodyObj.put("device", identity.toDeviceInfoJson());

            HttpResult res = rawRequest(base, "POST", "api/pair/request",
                    bodyObj.toString().getBytes(StandardCharsets.UTF_8), null, 15000);
            if (res.error != null) {
                listener.onState("error", "连接失败：" + res.error, null);
                return;
            }
            JSONObject resp = new JSONObject(res.bodyText());
            if (res.code != 200 && res.code != 202) {
                listener.onState("error", resp.optString("error", "配对请求被拒绝 (HTTP " + res.code + ")"), null);
                return;
            }

            String st = resp.optString("status", "");
            if ("approved".equals(st)) {
                activeBaseUrl = base;
                activeMode = mode;
                lastProbeMs = System.currentTimeMillis();
                saveHost(pc, lan, wan, resp.optString("device_name", identity.getDefaultDeviceName()), true);
                listener.onState("approved", "已识别为已信任设备，正在同步对话…", resp);
                return;
            }

            String reqId = resp.optString("req_id", "");
            if (reqId.isEmpty()) {
                listener.onState("error", "电脑端未返回有效配对会话", null);
                return;
            }

            listener.onState("pending", "请在电脑端弹窗中核对指纹并点击「允许信任」…", resp);
            long deadline = System.currentTimeMillis() + 175_000L;
            while (System.currentTimeMillis() < deadline) {
                Thread.sleep(1000);
                HttpResult poll = rawRequest(base, "GET", "api/pair/status?req_id=" + URLEncoder.encode(reqId, "UTF-8"),
                        null, null, 8000);
                if (poll.error != null) continue;
                JSONObject pr = new JSONObject(poll.bodyText());
                String pst = pr.optString("status", "");
                if ("approved".equals(pst)) {
                    activeBaseUrl = base;
                    activeMode = mode;
                    lastProbeMs = System.currentTimeMillis();
                    saveHost(pc, lan, wan, pr.optString("device_name", identity.getDefaultDeviceName()), true);
                    listener.onState("approved", "电脑端已信任本设备！", pr);
                    return;
                } else if ("rejected".equals(pst)) {
                    listener.onState("rejected", "电脑端拒绝了本次配对请求。", pr);
                    return;
                } else if ("expired".equals(pst)) {
                    listener.onState("error", "配对请求已超时，请重新扫码。", pr);
                    return;
                }
            }
            listener.onState("error", "等待电脑端确认超时，请重新扫码。", null);
        } catch (Exception e) {
            listener.onState("error", "配对异常：" + e.getMessage(), null);
        }
    }

    public HttpResult signedRequest(String method, String routeWithQuery, byte[] body,
                                    Map<String, String> extraHeaders, int timeoutMs) {
        return signedRequest(method, routeWithQuery, body, extraHeaders, timeoutMs, false);
    }

    public HttpResult signedRequest(String method, String routeWithQuery, byte[] body,
                                    Map<String, String> extraHeaders, int timeoutMs, boolean allowPostRetry) {
        String base = resolveBaseUrl(false);
        if (base.isEmpty()) {
            return new HttpResult(0, null, "", isPaired() ? "电脑地址不可达，请检查网络或重扫电脑端当前二维码" : "尚未配对电脑");
        }
        boolean isWan = base.startsWith("https://");
        int effTimeout = ("GET".equalsIgnoreCase(method) && !routeWithQuery.startsWith("api/files"))
                ? Math.min(timeoutMs, isWan ? 18000 : 10000) : timeoutMs;
        HttpResult first = doSigned(base, method, routeWithQuery, body, extraHeaders, effTimeout, false);
        boolean transientFail = first.code == 0 || (first.code >= 502 && first.code <= 504);
        if (transientFail) {
            boolean canRetrySameBase = "GET".equalsIgnoreCase(method) || allowPostRetry;
            // If SSE is currently healthy, retry once on a fresh socket without wiping activeBaseUrl via probe
            if (sseConnected && canRetrySameBase) {
                if (first.code >= 502) {
                    try { Thread.sleep(250); } catch (InterruptedException ignored) {}
                }
                HttpResult second = doSigned(base, method, routeWithQuery, body, extraHeaders, effTimeout, true);
                if (second.code > 0 && second.code < 502) {
                    return second;
                }
                first = second;
            }
            // Re-probe in parallel (e.g. Wi-Fi <-> 5G switch, stale keep-alive socket, or tunnel hiccup)
            lastProbeMs = 0L;
            String retryBase = resolveBaseUrl(true);
            if (!retryBase.isEmpty() && (!retryBase.equals(base) || canRetrySameBase)) {
                if (first.code >= 502) {
                    try { Thread.sleep(300); } catch (InterruptedException ignored) {}
                }
                int retryTimeout = ("GET".equalsIgnoreCase(method) && !routeWithQuery.startsWith("api/files"))
                        ? Math.min(timeoutMs, retryBase.startsWith("https://") ? 18000 : 10000) : timeoutMs;
                return doSigned(retryBase, method, routeWithQuery, body, extraHeaders, retryTimeout, true);
            }
        } else if (first.code == 401 && !isTrulyRevoked(first.code, first.bodyText())) {
            // Transient auth hiccup (e.g. OkHttp retry nonce replay / clock jitter) -> re-sign fresh once!
            return doSigned(base, method, routeWithQuery, body, extraHeaders, effTimeout, true);
        }
        return first;
    }

    private interface WriteProgressHook {
        void onChunkBytesWritten(int deltaBytes);
    }

    private HttpResult doSigned(String baseUrl, String method, String routeWithQuery, byte[] body,
                                Map<String, String> extraHeaders, int timeoutMs, boolean forceClose) {
        return doSigned(baseUrl, method, routeWithQuery, body, extraHeaders, timeoutMs, forceClose, null, null);
    }

    private HttpResult doSigned(String baseUrl, String method, String routeWithQuery, byte[] body,
                                Map<String, String> extraHeaders, int timeoutMs, boolean forceClose,
                                UploadHandle handle, WriteProgressHook writeHook) {
        String routeOnly = routeWithQuery;
        int qIdx = routeWithQuery.indexOf('?');
        if (qIdx >= 0) {
            routeOnly = routeWithQuery.substring(0, qIdx);
        }
        while (routeOnly.startsWith("/")) routeOnly = routeOnly.substring(1);
        while (routeOnly.endsWith("/")) routeOnly = routeOnly.substring(0, routeOnly.length() - 1);

        byte[] payload = body != null ? body : new byte[0];
        String ts = String.valueOf(System.currentTimeMillis() / 1000L);
        String nonce = randomNonce();
        String bodyHash = DeviceIdentity.sha256Hex(payload);
        String canonical = method.toUpperCase() + "\n" + routeOnly + "\n" + ts + "\n" + nonce + "\n" + bodyHash;
        String sig = identity.signBase64(canonical.getBytes(StandardCharsets.UTF_8));

        Map<String, String> hdrs = new HashMap<>();
        if (extraHeaders != null) hdrs.putAll(extraHeaders);
        hdrs.put("X-Device-Id", identity.getDeviceId());
        hdrs.put("X-Timestamp", ts);
        hdrs.put("X-Nonce", nonce);
        hdrs.put("X-Signature", sig);
        hdrs.put("Accept-Encoding", "gzip");
        hdrs.put("X-Pinggy-No-Screen", "1");
        if (forceClose || System.currentTimeMillis() < freshSocketUntilMs) {
            hdrs.put("Connection", "close");
        }
        return rawRequest(baseUrl, method, routeWithQuery, body, hdrs, timeoutMs, handle, writeHook);
    }

    private HttpResult rawRequest(String baseUrl, String method, String routeWithQuery, byte[] body,
                                  Map<String, String> headers, int timeoutMs) {
        return rawRequest(baseUrl, method, routeWithQuery, body, headers, timeoutMs, null, null);
    }

    private HttpResult rawRequest(String baseUrl, String method, String routeWithQuery, byte[] body,
                                  Map<String, String> headers, int timeoutMs,
                                  UploadHandle handle, WriteProgressHook writeHook) {
        HttpURLConnection conn = null;
        try {
            if (handle != null && handle.cancelled.get()) {
                return new HttpResult(0, null, "", "已取消上传");
            }
            String cleanRoute = routeWithQuery.startsWith("/") ? routeWithQuery.substring(1) : routeWithQuery;
            URL url = new URL(baseUrl + "/" + cleanRoute);
            conn = openConnection(url);
            if (handle != null) {
                handle.activeConn.set(conn);
                if (handle.cancelled.get()) {
                    conn.disconnect();
                    return new HttpResult(0, null, "", "已取消上传");
                }
            }
            conn.setRequestMethod(method);
            int maxConn = baseUrl.startsWith("https://") ? 15000 : 4000;
            conn.setConnectTimeout(Math.min(timeoutMs, maxConn));
            conn.setReadTimeout(timeoutMs);
            conn.setDoInput(true);
            if (headers != null) {
                for (Map.Entry<String, String> e : headers.entrySet()) {
                    conn.setRequestProperty(e.getKey(), e.getValue());
                }
            }
            if ("POST".equalsIgnoreCase(method)) {
                conn.setDoOutput(true);
                byte[] outBytes = body != null ? body : new byte[0];
                if (headers == null || !headers.containsKey("Content-Type")) {
                    conn.setRequestProperty("Content-Type", "application/json; charset=utf-8");
                }
                conn.setFixedLengthStreamingMode(outBytes.length);
                try (OutputStream os = conn.getOutputStream()) {
                    if (writeHook != null || handle != null) {
                        int off = 0;
                        int step = 16384;
                        while (off < outBytes.length) {
                            if (handle != null && handle.cancelled.get()) {
                                throw new Exception("已取消上传");
                            }
                            int len = Math.min(step, outBytes.length - off);
                            os.write(outBytes, off, len);
                            off += len;
                            if (writeHook != null) writeHook.onChunkBytesWritten(len);
                        }
                        os.flush();
                    } else {
                        os.write(outBytes);
                    }
                }
            }
            int code = conn.getResponseCode();
            String ctype = conn.getContentType() != null ? conn.getContentType() : "";
            String enc = conn.getContentEncoding();
            InputStream rawIs = (code >= 200 && code < 400) ? conn.getInputStream() : conn.getErrorStream();
            ByteArrayOutputStream bos = new ByteArrayOutputStream();
            if (rawIs != null) {
                InputStream is = (enc != null && enc.toLowerCase().contains("gzip"))
                        ? new GZIPInputStream(rawIs) : rawIs;
                byte[] buf = new byte[16384];
                int n;
                while ((n = is.read(buf)) != -1) {
                    if (handle != null && handle.cancelled.get()) {
                        throw new Exception("已取消上传");
                    }
                    bos.write(buf, 0, n);
                }
                is.close();
            }
            return new HttpResult(code, bos.toByteArray(), ctype, null);
        } catch (Exception e) {
            return new HttpResult(0, null, "", e.getMessage() != null ? e.getMessage() : e.getClass().getSimpleName());
        } finally {
            if (handle != null) {
                handle.activeConn.compareAndSet(conn, null);
            }
            if (conn != null) conn.disconnect();
        }
    }

    /**
     * Streams a local Android content Uri to the PC in resumable/retryable chunks (zero full-file RAM buffer),
     * reporting smooth byte progress & speed and supporting instant mid-transfer cancellation.
     */
    public HttpResult uploadFileChunked(Uri uri, String displayName, long knownSize, String convId,
                                        UploadHandle handle, UploadProgress progress) {
        prepareFreshSockets();
        String encConv;
        try {
            encConv = URLEncoder.encode(convId == null ? "" : convId, "UTF-8");
        } catch (Exception e) {
            encConv = convId == null ? "" : convId;
        }
        String initRoute = "api/conversations/" + encConv + "/upload/init";
        String chunkRouteBase = "api/conversations/" + encConv + "/upload/chunk";
        String finishRoute = "api/conversations/" + encConv + "/upload/finish";

        if (progress != null) progress.onProgress(0, knownSize, 0, "start", "正在连接电脑…");

        String base = resolveBaseUrl(activeBaseUrl.isEmpty());
        if (base.isEmpty()) {
            return new HttpResult(0, null, "", isPaired() ? "电脑地址不可达，请检查网络或重扫电脑端当前二维码" : "尚未配对电脑");
        }

        // Fast path: direct domestic UDP P2P upload when connected over WAN!
        if (!"lan".equals(activeMode) && p2p.isConnected() && knownSize > 0L && knownSize <= 100L * 1024L * 1024L) {
            if (progress != null) progress.onProgress(0, knownSize, 0, "start", "P2P 直连上传中…");
            try (InputStream p2pIn = ctx.getContentResolver().openInputStream(uri)) {
                if (p2pIn != null) {
                    P2pClient.UploadOutcome upRes = p2p.uploadFromStream(
                            p2pIn,
                            displayName,
                            knownSize,
                            convId,
                            (done, total, bps) -> {
                                if (progress != null) {
                                    progress.onProgress(done, Math.max(knownSize, total), bps, "progress", "P2P 直连");
                                }
                            },
                            handle.cancelled
                    );
                    if (handle.cancelled.get()) {
                        return new HttpResult(0, null, "", "CANCELLED");
                    }
                    if (upRes.transportOk) {
                        byte[] rb = upRes.bodyJson.getBytes(StandardCharsets.UTF_8);
                        if (upRes.ok) {
                            return new HttpResult(200, rb, "application/json; charset=utf-8", null);
                        }
                        return new HttpResult(upRes.code > 0 ? upRes.code : 400, rb, "application/json; charset=utf-8", upRes.error);
                    }
                }
            } catch (Exception ignored) {
                if (handle.cancelled.get()) {
                    return new HttpResult(0, null, "", "CANCELLED");
                }
            }
            // Fall through seamlessly to chunked HTTPS upload if P2P dropped mid-way
            if (progress != null) progress.onProgress(0, knownSize, 0, "progress", "已切换公网通道继续上传…");
        }

        // 1. Init chunked upload session on PC
        String serverUploadId = "";
        int serverChunkSize = 512 * 1024;
        try {
            JSONObject initReq = new JSONObject();
            initReq.put("name", displayName);
            initReq.put("size", Math.max(0L, knownSize));
            byte[] initBody = initReq.toString().getBytes(StandardCharsets.UTF_8);
            HttpResult initRes = signedRequest("POST", initRoute, initBody, null, 20000, true);
            if (handle.cancelled.get()) {
                return new HttpResult(0, null, "", "CANCELLED");
            }
            if (initRes.code != 200) {
                String msg = parseErrorMessage(initRes, "初始化上传失败");
                return new HttpResult(initRes.code, initRes.body, initRes.contentType, msg);
            }
            JSONObject initJson = new JSONObject(initRes.bodyText());
            if (!initJson.optBoolean("ok", false)) {
                return new HttpResult(400, initRes.body, initRes.contentType, initJson.optString("error", "初始化上传失败"));
            }
            serverUploadId = initJson.optString("upload_id", "");
            serverChunkSize = initJson.optInt("chunk_size", 512 * 1024);
            handle.serverUploadId = serverUploadId;
        } catch (Exception e) {
            return new HttpResult(0, null, "", "初始化上传异常：" + e.getMessage());
        }

        if (serverUploadId.isEmpty()) {
            return new HttpResult(400, null, "", "电脑端未返回有效上传会话");
        }

        int chunkSize = "lan".equals(activeMode)
                ? Math.max(512 * 1024, Math.min(1024 * 1024, serverChunkSize * 2))
                : Math.max(256 * 1024, Math.min(512 * 1024, serverChunkSize));

        // 2. Stream file chunks from ContentResolver with per-chunk retry & SHA-256 integrity
        long totalRead = 0L;
        final long startMs = System.currentTimeMillis();
        final long[] lastEmitMs = {0L};
        try (InputStream is = ctx.getContentResolver().openInputStream(uri)) {
            if (is == null) {
                sendCancelUploadBestEffort(convId, serverUploadId);
                return new HttpResult(0, null, "", "无法读取所选文件");
            }
            MessageDigest fullHash = MessageDigest.getInstance("SHA-256");
            byte[] chunkBuf = new byte[chunkSize];
            while (true) {
                if (handle.cancelled.get()) {
                    sendCancelUploadBestEffort(convId, serverUploadId);
                    return new HttpResult(0, null, "", "CANCELLED");
                }
                int filled = readFully(is, chunkBuf);
                if (filled <= 0) break;
                if (totalRead + filled > 100L * 1024L * 1024L) {
                    sendCancelUploadBestEffort(convId, serverUploadId);
                    return new HttpResult(400, null, "", "单个附件不能超过 100 MB");
                }

                byte[] slice = (filled == chunkBuf.length) ? chunkBuf : Arrays.copyOf(chunkBuf, filled);
                fullHash.update(slice);
                final long chunkOffset = totalRead;

                Map<String, String> hdrs = new HashMap<>();
                hdrs.put("Content-Type", "application/octet-stream");
                hdrs.put("X-Upload-Id", serverUploadId);
                hdrs.put("X-Upload-Offset", String.valueOf(chunkOffset));
                String cRoute = chunkRouteBase
                        + "?upload_id=" + URLEncoder.encode(serverUploadId, "UTF-8")
                        + "&offset=" + chunkOffset;

                HttpResult chunkRes = null;
                for (int attempt = 0; attempt < 3; attempt++) {
                    if (handle.cancelled.get()) {
                        sendCancelUploadBestEffort(convId, serverUploadId);
                        return new HttpResult(0, null, "", "CANCELLED");
                    }
                    String curBase = (attempt == 0) ? resolveBaseUrl(false) : resolveBaseUrl(true);
                    if (curBase.isEmpty()) {
                        chunkRes = new HttpResult(0, null, "", "网络连接已断开");
                        break;
                    }
                    final long[] inChunkSent = {0L};
                    WriteProgressHook hook = delta -> {
                        inChunkSent[0] += delta;
                        if (progress != null) {
                            long now = System.currentTimeMillis();
                            if (now - lastEmitMs[0] >= 120L) {
                                lastEmitMs[0] = now;
                                long curSent = chunkOffset + inChunkSent[0];
                                long elapsedMs = Math.max(1L, now - startMs);
                                long bps = (curSent * 1000L) / elapsedMs;
                                progress.onProgress(curSent, Math.max(knownSize, curSent), bps, "progress", "");
                            }
                        }
                    };
                    chunkRes = doSigned(curBase, "POST", cRoute, slice, hdrs, 35000, attempt > 0, handle, hook);
                    if (handle.cancelled.get()) {
                        sendCancelUploadBestEffort(convId, serverUploadId);
                        return new HttpResult(0, null, "", "CANCELLED");
                    }
                    if (chunkRes.code == 200) {
                        break;
                    }
                    if (chunkRes.code == 401 && isTrulyRevoked(chunkRes.code, chunkRes.bodyText())) {
                        sendCancelUploadBestEffort(convId, serverUploadId);
                        return chunkRes;
                    }
                    if (chunkRes.code >= 400 && chunkRes.code < 500 && chunkRes.code != 401) {
                        // Server rejected chunk explicitly (not transient network issue)
                        break;
                    }
                    lastProbeMs = 0L;
                    if (progress != null && attempt < 2) {
                        progress.onProgress(chunkOffset, Math.max(knownSize, chunkOffset), 0, "progress",
                                "网络波动，正在重试第 " + (attempt + 2) + " 次…");
                    }
                    try { Thread.sleep(450L * (attempt + 1)); } catch (InterruptedException ignored) {}
                }

                if (chunkRes == null || chunkRes.code != 200) {
                    sendCancelUploadBestEffort(convId, serverUploadId);
                    String err = parseErrorMessage(chunkRes, "分片上传失败");
                    return new HttpResult(chunkRes != null ? chunkRes.code : 0,
                            chunkRes != null ? chunkRes.body : null, "", err);
                }

                totalRead += filled;
                if (progress != null) {
                    long now = System.currentTimeMillis();
                    lastEmitMs[0] = now;
                    long elapsedMs = Math.max(1L, now - startMs);
                    long bps = (totalRead * 1000L) / elapsedMs;
                    progress.onProgress(totalRead, Math.max(knownSize, totalRead), bps, "progress", "");
                }
            }

            if (totalRead <= 0) {
                sendCancelUploadBestEffort(convId, serverUploadId);
                return new HttpResult(400, null, "", "所选文件为空");
            }

            if (handle.cancelled.get()) {
                sendCancelUploadBestEffort(convId, serverUploadId);
                return new HttpResult(0, null, "", "CANCELLED");
            }

            // 3. Finish & verify SHA-256 on PC
            if (progress != null) {
                progress.onProgress(totalRead, totalRead, 0, "finishing", "正在校验文件完整性…");
            }
            byte[] digestBytes = fullHash.digest();
            StringBuilder hex = new StringBuilder(digestBytes.length * 2);
            for (byte b : digestBytes) hex.append(String.format("%02x", b & 0xFF));

            JSONObject finReq = new JSONObject();
            finReq.put("upload_id", serverUploadId);
            finReq.put("sha256", hex.toString());
            HttpResult finRes = signedRequest("POST", finishRoute,
                    finReq.toString().getBytes(StandardCharsets.UTF_8), null, 30000, true);
            if (finRes.code != 200) {
                String err = parseErrorMessage(finRes, "上传校验失败");
                return new HttpResult(finRes.code, finRes.body, finRes.contentType, err);
            }
            return finRes;
        } catch (Exception e) {
            sendCancelUploadBestEffort(convId, serverUploadId);
            if (handle.cancelled.get()) {
                return new HttpResult(0, null, "", "CANCELLED");
            }
            return new HttpResult(0, null, "", e.getMessage() != null ? e.getMessage() : "上传异常");
        }
    }

    public void sendCancelUploadBestEffort(String convId, String serverUploadId) {
        if (convId == null || convId.isEmpty() || serverUploadId == null || serverUploadId.isEmpty()) return;
        Thread t = new Thread(() -> {
            try {
                String route = "api/conversations/" + URLEncoder.encode(convId, "UTF-8") + "/upload/cancel";
                JSONObject obj = new JSONObject();
                obj.put("upload_id", serverUploadId);
                signedRequest("POST", route, obj.toString().getBytes(StandardCharsets.UTF_8), null, 6000, false);
            } catch (Exception ignored) {
            }
        }, "upload-cancel-notify");
        t.setDaemon(true);
        t.start();
    }

    private static int readFully(InputStream is, byte[] buf) throws Exception {
        int off = 0;
        while (off < buf.length) {
            int n = is.read(buf, off, buf.length - off);
            if (n < 0) break;
            off += n;
        }
        return off;
    }

    private static String parseErrorMessage(HttpResult res, String fallback) {
        if (res == null) return fallback;
        if (res.error != null && !res.error.isEmpty()) return res.error;
        try {
            JSONObject obj = new JSONObject(res.bodyText());
            String err = obj.optString("error", "");
            if (!err.isEmpty()) return err;
        } catch (Exception ignored) {
        }
        return res.code > 0 ? (fallback + " (HTTP " + res.code + ")") : fallback;
    }

    public String fetchImageDataUri(String remotePath, String convId) {
        try {
            String cleaned = cleanRemotePath(remotePath);
            String q = "api/files?path=" + URLEncoder.encode(cleaned, "UTF-8")
                    + "&conv_id=" + URLEncoder.encode(convId == null ? "" : convId, "UTF-8")
                    + ("__host__".equals(convId) ? "&scope=host" : "");
            HttpResult r = signedRequest("GET", q, null, null, 25000);
            if (r.code == 200 && r.body != null && r.body.length > 0) {
                String mime = (r.contentType != null && r.contentType.startsWith("image/"))
                        ? r.contentType.split(";")[0].trim() : "image/png";
                return "data:" + mime + ";base64," + Base64.encodeToString(r.body, Base64.NO_WRAP);
            }
        } catch (Exception ignored) {
        }
        return "";
    }

    public static final class ImageFetchResult {
        public final String url;
        public final int code;
        public final String error;

        public ImageFetchResult(String url, int code, String error) {
            this.url = url != null ? url : "";
            this.code = code;
            this.error = error != null ? error : "";
        }
    }

    /**
     * Fetches an image (fast compressed thumbnail for chat bubbles OR full uncompressed original
     * for Lightbox HD) using persistent disk cache first, P2P UDP direct tunnel when on WAN,
     * and automatic retry/fallback on HTTPS.
     */
    public ImageFetchResult fetchImageToCacheEx(LocalCache cache, String remotePath, String convId,
                                                boolean thumb, boolean forceRefresh) {
        return fetchImageToCacheEx(cache, remotePath, convId, thumb, forceRefresh, null);
    }

    public ImageFetchResult fetchImageToCacheEx(LocalCache cache, String remotePath, String convId,
                                                boolean thumb, boolean forceRefresh,
                                                P2pClient.TransferProgress progress) {
        String cleaned = cleanRemotePath(remotePath);
        if (cleaned.isEmpty()) return new ImageFetchResult("", 400, "图片路径为空");
        if (cache != null && !forceRefresh) {
            String hit = thumb
                    ? cache.getCachedImageUrl(convId, cleaned)
                    : cache.getCachedFullImageUrl(convId, cleaned);
            if (!hit.isEmpty()) return new ImageFetchResult(hit, 200, "");
        }

        // Fast path: direct AES-GCM UDP P2P stream straight to disk cache (zero OOM even for 30 MB PNG!)
        if (cache != null && !"lan".equals(activeMode) && p2p.isConnected()) {
            File tmpFile = cache.createTempImageFile();
            try {
                P2pClient.DownloadOutcome p2pRes;
                try (FileOutputStream fos = new FileOutputStream(tmpFile)) {
                    p2pRes = p2p.downloadToStream(cleaned, convId, thumb, 960, fos, progress, null);
                }
                if (p2pRes.transportOk) {
                    if (p2pRes.fileOk && tmpFile.length() > 0) {
                        String url = cache.commitImageTempFile(convId, cleaned, thumb, p2pRes.mime, tmpFile);
                        if (!url.isEmpty()) {
                            return new ImageFetchResult(forceRefresh ? (url + "?t=" + System.currentTimeMillis()) : url, 200, "");
                        }
                    } else {
                        try { tmpFile.delete(); } catch (Exception ignored) {}
                        if (p2pRes.code == 404) {
                            return new ImageFetchResult("", 404, "原图不存在或已被移动");
                        }
                        return new ImageFetchResult("", p2pRes.code, p2pRes.error.isEmpty() ? "加载失败" : p2pRes.error);
                    }
                }
            } catch (Exception ignored) {
            } finally {
                if (tmpFile.exists()) {
                    try { tmpFile.delete(); } catch (Exception ignored) {}
                }
            }
        }

        int lastCode = 0;
        String lastErr = "网络超时";
        int readTimeout = thumb ? 25000 : 50000;
        for (int attempt = 0; attempt < 2; attempt++) {
            try {
                String q = "api/files?path=" + URLEncoder.encode(cleaned, "UTF-8")
                        + "&conv_id=" + URLEncoder.encode(convId == null ? "" : convId, "UTF-8")
                        + ("__host__".equals(convId) ? "&scope=host" : "")
                        + (thumb ? "&thumb=1&w=960" : "");
                Map<String, String> hdrs = new HashMap<>();
                hdrs.put("Accept-Encoding", "identity");
                if (attempt > 0) hdrs.put("Connection", "close");
                HttpResult r = signedRequest("GET", q, null, hdrs, readTimeout);
                lastCode = r.code;
                if (r.code == 200 && r.body != null && r.body.length > 0) {
                    String mime = (r.contentType != null && r.contentType.startsWith("image/"))
                            ? r.contentType.split(";")[0].trim() : "image/png";
                    if (cache != null) {
                        String url = cache.saveImageBytes(convId, cleaned, thumb, mime, r.body);
                        if (!url.isEmpty()) {
                            return new ImageFetchResult(forceRefresh ? (url + "?t=" + System.currentTimeMillis()) : url, 200, "");
                        }
                    }
                    String dataUri = "data:" + mime + ";base64," + Base64.encodeToString(r.body, Base64.NO_WRAP);
                    return new ImageFetchResult(dataUri, 200, "");
                }
                if (r.code == 404) {
                    return new ImageFetchResult("", 404, "原图不存在或已被移动");
                }
                if (r.code == 401 && isTrulyRevoked(r.code, r.bodyText())) {
                    return new ImageFetchResult("", 401, "设备权限已失效");
                }
                lastErr = (r.error != null && !r.error.isEmpty()) ? r.error : ("HTTP " + r.code);
            } catch (Exception e) {
                lastErr = e.getMessage() != null ? e.getMessage() : "加载异常";
            }
            if (attempt == 0) {
                try { Thread.sleep(500); } catch (InterruptedException ignored) { break; }
            }
        }
        return new ImageFetchResult("", lastCode, lastErr);
    }

    public String fetchImageToCache(LocalCache cache, String remotePath, String convId, boolean forceRefresh) {
        return fetchImageToCacheEx(cache, remotePath, convId, false, forceRefresh).url;
    }

    public DownloadResult downloadFile(String remotePath, String convId, boolean saveToGallery,
                                       DownloadProgress progress) throws Exception {
        return downloadFile(remotePath, convId, saveToGallery, progress, null);
    }

    public DownloadResult downloadFile(String remotePath, String convId, boolean saveToGallery,
                                       DownloadProgress progress, LocalCache cache) throws Exception {
        String cleaned = cleanRemotePath(remotePath);
        if (cleaned.isEmpty()) throw new Exception("文件路径为空");
        String q = "api/files?path=" + URLEncoder.encode(cleaned, "UTF-8")
                + "&conv_id=" + URLEncoder.encode(convId == null ? "" : convId, "UTF-8")
                + ("__host__".equals(convId) ? "&scope=host" : "");

        String norm = cleaned.replace('\\', '/');
        String fname = norm.contains("/") ? norm.substring(norm.lastIndexOf('/') + 1) : norm;
        if (fname.trim().isEmpty()) fname = "download_" + System.currentTimeMillis();

        // Fast path: if saving/sharing an image already cached locally, export straight from disk (<20ms, works offline!)
        if (saveToGallery && cache != null) {
            File cached = cache.findCachedImageFile(convId, cleaned);
            if (cached != null && cached.isFile() && cached.length() > 0) {
                String mime = LocalCache.mimeFromFileName(cached.getName());
                long total = cached.length();
                Uri createdUri = null;
                File createdFile = null;
                try {
                    OutputStream os;
                    String displayPath;
                    if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
                        ContentResolver cr = ctx.getContentResolver();
                        ContentValues cv = new ContentValues();
                        cv.put(MediaStore.Images.Media.DISPLAY_NAME, fname);
                        cv.put(MediaStore.Images.Media.MIME_TYPE, mime);
                        cv.put(MediaStore.Images.Media.RELATIVE_PATH, Environment.DIRECTORY_PICTURES + "/AI员工群");
                        cv.put(MediaStore.Images.Media.IS_PENDING, 1);
                        createdUri = cr.insert(MediaStore.Images.Media.EXTERNAL_CONTENT_URI, cv);
                        displayPath = "相册/AI员工群/" + fname;
                        if (createdUri == null) throw new Exception("无法创建本地保存文件");
                        os = cr.openOutputStream(createdUri);
                        if (os == null) throw new Exception("无法写入保存目录");
                    } else {
                        File dir = new File(Environment.getExternalStoragePublicDirectory(Environment.DIRECTORY_PICTURES), "AI员工群");
                        if (!dir.exists()) dir.mkdirs();
                        createdFile = new File(dir, fname);
                        createdUri = Uri.fromFile(createdFile);
                        os = new FileOutputStream(createdFile);
                        displayPath = createdFile.getAbsolutePath();
                    }
                    try (InputStream in = new FileInputStream(cached); OutputStream out = os) {
                        byte[] buf = new byte[65536];
                        int n;
                        while ((n = in.read(buf)) != -1) {
                            out.write(buf, 0, n);
                        }
                        out.flush();
                    }
                    if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q && createdUri != null) {
                        ContentValues doneCv = new ContentValues();
                        doneCv.put(MediaStore.MediaColumns.IS_PENDING, 0);
                        ctx.getContentResolver().update(createdUri, doneCv, null, null);
                    }
                    if (progress != null) progress.onProgress(total, total, "保存");
                    return new DownloadResult(createdUri, displayPath, fname, mime, total);
                } catch (Exception ignored) {
                    if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q && createdUri != null) {
                        try { ctx.getContentResolver().delete(createdUri, null, null); } catch (Exception ignored2) {}
                    } else if (createdFile != null && createdFile.exists()) {
                        try { createdFile.delete(); } catch (Exception ignored2) {}
                    }
                    // Fall through to network download on any unexpected local copy error
                }
            }
        }

        String base = resolveBaseUrl(false);
        if (base.isEmpty()) throw new Exception(isPaired() ? "电脑地址不可达，请检查网络或重扫电脑端当前二维码" : "尚未配对电脑");

        File tmpDl = File.createTempFile("transfer_", ".part", ctx.getCacheDir());
        try {
            // Re-evaluate the transport while HTTP is streaming. Try UDP once per file.
            if ("wan".equals(activeMode) && sseRunning.get()) ensureP2pIfWan(false);
            String mime = isP2pActive() ? null : fetchFileHttp(base, q, tmpDl, progress, true);
            if (mime == null) {
                File direct = tmpDl.length() == 0 ? tmpDl :
                        File.createTempFile("direct_", ".part", ctx.getCacheDir());
                try {
                    P2pClient.DownloadOutcome result;
                    try (FileOutputStream fos = new FileOutputStream(direct)) {
                        result = p2p.downloadToStream(cleaned, convId, false, 0, fos,
                                (done, total, bps) -> {
                                    if (progress != null) progress.onProgress(done, total, "P2P");
                                }, null);
                    }
                    if (result.transportOk) {
                        if (!result.fileOk) throw new Exception(result.error.isEmpty()
                                ? "下载失败 (HTTP " + result.code + ")" : result.error);
                        mime = result.mime;
                    }
                    if (direct != tmpDl && (mime != null || direct.length() > tmpDl.length())) {
                        java.nio.file.Files.move(direct.toPath(), tmpDl.toPath(),
                                java.nio.file.StandardCopyOption.REPLACE_EXISTING);
                    }
                } finally {
                    if (direct != tmpDl) direct.delete();
                }
                if (mime == null) mime = fetchFileHttp(base, q, tmpDl, progress, false);
            }
            long total = tmpDl.length();
            boolean toPics = saveToGallery && mime.startsWith("image/");
            Uri createdUri = null;
            File createdFile = null;
            try {
                OutputStream os;
                String displayPath;
                if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
                    ContentResolver cr = ctx.getContentResolver();
                    ContentValues cv = new ContentValues();
                    if (toPics) {
                        cv.put(MediaStore.Images.Media.DISPLAY_NAME, fname);
                        cv.put(MediaStore.Images.Media.MIME_TYPE, mime);
                        cv.put(MediaStore.Images.Media.RELATIVE_PATH, Environment.DIRECTORY_PICTURES + "/AI员工群");
                        cv.put(MediaStore.Images.Media.IS_PENDING, 1);
                        createdUri = cr.insert(MediaStore.Images.Media.EXTERNAL_CONTENT_URI, cv);
                        displayPath = "相册/AI员工群/" + fname;
                    } else {
                        cv.put(MediaStore.Downloads.DISPLAY_NAME, fname);
                        cv.put(MediaStore.Downloads.MIME_TYPE, mime);
                        cv.put(MediaStore.Downloads.RELATIVE_PATH, Environment.DIRECTORY_DOWNLOADS + "/AI员工群");
                        cv.put(MediaStore.Downloads.IS_PENDING, 1);
                        createdUri = cr.insert(MediaStore.Downloads.EXTERNAL_CONTENT_URI, cv);
                        displayPath = "Download/AI员工群/" + fname;
                    }
                    if (createdUri == null) throw new Exception("无法创建本地保存文件");
                    os = cr.openOutputStream(createdUri);
                    if (os == null) throw new Exception("无法写入保存目录");
                } else {
                    String pubType = toPics ? Environment.DIRECTORY_PICTURES : Environment.DIRECTORY_DOWNLOADS;
                    File dir = new File(Environment.getExternalStoragePublicDirectory(pubType), "AI员工群");
                    if (!dir.exists()) dir.mkdirs();
                    createdFile = new File(dir, fname);
                    createdUri = Uri.fromFile(createdFile);
                    os = new FileOutputStream(createdFile);
                    displayPath = createdFile.getAbsolutePath();
                }
                try (InputStream in = new FileInputStream(tmpDl); OutputStream out = os) {
                    byte[] buf = new byte[65536];
                    int n;
                    while ((n = in.read(buf)) != -1) out.write(buf, 0, n);
                    out.flush();
                }
                if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q && createdUri != null) {
                    ContentValues doneCv = new ContentValues();
                    doneCv.put(MediaStore.MediaColumns.IS_PENDING, 0);
                    ctx.getContentResolver().update(createdUri, doneCv, null, null);
                }
                if (progress != null) progress.onProgress(total, total, "保存");
                return new DownloadResult(createdUri, displayPath, fname, mime, total);
            } catch (Exception saveErr) {
                if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q && createdUri != null) {
                    try { ctx.getContentResolver().delete(createdUri, null, null); } catch (Exception ignored) {}
                } else if (createdFile != null && createdFile.exists()) {
                    try { createdFile.delete(); } catch (Exception ignored) {}
                }
                throw saveErr;
            }
        } finally {
            tmpDl.delete();
        }
    }

    private static String prefixHash(File file) throws Exception {
        MessageDigest digest = MessageDigest.getInstance("SHA-256");
        try (InputStream in = new FileInputStream(file)) {
            byte[] buf = new byte[65536];
            int n;
            while ((n = in.read(buf)) != -1) digest.update(buf, 0, n);
        }
        StringBuilder hex = new StringBuilder(64);
        for (byte b : digest.digest()) hex.append(String.format("%02x", b & 255));
        return hex.toString();
    }

    private String fetchFileHttp(String base, String q, File tmpDl, DownloadProgress progress, boolean allowUpgrade) throws Exception {
        Exception lastErr = null;
        for (int attempt = 0; attempt < 2; attempt++) {
            HttpURLConnection conn = null;
            try {
                long offset = tmpDl.length();
                String hash = offset > 0 ? prefixHash(tmpDl) : "";
                String ts = String.valueOf(System.currentTimeMillis() / 1000L);
                String nonce = randomNonce();
                String bodyHash = DeviceIdentity.sha256Hex(new byte[0]);
                String canonical = "GET\napi/files\n" + ts + "\n" + nonce + "\n" + bodyHash;
                String sig = identity.signBase64(canonical.getBytes(StandardCharsets.UTF_8));

                URL url = new URL(base + "/" + q);
                conn = openConnection(url);
                conn.setRequestMethod("GET");
                conn.setConnectTimeout(5000);
                conn.setReadTimeout(20000);
                conn.setDoInput(true);
                conn.setRequestProperty("X-Device-Id", identity.getDeviceId());
                conn.setRequestProperty("X-Timestamp", ts);
                conn.setRequestProperty("X-Nonce", nonce);
                conn.setRequestProperty("X-Signature", sig);
                conn.setRequestProperty("Accept-Encoding", "identity");
                conn.setRequestProperty("X-Pinggy-No-Screen", "1");
                if (attempt > 0 || System.currentTimeMillis() < freshSocketUntilMs) {
                    conn.setRequestProperty("Connection", "close");
                }

                if (offset > 0) {
                    conn.setRequestProperty("Range", "bytes=" + offset + "-");
                    conn.setRequestProperty("X-Prefix-SHA256", hash);
                }
                int code = conn.getResponseCode();
                if (code == 401) {
                    String errBody = readSmallStream(conn.getErrorStream());
                    if (isTrulyRevoked(401, errBody)) {
                        throw new Exception("设备信任已被吊销 (HTTP 401)");
                    }
                    if (attempt == 0) continue;
                    throw new Exception("鉴权失败 (HTTP 401)");
                }
                if (code != 200 && code != 206) {
                    String errBody = readSmallStream(conn.getErrorStream());
                    String detail = "";
                    try {
                        detail = new JSONObject(errBody).optString("error", "");
                    } catch (Exception ignored) {
                    }
                    throw new Exception(detail.isEmpty() ? ("下载失败 (HTTP " + code + ")") : (detail + " (HTTP " + code + ")"));
                }

                if (conn.getContentEncoding() != null && !"identity".equalsIgnoreCase(conn.getContentEncoding()))
                    throw new java.io.IOException("下载编码与请求不符");
                long length = conn.getContentLengthLong();
                if (code == 206) {
                    long end = offset + length;
                    String expected = "bytes " + offset + "-" + (end - 1) + "/" + end;
                    if (offset <= 0 || length <= 0 || !expected.equals(conn.getHeaderField("Content-Range"))
                            || !hash.equals(conn.getHeaderField("X-Prefix-SHA256")))
                        throw new java.io.IOException("续传校验失败");
                } else {
                    offset = 0;
                }
                long total = length < 0 ? -1 : offset + length;
                String ctype = conn.getContentType();
                String mime = ctype == null ? "application/octet-stream" : ctype.split(";")[0].trim();
                boolean wan = base.startsWith("https://");
                long downloaded = offset;
                long lastCbMs = 0L;
                try (InputStream in = conn.getInputStream(); OutputStream out = new FileOutputStream(tmpDl, offset > 0)) {
                    byte[] buf = new byte[65536];
                    int n;
                    while ((n = in.read(buf)) != -1) {
                        out.write(buf, 0, n);
                        downloaded += n;
                        // Switch only early enough to justify fetching the prefix again.
                        if (allowUpgrade && wan && isP2pActive() && total - downloaded > 131072
                                && downloaded < total / 2) return null;
                        if (progress != null) {
                            long now = System.currentTimeMillis();
                            if (now - lastCbMs >= 160L) {
                                lastCbMs = now;
                                progress.onProgress(downloaded, total, wan ? "公网" : "局域网");
                            }
                        }
                    }
                    out.flush();
                }

                if (total >= 0 && downloaded != total)
                    throw new java.io.IOException("文件接收不完整");
                return mime;
            } catch (Exception e) {
                lastErr = e;
                // Only retry on network/IO failure (not HTTP 404 or explicit revocation)
                if (attempt == 0 && e.getMessage() != null && !e.getMessage().contains("HTTP 4")) {
                    lastProbeMs = 0L;
                    String retryBase = resolveBaseUrl(true);
                    if (!retryBase.isEmpty()) base = retryBase;
                    continue;
                }
                throw e;
            } finally {
                if (conn != null) conn.disconnect();
            }
        }
        throw lastErr != null ? lastErr : new Exception("下载失败");
    }

    private static String readSmallStream(InputStream is) {
        if (is == null) return "";
        try (InputStream in = is) {
            ByteArrayOutputStream bos = new ByteArrayOutputStream();
            byte[] buf = new byte[2048];
            int n;
            while ((n = in.read(buf)) != -1 && bos.size() < 8192) {
                bos.write(buf, 0, n);
            }
            return new String(bos.toByteArray(), StandardCharsets.UTF_8);
        } catch (Exception ignored) {
            return "";
        }
    }

    public void startSse(SseListener listener) {
        if (!prefs.getBoolean("paired", false)) return;
        activeSseListener = listener;
        stopSse();
        sseRunning.set(true);
        Thread t = new Thread(() -> sseLoop(listener), "aiteam-sse");
        t.setDaemon(true);
        sseThread = t;
        t.start();
    }

    /**
     * Request host-side Edge Neural TTS MP3 bytes for a single spoken sentence.
     * Returns null on network/server failure so the caller can fall back seamlessly to local TTS.
     */
    public byte[] fetchTtsAudio(String text, String voice, String rate) {
        if (!isPaired() || text == null || text.trim().isEmpty()) {
            return null;
        }
        try {
            JSONObject payload = new JSONObject();
            payload.put("text", text);
            if (voice != null && !voice.isEmpty()) {
                payload.put("voice", voice);
            }
            if (rate != null && !rate.isEmpty()) {
                payload.put("rate", rate);
            }
            byte[] body = payload.toString().getBytes(StandardCharsets.UTF_8);
            HttpResult res = signedRequest("POST", "api/tts", body, null, 9500, true);
            if (res != null && res.code == 200 && res.body != null && res.body.length > 256) {
                return res.body;
            }
        } catch (Exception ignored) {
        }
        return null;
    }

    /**
     * Native background fetch of conversation messages JSON used by VoiceSpeaker as a
     * screen-off fallback when SSE lags or disconnects behind remote WAN tunnels.
     */
    public JSONObject fetchMessagesJson(String convId) {
        if (!isPaired() || convId == null || convId.trim().isEmpty()) {
            return null;
        }
        try {
            String enc = URLEncoder.encode(convId.trim(), "UTF-8");
            HttpResult res = signedRequest("GET", "api/conversations/" + enc + "/messages", null, null, 12000, true);
            if (res != null && res.code == 200) {
                String txt = res.bodyText();
                if (txt != null && !txt.isEmpty()) {
                    return new JSONObject(txt);
                }
            }
        } catch (Exception ignored) {
        }
        return null;
    }

    /**
     * Ensure SSE stays alive when resuming from screen-off voice mode without tearing down
     * a healthy streaming connection mid-sentence.
     */
    public void ensureSseAlive() {
        if (!prefs.getBoolean("paired", false)) return;
        freshSocketUntilMs = System.currentTimeMillis() + 3000L;
        SseListener listener = activeSseListener;
        if (listener == null) return;
        if (!sseRunning.get() || sseThread == null || !sseThread.isAlive()) {
            startSse(listener);
        }
    }

    /**
     * Called on Activity.onStop(): cleanly closes the SSE socket so Android ROMs
     * do not leave a half-open zombie TCP socket in background.
     */
    public void onBackgrounded() {
        stopSse();
        p2p.disconnect();
    }

    /**
     * Called on Activity.onResume(): immediately restarts SSE on a fresh socket
     * and forces fresh HTTP connections briefly so returning from background takes <300ms.
     */
    public void wakeUpNow() {
        if (!prefs.getBoolean("paired", false)) return;
        p2p.resetCooldown();
        freshSocketUntilMs = System.currentTimeMillis() + 1800L;
        SseListener listener = activeSseListener;
        if (listener == null) return;
        if (!sseRunning.get() || sseThread == null || !sseThread.isAlive()) {
            startSse(listener);
            return;
        }
        wakeRequested.set(true);
        HttpURLConnection c = sseConn;
        sseConn = null;
        if (c != null) {
            Thread dt = new Thread(() -> {
                try { c.disconnect(); } catch (Exception ignored) {}
            }, "sse-close");
            dt.setDaemon(true);
            dt.start();
        }
        Thread t = sseThread;
        if (t != null && t.isAlive()) {
            t.interrupt();
        }
    }

    /**
     * Called from ConnectivityManager.NetworkCallback when Wi-Fi <-> cellular handoff happens:
     * breaks any half-open SSE socket immediately instead of waiting 35s for read timeout.
     */
    public void onNetworkChanged() {
        if (!prefs.getBoolean("paired", false)) return;
        networkChangePending = true;
        lastProbeMs = 0L;
        freshSocketUntilMs = System.currentTimeMillis() + 2500L;
        p2p.disconnect();
        p2p.resetCooldown();
        if (!sseRunning.get()) return;
        wakeRequested.set(true);
        HttpURLConnection c = sseConn;
        sseConn = null;
        if (c != null) {
            Thread dt = new Thread(() -> {
                try { c.disconnect(); } catch (Exception ignored) {}
            }, "sse-net-reset");
            dt.setDaemon(true);
            dt.start();
        }
        Thread t = sseThread;
        if (t != null && t.isAlive()) {
            t.interrupt();
        }
    }

    public void stopSse() {
        sseRunning.set(false);
        sseConnected = false;
        wakeRequested.set(false);
        p2p.disconnect();
        HttpURLConnection c = sseConn;
        sseConn = null;
        if (c != null) {
            Thread dt = new Thread(() -> {
                try { c.disconnect(); } catch (Exception ignored) {}
            }, "sse-stop");
            dt.setDaemon(true);
            dt.start();
        }
        Thread t = sseThread;
        sseThread = null;
        if (t != null) {
            t.interrupt();
        }
    }

    private void sseLoop(SseListener listener) {
        int backoffMs = 300;
        boolean needProbe = activeBaseUrl.isEmpty();
        boolean hadConnectedOnce = false;
        int silentFailures = 0;
        while (sseRunning.get()) {
            HttpURLConnection conn = null;
            try {
                if (networkChangePending) {
                    needProbe = true;
                    // Brief grace for newly activated Wi-Fi / 5G routes & DNS to settle
                    try { Thread.sleep(250); } catch (InterruptedException ignored) {}
                }
                String base = resolveBaseUrl(needProbe);
                needProbe = false;
                if (base.isEmpty()) {
                    sseConnected = false;
                    silentFailures++;
                    listener.onConnectionState(consecutiveProbeFailures >= 3 ? "offline" : "reconnecting", "");
                    try {
                        Thread.sleep(silentFailures <= 2 ? 700 : 1500);
                    } catch (InterruptedException ie) {
                        wakeRequested.set(false);
                        backoffMs = 300;
                        needProbe = true;
                    }
                    continue;
                }
                String ts = String.valueOf(System.currentTimeMillis() / 1000L);
                String nonce = randomNonce();
                String bodyHash = DeviceIdentity.sha256Hex(new byte[0]);
                String canonical = "GET\napi/stream\n" + ts + "\n" + nonce + "\n" + bodyHash;
                String sig = identity.signBase64(canonical.getBytes(StandardCharsets.UTF_8));

                URL url = new URL(base + "/api/stream");
                conn = openConnection(url);
                sseConn = conn;
                conn.setRequestMethod("GET");
                conn.setConnectTimeout(base.startsWith("http://") ? 4000 : 12000);
                conn.setReadTimeout(20000);
                conn.setRequestProperty("Accept", "text/event-stream");
                conn.setRequestProperty("Accept-Encoding", "identity");
                conn.setRequestProperty("Connection", "close");
                conn.setRequestProperty("X-Device-Id", identity.getDeviceId());
                conn.setRequestProperty("X-Timestamp", ts);
                conn.setRequestProperty("X-Nonce", nonce);
                conn.setRequestProperty("X-Signature", sig);
                conn.setRequestProperty("X-Pinggy-No-Screen", "1");

                int code = conn.getResponseCode();
                if (code == 401) {
                    String errBody = readSmallStream(conn.getErrorStream());
                    if (isTrulyRevoked(401, errBody)) {
                        sseConnected = false;
                        listener.onConnectionState("revoked", base);
                        listener.onEvent("device_revoked", "{\"error\":\"设备信任已失效\"}");
                        sseRunning.set(false);
                        break;
                    }
                    // Transient 401 (nonce replay / clock jitter / proxy) -> reconnect cleanly with fresh signature!
                    needProbe = false;
                    if (!hadConnectedOnce || silentFailures >= 1) {
                        listener.onConnectionState("reconnecting", base);
                    }
                    silentFailures++;
                    Thread.sleep(backoffMs);
                    backoffMs = Math.min(3000, backoffMs + 400);
                    continue;
                }
                if (code != 200) {
                    sseConnected = false;
                    silentFailures++;
                    needProbe = (silentFailures >= 2);
                    if (!hadConnectedOnce || silentFailures >= 2) {
                        listener.onConnectionState("reconnecting", base);
                    }
                    Thread.sleep(backoffMs);
                    backoffMs = Math.min(3000, backoffMs + 400);
                    continue;
                }

                sseConnected = true;
                hadConnectedOnce = true;
                silentFailures = 0;
                consecutiveProbeFailures = 0;
                networkChangePending = false;
                backoffMs = 300;
                ensureP2pIfWan(false);
                String effMode = getEffectiveMode();
                listener.onConnectionState(effMode.isEmpty() ? "connected" : effMode, base);

                BufferedReader br = new BufferedReader(new InputStreamReader(conn.getInputStream(), StandardCharsets.UTF_8));
                String curEvent = "update";
                StringBuilder curData = new StringBuilder();
                String line;
                while (sseRunning.get() && (line = br.readLine()) != null) {
                    // Includes the 8s SSE heartbeat. connectAsync enforces cooldown and single flight.
                    if (line.isEmpty() && sseRunning.get()) ensureP2pIfWan(false);
                    if (line.isEmpty()) {
                        if (curData.length() > 0) {
                            String ev = curEvent;
                            String dat = curData.toString();
                            curData.setLength(0);
                            curEvent = "update";
                            listener.onEvent(ev, dat);
                            if ("device_revoked".equals(ev)) {
                                sseRunning.set(false);
                                break;
                            }
                        }
                    } else if (line.startsWith("event:")) {
                        curEvent = line.substring(6).trim();
                    } else if (line.startsWith("data:")) {
                        if (curData.length() > 0) curData.append('\n');
                        curData.append(line.substring(5).trim());
                    }
                }
            } catch (Exception ignored) {
                silentFailures++;
            } finally {
                sseConnected = false;
                if (conn != null) {
                    try {
                        conn.disconnect();
                    } catch (Exception ignored) {
                    }
                }
                if (sseConn == conn) sseConn = null;
            }
            if (sseRunning.get()) {
                if (wakeRequested.getAndSet(false)) {
                    backoffMs = 300;
                    needProbe = networkChangePending;
                    continue;
                }
                // Silent 1st fast reconnect on same activeBaseUrl (avoids flashing "重连中" on proxy keepalive recycle!)
                if (hadConnectedOnce && silentFailures <= 1 && !activeBaseUrl.isEmpty() && !networkChangePending) {
                    silentFailures = Math.max(1, silentFailures);
                    needProbe = false;
                    try {
                        Thread.sleep(200);
                    } catch (InterruptedException ie) {
                        wakeRequested.set(false);
                        backoffMs = 300;
                        needProbe = networkChangePending;
                    }
                    continue;
                }
                needProbe = true;
                listener.onConnectionState(silentFailures >= 4 ? "offline" : "reconnecting", "");
                try {
                    Thread.sleep(backoffMs);
                } catch (InterruptedException ie) {
                    // Interrupted by wakeUpNow() or network change -> reconnect IMMEDIATELY!
                    wakeRequested.set(false);
                    backoffMs = 300;
                    needProbe = networkChangePending;
                    continue;
                }
                backoffMs = Math.min(3000, backoffMs + 450);
            }
        }
    }
}
