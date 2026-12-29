package com.aiteam.workbench;

import org.json.JSONArray;
import org.json.JSONObject;

import java.io.IOException;
import java.io.InputStream;
import java.io.OutputStream;
import java.net.DatagramPacket;
import java.net.DatagramSocket;
import java.net.Inet4Address;
import java.net.InetAddress;
import java.net.InetSocketAddress;
import java.net.NetworkInterface;
import java.nio.ByteBuffer;
import java.nio.charset.StandardCharsets;
import java.security.MessageDigest;
import java.security.SecureRandom;
import java.util.ArrayList;
import java.util.Base64;
import java.util.Collections;
import java.util.Enumeration;
import java.util.HashMap;
import java.util.List;
import java.util.Map;
import java.util.concurrent.ConcurrentHashMap;
import java.util.concurrent.CountDownLatch;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.atomic.AtomicBoolean;
import java.util.concurrent.atomic.AtomicInteger;

import javax.crypto.Cipher;
import javax.crypto.spec.GCMParameterSpec;
import javax.crypto.spec.SecretKeySpec;

/**
 * Native AES-256-GCM encrypted reliable UDP P2P transport (Android / pure Java 8, zero extra deps).
 * Uses VPS HTTPS solely for one-shot authenticated signaling, then punches a direct domestic UDP
 * link to PC for high-speed image/file downloads and uploads with automatic HTTPS fallback.
 */
public final class P2pClient {
    public static final byte P2P_MAGIC = (byte) 0xA7;
    public static final int HEADER_SIZE = 20;
    public static final int GCM_TAG_BITS = 128;
    public static final int GCM_TAG_BYTES = 16;

    public static final int DIR_C2S = 0;
    public static final int DIR_S2C = 1;

    public static final int PTYPE_PUNCH = 1;
    public static final int PTYPE_PUNCH_ACK = 2;
    public static final int PTYPE_PING = 3;
    public static final int PTYPE_PONG = 4;
    public static final int PTYPE_CLOSE = 5;

    public static final int PTYPE_GET_REQ = 10;
    public static final int PTYPE_GET_META = 11;
    public static final int PTYPE_DATA = 12;
    public static final int PTYPE_SACK = 13;
    public static final int PTYPE_STREAM_DONE = 14;
    public static final int PTYPE_STREAM_CANCEL = 15;

    public static final int PTYPE_PUT_REQ = 20;
    public static final int PTYPE_PUT_READY = 21;
    public static final int PTYPE_PUT_FINISH = 22;
    public static final int PTYPE_PUT_RESULT = 23;

    public static final int DEFAULT_CHUNK_SIZE = 1200;
    public static final int SACK_BITMAP_BYTES = 128;
    public static final int MAX_CWND = 320;
    public static final int INIT_CWND = 28;
    public static final int MIN_CWND = 12;
    public static final int MAX_RECV_WIN = 512;

    private static final String[][] STUN_SERVERS = {
            {"stun.hitv.com", "3478"},
            {"stun.chat.bilibili.com", "3478"},
            {"stun.miwifi.com", "3478"},
            {"stun.l.google.com", "19302"},
    };

    private static final SecureRandom RNG = new SecureRandom();

    public interface Signaler {
        /** Sends POST api/p2p/handshake with bodyJson and returns parsed response JSON (or null on failure). */
        JSONObject handshake(String bodyJson) throws Exception;
    }

    public interface StateListener {
        void onP2pStateChanged(boolean connected, int rttMs, String peerIp);
    }

    public interface TransferProgress {
        void onProgress(long doneBytes, long totalBytes, long bytesPerSec);
    }

    public static final class DownloadOutcome {
        public final boolean transportOk; // false => fall back to HTTPS
        public final boolean fileOk;      // true => file downloaded cleanly; false => server error (e.g. 404)
        public final int code;
        public final String error;
        public final String mime;
        public final String fileName;
        public final long bytes;

        private DownloadOutcome(boolean transportOk, boolean fileOk, int code, String error,
                                String mime, String fileName, long bytes) {
            this.transportOk = transportOk;
            this.fileOk = fileOk;
            this.code = code;
            this.error = error != null ? error : "";
            this.mime = mime != null ? mime : "application/octet-stream";
            this.fileName = fileName != null ? fileName : "";
            this.bytes = bytes;
        }

        public static DownloadOutcome ok(String mime, String fileName, long bytes) {
            return new DownloadOutcome(true, true, 200, "", mime, fileName, bytes);
        }

        public static DownloadOutcome serverError(int code, String error) {
            return new DownloadOutcome(true, false, code, error, "", "", 0);
        }

        public static DownloadOutcome transportFailed(String error) {
            return new DownloadOutcome(false, false, 0, error, "", "", 0);
        }
    }

    public static final class UploadOutcome {
        public final boolean transportOk; // false => fall back to chunked HTTPS
        public final boolean ok;
        public final int code;
        public final String bodyJson;
        public final String error;

        private UploadOutcome(boolean transportOk, boolean ok, int code, String bodyJson, String error) {
            this.transportOk = transportOk;
            this.ok = ok;
            this.code = code;
            this.bodyJson = bodyJson != null ? bodyJson : "";
            this.error = error != null ? error : "";
        }

        public static UploadOutcome success(String bodyJson) {
            return new UploadOutcome(true, true, 200, bodyJson, "");
        }

        public static UploadOutcome rejected(int code, String bodyJson, String error) {
            return new UploadOutcome(true, false, code, bodyJson, error);
        }

        public static UploadOutcome transportFailed(String error) {
            return new UploadOutcome(false, false, 0, "", error);
        }
    }

    private final StateListener stateListener;
    private final boolean skipStun;

    private final Object connLock = new Object();
    private final Object txLock = new Object();
    private final AtomicBoolean connecting = new AtomicBoolean(false);
    private final AtomicInteger generation = new AtomicInteger();
    private final AtomicInteger streamSeq = new AtomicInteger(1);

    private volatile boolean connected = false;
    private volatile boolean closed = false;
    private volatile int sessionId = 0;
    private volatile int negotiatedChunkSize = DEFAULT_CHUNK_SIZE;
    private volatile SecretKeySpec aesKey = null;
    private Cipher txCipher = null;
    private Cipher rxCipher = null;
    private int txNonceCtr = 0;

    private volatile DatagramSocket socket = null;
    private volatile InetSocketAddress peerAddr = null;
    private volatile String peerIp = "";
    private volatile int rttMs = 0;
    private volatile long lastPongMs = 0L;
    private volatile long lastFailMs = 0L;
    private volatile CountDownLatch punchLatch = null;
    private volatile Thread rxThread = null;
    private volatile Thread keepaliveThread = null;

    private final ConcurrentHashMap<Integer, DownloadStream> downloads = new ConcurrentHashMap<>();
    private final ConcurrentHashMap<Integer, UploadStream> uploads = new ConcurrentHashMap<>();

    public P2pClient(StateListener stateListener) {
        this(stateListener, false);
    }

    public P2pClient(StateListener stateListener, boolean skipStun) {
        this.stateListener = stateListener;
        this.skipStun = skipStun;
    }

    public boolean isConnected() {
        return connected && !closed && socket != null && peerAddr != null;
    }

    public int getRttMs() {
        return rttMs;
    }

    public String getPeerIp() {
        return peerIp;
    }

    private volatile String stage = "等待握手";
    private volatile int mappingCount;

    public String getStatus() {
        if (isConnected()) return "已直连";
        if (connecting.get()) return stage;
        if (lastFailMs == 0) return "等待重连";
        return stage + "未成功，稍后自动重试";
    }

    public void resetCooldown() {
        lastFailMs = 0L;
    }

    /**
     * Kicks off background STUN + VPS signaling + UDP hole punching without blocking callers.
     */
    public void connectAsync(Signaler signaler, boolean force) {
        if (signaler == null) return;
        if (isConnected() && !force) return;
        if (!force && lastFailMs > 0 && (System.currentTimeMillis() - lastFailMs) < 25000L) {
            return;
        }
        final int epoch = generation.get();
        if (!connecting.compareAndSet(false, true)) return;
        Thread t = new Thread(() -> {
            try {
                connectBlocking(signaler, 6500, epoch);
            } finally {
                if (generation.get() != epoch) resetCooldown();
                connecting.set(false);
            }
        }, "p2p-connect");
        t.setDaemon(true);
        t.start();
    }

    /**
     * Performs STUN discovery, exchanges candidates via Signaler, and punches UDP to PC.
     */
    public boolean connectBlocking(Signaler signaler, int punchTimeoutMs) {
        return connectBlocking(signaler, punchTimeoutMs, generation.get());
    }

    private boolean connectBlocking(Signaler signaler, int punchTimeoutMs, int epoch) {
        if (generation.get() != epoch) return false;
        disconnectInternal(false);
        DatagramSocket sock = null;
        try {
            sock = new DatagramSocket(0);
            try {
                sock.setSendBufferSize(2 * 1024 * 1024);
                sock.setReceiveBufferSize(2 * 1024 * 1024);
            } catch (Exception ignored) {
            }

            stage = "获取公网地址";
            List<Object[]> localCands = gatherLocalCandidates(sock, !skipStun);
            JSONArray candArr = new JSONArray();
            for (Object[] c : localCands) {
                JSONArray pair = new JSONArray();
                pair.put((String) c[0]);
                pair.put(((Integer) c[1]).intValue());
                candArr.put(pair);
            }
            JSONObject req = new JSONObject();
            req.put("candidates", candArr);
            req.put("mtu", DEFAULT_CHUNK_SIZE);

            if (epoch != generation.get()) { safeCloseSocket(sock); return false; }
            stage = "交换地址";
            JSONObject resp = signaler.handshake(req.toString());
            if (resp == null || !resp.optBoolean("ok", false)) {
                lastFailMs = System.currentTimeMillis();
                safeCloseSocket(sock);
                return false;
            }

            int sid = resp.optInt("sid", 0);
            String keyB64 = resp.optString("key", "");
            int csize = resp.optInt("chunk_size", DEFAULT_CHUNK_SIZE);
            JSONArray pcCandsJson = resp.optJSONArray("candidates");
            if (sid == 0 || keyB64.isEmpty() || pcCandsJson == null || pcCandsJson.length() == 0) {
                lastFailMs = System.currentTimeMillis();
                safeCloseSocket(sock);
                return false;
            }

            byte[] keyBytes = Base64.getDecoder().decode(keyB64);
            if (keyBytes.length != 32) {
                lastFailMs = System.currentTimeMillis();
                safeCloseSocket(sock);
                return false;
            }

            List<InetSocketAddress> targets = new ArrayList<>();
            for (int i = 0; i < pcCandsJson.length(); i++) {
                JSONArray pair = pcCandsJson.optJSONArray(i);
                if (pair == null || pair.length() != 2) continue;
                String ip = pair.optString(0, "").trim();
                int port = pair.optInt(1, 0);
                if (!ip.isEmpty() && port > 0 && port < 65536) {
                    targets.add(new InetSocketAddress(InetAddress.getByName(ip), port));
                }
            }
            if (targets.isEmpty()) {
                lastFailMs = System.currentTimeMillis();
                safeCloseSocket(sock);
                return false;
            }

            CountDownLatch latch = new CountDownLatch(1);
            final DatagramSocket mySock = sock;
            final SecretKeySpec myKey = new SecretKeySpec(keyBytes, "AES");
            final Cipher myRxCipher = Cipher.getInstance("AES/GCM/NoPadding");
            final int mySid = sid;
            synchronized (connLock) {
                if (epoch != generation.get()) { safeCloseSocket(sock); return false; }
                this.closed = false;
                this.connected = false;
                this.sessionId = mySid;
                this.negotiatedChunkSize = Math.max(512, Math.min(DEFAULT_CHUNK_SIZE, csize));
                this.aesKey = myKey;
                this.txCipher = Cipher.getInstance("AES/GCM/NoPadding");
                this.rxCipher = myRxCipher;
                this.txNonceCtr = 0;
                this.socket = mySock;
                this.peerAddr = null;
                this.peerIp = "";
                this.rttMs = 0;
                this.lastPongMs = System.currentTimeMillis();
                this.punchLatch = latch;
            }

            mySock.setSoTimeout(40);
            Thread rx = new Thread(() -> rxLoop(mySock, myKey, myRxCipher, mySid), "p2p-rx");
            rx.setDaemon(true);
            this.rxThread = rx;
            rx.start();

            stage = mappingCount == 0 ? "STUN 无响应，UDP 打洞" :
                    (mappingCount > 1 ? "检测到多个公网映射，UDP 打洞" : "UDP 打洞");
            byte[] punchPayload = "PUNCH".getBytes(StandardCharsets.UTF_8);
            long deadline = System.currentTimeMillis() + Math.max(800, punchTimeoutMs);
            while (!closed && latch.getCount() > 0 && System.currentTimeMillis() < deadline) {
                for (InetSocketAddress target : targets) {
                    if (closed || latch.getCount() == 0) break;
                    sendPacket(PTYPE_PUNCH, 0, 0, punchPayload, target);
                }
                try {
                    if (latch.await(55, TimeUnit.MILLISECONDS)) break;
                } catch (InterruptedException ie) {
                    break;
                }
            }

            if (latch.getCount() == 0 && !closed && peerAddr != null) {
                synchronized (connLock) {
                    if (epoch != generation.get() || socket != mySock || closed) return false;
                    this.connected = true;
                }
                this.lastFailMs = 0L;
                this.lastPongMs = System.currentTimeMillis();
                sendPing();
                Thread ka = new Thread(this::keepaliveLoop, "p2p-keepalive");
                ka.setDaemon(true);
                this.keepaliveThread = ka;
                ka.start();
                notifyState(true);
                return true;
            }

            lastFailMs = System.currentTimeMillis();
            disconnectInternal(false);
            return false;
        } catch (Exception e) {
            lastFailMs = System.currentTimeMillis();
            safeCloseSocket(sock);
            disconnectInternal(false);
            return false;
        }
    }

    public void disconnect() {
        generation.incrementAndGet();
        disconnectInternal(true);
    }

    private void disconnectInternal(boolean sendClose) {
        boolean wasConnected = this.connected;
        if (sendClose && this.connected && this.peerAddr != null) {
            try {
                sendPacket(PTYPE_CLOSE, 0, 0, new byte[0], this.peerAddr);
            } catch (Exception ignored) {
            }
        }
        this.closed = true;
        this.connected = false;
        DatagramSocket s;
        synchronized (connLock) {
            s = this.socket;
            this.socket = null;
            this.peerAddr = null;
            this.peerIp = "";
            this.rttMs = 0;
            CountDownLatch l = this.punchLatch;
            if (l != null) l.countDown();
        }
        safeCloseSocket(s);

        Thread ka = this.keepaliveThread;
        this.keepaliveThread = null;
        if (ka != null && ka != Thread.currentThread()) ka.interrupt();

        for (DownloadStream ds : downloads.values()) {
            ds.abortTransport("P2P 连接已断开");
        }
        downloads.clear();
        for (UploadStream us : uploads.values()) {
            us.abortTransport("P2P 连接已断开");
        }
        uploads.clear();

        if (wasConnected) {
            notifyState(false);
        }
    }

    private void notifyState(boolean isConn) {
        StateListener l = this.stateListener;
        if (l != null) {
            try {
                l.onP2pStateChanged(isConn, this.rttMs, this.peerIp);
            } catch (Exception ignored) {
            }
        }
    }

    private static void safeCloseSocket(DatagramSocket s) {
        if (s != null) {
            try {
                s.close();
            } catch (Exception ignored) {
            }
        }
    }

    // ------------------------------------------------------------------
    // STUN & Local Candidate Gathering
    // ------------------------------------------------------------------
    private List<Object[]> gatherLocalCandidates(DatagramSocket sock, boolean includeStun) {
        List<Object[]> out = new ArrayList<>();
        int localPort = sock.getLocalPort();
        if (includeStun) {
            stunDiscover(sock, 1200, out);
        }
        mappingCount = out.size();
        try {
            Enumeration<NetworkInterface> ifaces = NetworkInterface.getNetworkInterfaces();
            while (ifaces != null && ifaces.hasMoreElements()) {
                NetworkInterface nif = ifaces.nextElement();
                if (!nif.isUp() || nif.isLoopback()) continue;
                Enumeration<InetAddress> addrs = nif.getInetAddresses();
                while (addrs.hasMoreElements()) {
                    InetAddress addr = addrs.nextElement();
                    if (!(addr instanceof Inet4Address)) continue;
                    String ip = addr.getHostAddress();
                    if (ip == null || ip.startsWith("127.") || ip.startsWith("169.254.")) continue;
                    boolean dup = false;
                    for (Object[] existing : out) {
                        if (ip.equals(existing[0]) && ((Integer) existing[1]) == localPort) {
                            dup = true;
                            break;
                        }
                    }
                    if (!dup) out.add(new Object[]{ip, localPort});
                }
            }
        } catch (Exception ignored) {
        }
        if (out.isEmpty()) {
            out.add(new Object[]{"127.0.0.1", localPort});
        }
        return out;
    }

    private static void stunDiscover(DatagramSocket sock, int timeoutMs, List<Object[]> out) {
        byte[] txid = new byte[12];
        RNG.nextBytes(txid);
        ByteBuffer reqBuf = ByteBuffer.allocate(20);
        reqBuf.putShort((short) 0x0001);
        reqBuf.putShort((short) 0x0000);
        reqBuf.putInt(0x2112A442);
        reqBuf.put(txid);
        byte[] req = reqBuf.array();

        for (String[] srv : STUN_SERVERS) {
            Thread t = new Thread(() -> {
                try {
                    InetAddress ip = InetAddress.getByName(srv[0]);
                    int port = Integer.parseInt(srv[1]);
                    sock.send(new DatagramPacket(req, req.length, ip, port));
                } catch (Exception ignored) {
                }
            }, "stun-probe");
            t.setDaemon(true);
            t.start();
        }

        long deadline = System.currentTimeMillis() + Math.max(250, timeoutMs);
        byte[] buf = new byte[1024];
        try {
            while (System.currentTimeMillis() < deadline) {
                int rem = (int) Math.max(20, Math.min(120, deadline - System.currentTimeMillis()));
                sock.setSoTimeout(rem);
                DatagramPacket dp = new DatagramPacket(buf, buf.length);
                try {
                    sock.receive(dp);
                } catch (java.net.SocketTimeoutException ste) {
                    continue;
                }
                int len = dp.getLength();
                if (len < 20) continue;
                ByteBuffer bb = ByteBuffer.wrap(buf, 0, len);
                int msgType = bb.getShort() & 0xFFFF;
                bb.getShort(); // length
                int magic = bb.getInt();
                if (msgType != 0x0101 || magic != 0x2112A442) continue;
                boolean txMatch = true;
                for (int i = 0; i < 12; i++) {
                    if (buf[8 + i] != txid[i]) {
                        txMatch = false;
                        break;
                    }
                }
                if (!txMatch) continue;
                int idx = 20;
                while (idx + 4 <= len) {
                    int atype = ((buf[idx] & 0xFF) << 8) | (buf[idx + 1] & 0xFF);
                    int alen = ((buf[idx + 2] & 0xFF) << 8) | (buf[idx + 3] & 0xFF);
                    int valOff = idx + 4;
                    idx = valOff + ((alen + 3) & ~3);
                    if (valOff + alen > len) break;
                    if (atype == 0x0020 && alen >= 8 && (buf[valOff + 1] & 0xFF) == 1) {
                        int xport = ((((buf[valOff + 2] & 0xFF) << 8) | (buf[valOff + 3] & 0xFF)) ^ 0x2112) & 0xFFFF;
                        int xip = ((buf[valOff + 4] & 0xFF) << 24)
                                | ((buf[valOff + 5] & 0xFF) << 16)
                                | ((buf[valOff + 6] & 0xFF) << 8)
                                | (buf[valOff + 7] & 0xFF);
                        int ipInt = xip ^ 0x2112A442;
                        String ipStr = ((ipInt >>> 24) & 0xFF) + "."
                                + ((ipInt >>> 16) & 0xFF) + "."
                                + ((ipInt >>> 8) & 0xFF) + "."
                                + (ipInt & 0xFF);
                        if (xport > 0) {
                            addMapping(out, ipStr, xport);
                            deadline = Math.min(deadline, System.currentTimeMillis() + 180);
                            break;
                        }
                    }
                    if (atype == 0x0001 && alen >= 8 && (buf[valOff + 1] & 0xFF) == 1) {
                        int mport = ((buf[valOff + 2] & 0xFF) << 8) | (buf[valOff + 3] & 0xFF);
                        String ipStr = (buf[valOff + 4] & 0xFF) + "."
                                + (buf[valOff + 5] & 0xFF) + "."
                                + (buf[valOff + 6] & 0xFF) + "."
                                + (buf[valOff + 7] & 0xFF);
                        if (mport > 0) {
                            addMapping(out, ipStr, mport);
                            deadline = Math.min(deadline, System.currentTimeMillis() + 180);
                            break;
                        }
                    }
                }
            }
        } catch (Exception ignored) {
        }
    }

    private static void addMapping(List<Object[]> out, String ip, int port) {
        for (Object[] c : out) if (ip.equals(c[0]) && (Integer)c[1] == port) return;
        if (out.size() < STUN_SERVERS.length) out.add(new Object[]{ip, port});
    }

    // ------------------------------------------------------------------
    // AES-256-GCM Packet Sealing / Opening
    // ------------------------------------------------------------------
    private byte[] sealPacket(int ptype, int streamId, int seq, byte[] payload) {
        synchronized (txLock) {
            if (txCipher == null || aesKey == null) return null;
            txNonceCtr++;
            if (txNonceCtr == 0) txNonceCtr = 1;
            int nseq = txNonceCtr;
            int sid = this.sessionId;

            byte[] hdr = new byte[HEADER_SIZE];
            ByteBuffer hb = ByteBuffer.wrap(hdr);
            hb.put(P2P_MAGIC);
            hb.put((byte) (ptype & 0xFF));
            hb.put((byte) (DIR_C2S & 0x01));
            hb.put((byte) 0);
            hb.putInt(sid);
            hb.putInt(streamId);
            hb.putInt(seq);
            hb.putInt(nseq);

            byte[] nonce = new byte[12];
            ByteBuffer nb = ByteBuffer.wrap(nonce);
            nb.put((byte) DIR_C2S);
            nb.put((byte) 0);
            nb.put((byte) 0);
            nb.put((byte) 0);
            nb.putInt(sid);
            nb.putInt(nseq);

            try {
                txCipher.init(Cipher.ENCRYPT_MODE, aesKey, new GCMParameterSpec(GCM_TAG_BITS, nonce));
                txCipher.updateAAD(hdr);
                byte[] ct = txCipher.doFinal(payload != null ? payload : new byte[0]);
                byte[] out = new byte[HEADER_SIZE + ct.length];
                System.arraycopy(hdr, 0, out, 0, HEADER_SIZE);
                System.arraycopy(ct, 0, out, HEADER_SIZE, ct.length);
                return out;
            } catch (Exception e) {
                return null;
            }
        }
    }

    private boolean sendRaw(byte[] pkt, InetSocketAddress explicitTarget) {
        if (pkt == null || closed) return false;
        DatagramSocket s = this.socket;
        InetSocketAddress target = explicitTarget != null ? explicitTarget : this.peerAddr;
        if (s == null || target == null) return false;
        try {
            s.send(new DatagramPacket(pkt, pkt.length, target));
            return true;
        } catch (IOException e) {
            return false;
        }
    }

    private boolean sendPacket(int ptype, int streamId, int seq, byte[] payload, InetSocketAddress target) {
        byte[] pkt = sealPacket(ptype, streamId, seq, payload);
        return sendRaw(pkt, target);
    }

    private boolean sendPacket(int ptype, int streamId, int seq, byte[] payload) {
        return sendPacket(ptype, streamId, seq, payload, null);
    }

    private void sendPing() {
        ByteBuffer bb = ByteBuffer.allocate(8);
        bb.putLong(System.currentTimeMillis());
        sendPacket(PTYPE_PING, 0, 0, bb.array());
    }

    // ------------------------------------------------------------------
    // Receive & Keepalive Loops
    // ------------------------------------------------------------------
    private void keepaliveLoop() {
        int missed = 0;
        while (!closed && connected) {
            try {
                Thread.sleep(8000L);
            } catch (InterruptedException ie) {
                break;
            }
            if (closed || !connected) break;
            long idle = System.currentTimeMillis() - lastPongMs;
            if (idle > 16000L) {
                missed++;
                if (missed >= 2) {
                    disconnectInternal(false);
                    break;
                }
            } else {
                missed = 0;
            }
            sendPing();
        }
    }

    private void rxLoop(DatagramSocket s, SecretKeySpec key, Cipher cipher, int expectedSid) {
        byte[] buf = new byte[4096];
        byte[] nonce = new byte[12];
        while (!closed && this.socket == s && !s.isClosed()) {
            try {
                DatagramPacket dp = new DatagramPacket(buf, buf.length);
                try {
                    s.receive(dp);
                } catch (java.net.SocketTimeoutException ste) {
                    // Periodic SACK flush for active downloads
                    for (DownloadStream ds : downloads.values()) {
                        ds.flushPeriodicSack();
                    }
                    continue;
                }
                int len = dp.getLength();
                if (len < HEADER_SIZE + GCM_TAG_BYTES) continue;
                if (buf[0] != P2P_MAGIC) continue;

                int ptype = buf[1] & 0xFF;
                int dir = buf[2] & 0x01;
                if (dir != DIR_S2C) continue;
                ByteBuffer hb = ByteBuffer.wrap(buf, 4, 16);
                int sid = hb.getInt();
                int streamId = hb.getInt();
                int seq = hb.getInt();
                int nseq = hb.getInt();
                if (sid != expectedSid) continue;

                ByteBuffer nb = ByteBuffer.wrap(nonce);
                nb.put((byte) dir);
                nb.put((byte) 0);
                nb.put((byte) 0);
                nb.put((byte) 0);
                nb.putInt(sid);
                nb.putInt(nseq);

                byte[] plain;
                try {
                    cipher.init(Cipher.DECRYPT_MODE, key, new GCMParameterSpec(GCM_TAG_BITS, nonce));
                    cipher.updateAAD(buf, 0, HEADER_SIZE);
                    plain = cipher.doFinal(buf, HEADER_SIZE, len - HEADER_SIZE);
                } catch (Exception authErr) {
                    continue;
                }

                if (closed || socket != s) return;
                InetSocketAddress from = (InetSocketAddress) dp.getSocketAddress();
                this.peerAddr = from;
                if (from != null && from.getAddress() != null) {
                    this.peerIp = from.getAddress().getHostAddress();
                }
                this.lastPongMs = System.currentTimeMillis();

                switch (ptype) {
                    case PTYPE_PUNCH:
                        sendPacket(PTYPE_PUNCH_ACK, 0, 0, "ACK".getBytes(StandardCharsets.UTF_8), from);
                        if (punchLatch != null) punchLatch.countDown();
                        break;
                    case PTYPE_PUNCH_ACK:
                        if (punchLatch != null) punchLatch.countDown();
                        break;
                    case PTYPE_PONG:
                        if (plain.length >= 8) {
                            long sentAt = ByteBuffer.wrap(plain).getLong();
                            int sample = (int) Math.max(1L, Math.min(9999L, System.currentTimeMillis() - sentAt));
                            boolean first = (this.rttMs == 0);
                            this.rttMs = first ? sample : (int) (this.rttMs * 0.7 + sample * 0.3);
                            if (first && this.connected) {
                                notifyState(true);
                            }
                        }
                        break;
                    case PTYPE_CLOSE:
                        disconnectInternal(false);
                        return;
                    case PTYPE_GET_META: {
                        DownloadStream ds = downloads.get(streamId);
                        if (ds != null) ds.onMeta(plain);
                        break;
                    }
                    case PTYPE_DATA: {
                        DownloadStream ds = downloads.get(streamId);
                        if (ds != null) ds.onData(seq, plain);
                        break;
                    }
                    case PTYPE_STREAM_DONE: {
                        DownloadStream ds = downloads.get(streamId);
                        if (ds != null) ds.onSenderDone();
                        break;
                    }
                    case PTYPE_STREAM_CANCEL: {
                        DownloadStream ds = downloads.remove(streamId);
                        if (ds != null) ds.abortTransport("对端取消传输");
                        UploadStream us = uploads.remove(streamId);
                        if (us != null) us.abortTransport("对端取消上传");
                        break;
                    }
                    case PTYPE_PUT_READY: {
                        UploadStream us = uploads.get(streamId);
                        if (us != null) us.onReady(plain);
                        break;
                    }
                    case PTYPE_SACK: {
                        UploadStream us = uploads.get(streamId);
                        if (us != null && plain.length >= 8) {
                            ByteBuffer sb = ByteBuffer.wrap(plain);
                            int baseSeq = sb.getInt();
                            int recvWin = sb.getInt();
                            byte[] bitmap = new byte[plain.length - 8];
                            sb.get(bitmap);
                            us.onSack(baseSeq, recvWin, bitmap);
                        }
                        break;
                    }
                    case PTYPE_PUT_RESULT: {
                        UploadStream us = uploads.get(streamId);
                        if (us != null) us.onResult(plain);
                        break;
                    }
                    default:
                        break;
                }
            } catch (IOException ioe) {
                if (closed) break;
            } catch (Exception ignored) {
            }
        }
    }

    // ------------------------------------------------------------------
    // File / Image Download Stream (PC -> Phone)
    // ------------------------------------------------------------------
    public DownloadOutcome downloadToStream(String remotePath, String convId, boolean thumb, int maxEdge,
                                            OutputStream out, TransferProgress progress, AtomicBoolean cancelFlag) {
        if (!isConnected()) {
            return DownloadOutcome.transportFailed("P2P 未连接");
        }
        int sid = streamSeq.getAndIncrement();
        if (sid <= 0) sid = streamSeq.incrementAndGet();
        DownloadStream ds = new DownloadStream(sid, out, progress, cancelFlag);
        downloads.put(sid, ds);
        try {
            JSONObject req = new JSONObject();
            req.put("path", remotePath == null ? "" : remotePath);
            req.put("conv_id", convId == null ? "" : convId);
            if ("__host__".equals(convId)) req.put("scope", "host");
            req.put("thumb", thumb);
            if (thumb) req.put("w", maxEdge > 0 ? maxEdge : 960);
            byte[] reqBytes = req.toString().getBytes(StandardCharsets.UTF_8);

            // Send GET_REQ with fast retry until GET_META arrives (max 2.6s)
            long metaDeadline = System.currentTimeMillis() + 2600L;
            while (!ds.hasMeta() && !ds.aborted && System.currentTimeMillis() < metaDeadline) {
                if (cancelFlag != null && cancelFlag.get()) {
                    sendPacket(PTYPE_STREAM_CANCEL, sid, 0, new byte[0]);
                    return DownloadOutcome.transportFailed("已取消");
                }
                sendPacket(PTYPE_GET_REQ, sid, 0, reqBytes);
                ds.waitMeta(140L);
            }

            if (!ds.hasMeta()) {
                sendPacket(PTYPE_STREAM_CANCEL, sid, 0, new byte[0]);
                if (!ds.aborted) disconnectInternal(false);
                return DownloadOutcome.transportFailed(ds.abortReason != null ? ds.abortReason : "P2P 响应超时");
            }

            if (!ds.metaOk) {
                return DownloadOutcome.serverError(ds.metaCode, ds.metaError);
            }

            // Wait for all data chunks to stream into OutputStream
            long stallBudgetMs = 7500L;
            while (!ds.isComplete() && !ds.aborted) {
                if (cancelFlag != null && cancelFlag.get()) {
                    sendPacket(PTYPE_STREAM_CANCEL, sid, 0, new byte[0]);
                    return DownloadOutcome.transportFailed("已取消");
                }
                if (System.currentTimeMillis() - ds.lastProgressMs > stallBudgetMs) {
                    sendPacket(PTYPE_STREAM_CANCEL, sid, 0, new byte[0]);
                    disconnectInternal(false);
                    return DownloadOutcome.transportFailed("P2P 传输停滞");
                }
                ds.waitDone(100L);
            }

            if (ds.aborted) {
                return DownloadOutcome.transportFailed(ds.abortReason != null ? ds.abortReason : "P2P 传输中断");
            }
            if (ds.writtenBytes != ds.totalSize) return DownloadOutcome.transportFailed("文件长度不符");
            out.flush();
            // Send STREAM_DONE burst so PC frees sender stream cleanly
            byte[] doneBytes = "DONE".getBytes(StandardCharsets.UTF_8);
            for (int i = 0; i < 3; i++) {
                sendPacket(PTYPE_STREAM_DONE, sid, ds.totalChunks, doneBytes);
            }
            if (progress != null) {
                long elapsed = Math.max(1L, System.currentTimeMillis() - ds.startMs);
                progress.onProgress(ds.writtenBytes, ds.totalSize, (ds.writtenBytes * 1000L) / elapsed);
            }
            return DownloadOutcome.ok(ds.mime, ds.fileName, ds.writtenBytes);
        } catch (Exception e) {
            try { sendPacket(PTYPE_STREAM_CANCEL, sid, 0, new byte[0]); } catch (Exception ignored) {}
            return DownloadOutcome.transportFailed(e.getMessage() != null ? e.getMessage() : "P2P 下载异常");
        } finally {
            downloads.remove(sid);
        }
    }

    private final class DownloadStream {
        final int streamId;
        final OutputStream out;
        final TransferProgress progress;
        final AtomicBoolean cancelFlag;

        final Object lock = new Object();
        final Map<Integer, byte[]> ooo = new HashMap<>();
        final long startMs = System.currentTimeMillis();

        boolean metaReceived = false;
        boolean metaOk = false;
        int metaCode = 0;
        String metaError = "";
        long totalSize = 0L;
        int totalChunks = 0;
        String mime = "application/octet-stream";
        String fileName = "";

        int baseSeq = 0;
        long writtenBytes = 0L;
        int sinceSack = 0;
        long lastSackMs = System.currentTimeMillis();
        volatile long lastProgressMs = System.currentTimeMillis();
        long lastProgressEmitMs = 0L;
        volatile boolean complete = false;
        volatile boolean aborted = false;
        volatile String abortReason = null;

        DownloadStream(int streamId, OutputStream out, TransferProgress progress, AtomicBoolean cancelFlag) {
            this.streamId = streamId;
            this.out = out;
            this.progress = progress;
            this.cancelFlag = cancelFlag;
        }

        boolean hasMeta() {
            synchronized (lock) { return metaReceived; }
        }

        boolean isComplete() {
            return complete;
        }

        void waitMeta(long ms) {
            synchronized (lock) {
                if (!metaReceived && !aborted) {
                    try { lock.wait(ms); } catch (InterruptedException ignored) {}
                }
            }
        }

        void waitDone(long ms) {
            synchronized (lock) {
                if (!complete && !aborted) {
                    try { lock.wait(ms); } catch (InterruptedException ignored) {}
                }
            }
        }

        void abortTransport(String reason) {
            synchronized (lock) {
                if (!aborted) {
                    aborted = true;
                    abortReason = reason;
                    ooo.clear();
                    lock.notifyAll();
                }
            }
        }

        void onMeta(byte[] plain) {
            byte[] sackToSend = null;
            synchronized (lock) {
                if (metaReceived || aborted) return;
                try {
                    JSONObject obj = new JSONObject(new String(plain, StandardCharsets.UTF_8));
                    metaOk = obj.optBoolean("ok", false);
                    if (!metaOk) {
                        metaCode = obj.optInt("code", 400);
                        metaError = obj.optString("error", "文件不可用");
                        metaReceived = true;
                        lock.notifyAll();
                        return;
                    }
                    totalSize = obj.optLong("size", 0L);
                    totalChunks = obj.optInt("chunks", 0);
                    mime = obj.optString("mime", "application/octet-stream");
                    fileName = obj.optString("name", "");
                    metaReceived = true;
                    lastProgressMs = System.currentTimeMillis();
                    if (totalChunks == 0) {
                        complete = true;
                    } else {
                        drainContiguousLocked();
                        sackToSend = buildSackLocked();
                        sinceSack = 0;
                        lastSackMs = lastProgressMs;
                    }
                    lock.notifyAll();
                } catch (Exception e) {
                    aborted = true;
                    abortReason = "元数据解析失败";
                    lock.notifyAll();
                }
            }
            if (sackToSend != null) {
                sendPacket(PTYPE_SACK, streamId, 0, sackToSend);
            }
        }

        void onData(int seq, byte[] payload) {
            byte[] sackToSend = null;
            long emitDone = -1L;
            long emitTotal = 0L;
            long emitBps = 0L;

            synchronized (lock) {
                if (aborted || complete) return;
                if (cancelFlag != null && cancelFlag.get()) {
                    aborted = true;
                    abortReason = "已取消";
                    lock.notifyAll();
                    return;
                }
                long now = System.currentTimeMillis();
                lastProgressMs = now;

                if (seq < baseSeq) {
                    sinceSack++;
                } else if (!metaReceived) {
                    // Buffer early DATA packet arriving ahead of GET_META
                    if (seq < SACK_BITMAP_BYTES * 8 && !ooo.containsKey(seq)) {
                        ooo.put(seq, payload);
                    }
                    return;
                } else if (seq == baseSeq) {
                    try {
                        out.write(payload);
                        writtenBytes += payload.length;
                        baseSeq++;
                        drainContiguousLocked();
                    } catch (IOException ioe) {
                        aborted = true;
                        abortReason = ioe.getMessage() != null ? ioe.getMessage() : "写入失败";
                        lock.notifyAll();
                        return;
                    }
                    sinceSack++;
                } else if (seq < baseSeq + SACK_BITMAP_BYTES * 8) {
                    if (!ooo.containsKey(seq)) {
                        ooo.put(seq, payload);
                    }
                    sinceSack++;
                    if (now - lastSackMs >= 15L) {
                        sackToSend = buildSackLocked();
                        sinceSack = 0;
                        lastSackMs = now;
                    }
                }

                if (complete || sinceSack >= 8 || (now - lastSackMs >= 20L)) {
                    if (sackToSend == null) {
                        sackToSend = buildSackLocked();
                        sinceSack = 0;
                        lastSackMs = now;
                    }
                }

                if (progress != null && (complete || now - lastProgressEmitMs >= 100L)) {
                    lastProgressEmitMs = now;
                    emitDone = writtenBytes;
                    emitTotal = totalSize;
                    long elapsed = Math.max(1L, now - startMs);
                    emitBps = (writtenBytes * 1000L) / elapsed;
                }
                if (complete) {
                    lock.notifyAll();
                }
            }

            if (sackToSend != null) {
                sendPacket(PTYPE_SACK, streamId, 0, sackToSend);
            }
            if (emitDone >= 0L && progress != null) {
                try {
                    progress.onProgress(emitDone, emitTotal, emitBps);
                } catch (Exception ignored) {
                }
            }
        }

        private void drainContiguousLocked() throws IOException {
            while (ooo.containsKey(baseSeq)) {
                byte[] chunk = ooo.remove(baseSeq);
                out.write(chunk);
                writtenBytes += chunk.length;
                baseSeq++;
            }
            if (metaReceived && baseSeq >= totalChunks) {
                complete = true;
            }
        }

        void onSenderDone() {
            byte[] sack = null;
            synchronized (lock) {
                if (metaReceived && baseSeq >= totalChunks) {
                    complete = true;
                    lock.notifyAll();
                } else if (metaReceived && !aborted) {
                    sack = buildSackLocked();
                }
            }
            if (sack != null) {
                sendPacket(PTYPE_SACK, streamId, 0, sack);
            }
        }

        void flushPeriodicSack() {
            byte[] sack = null;
            synchronized (lock) {
                if (!metaReceived || aborted || complete) return;
                long now = System.currentTimeMillis();
                if (sinceSack > 0 && (now - lastSackMs >= 30L)) {
                    sack = buildSackLocked();
                    sinceSack = 0;
                    lastSackMs = now;
                }
            }
            if (sack != null) {
                sendPacket(PTYPE_SACK, streamId, 0, sack);
            }
        }

        private byte[] buildSackLocked() {
            byte[] outArr = new byte[8 + SACK_BITMAP_BYTES];
            ByteBuffer bb = ByteBuffer.wrap(outArr);
            bb.putInt(baseSeq);
            bb.putInt(Math.max(32, MAX_RECV_WIN - ooo.size()));
            for (Integer seqObj : ooo.keySet()) {
                int d = seqObj - baseSeq;
                if (d >= 0 && d < SACK_BITMAP_BYTES * 8) {
                    outArr[8 + (d >>> 3)] |= (byte) (1 << (d & 7));
                }
            }
            return outArr;
        }
    }

    // ------------------------------------------------------------------
    // File Upload Stream (Phone -> PC)
    // ------------------------------------------------------------------
    public UploadOutcome uploadFromStream(InputStream in, String displayName, long totalSize, String convId,
                                          TransferProgress progress, AtomicBoolean cancelFlag) {
        if (!isConnected()) {
            return UploadOutcome.transportFailed("P2P 未连接");
        }
        int sid = streamSeq.getAndIncrement();
        if (sid <= 0) sid = streamSeq.incrementAndGet();
        int chunkSize = this.negotiatedChunkSize;
        int totalChunks = totalSize > 0 ? (int) ((totalSize + chunkSize - 1L) / chunkSize) : 0;

        UploadStream us = new UploadStream(sid, totalSize, totalChunks, progress, cancelFlag);
        uploads.put(sid, us);
        try {
            JSONObject req = new JSONObject();
            req.put("conv_id", convId == null ? "" : convId);
            req.put("name", displayName == null ? "file.bin" : displayName);
            req.put("size", totalSize);
            req.put("chunks", totalChunks);
            req.put("chunk_size", chunkSize);
            byte[] reqBytes = req.toString().getBytes(StandardCharsets.UTF_8);

            long readyDeadline = System.currentTimeMillis() + 2600L;
            while (!us.readyReceived && !us.aborted && System.currentTimeMillis() < readyDeadline) {
                if (cancelFlag != null && cancelFlag.get()) {
                    sendPacket(PTYPE_STREAM_CANCEL, sid, 0, new byte[0]);
                    return UploadOutcome.transportFailed("CANCELLED");
                }
                sendPacket(PTYPE_PUT_REQ, sid, 0, reqBytes);
                us.waitReady(150L);
            }

            if (!us.readyReceived) {
                sendPacket(PTYPE_STREAM_CANCEL, sid, 0, new byte[0]);
                if (!us.aborted) disconnectInternal(false);
                return UploadOutcome.transportFailed("P2P 上传握手超时");
            }
            if (!us.readyOk) {
                return UploadOutcome.rejected(400, us.readyRawJson, us.readyError);
            }

            MessageDigest sha = MessageDigest.getInstance("SHA-256");
            byte[] readBuf = new byte[chunkSize];
            boolean eof = (totalChunks == 0);
            int nextSeq = 0;

            while (!us.aborted) {
                if (cancelFlag != null && cancelFlag.get()) {
                    sendPacket(PTYPE_STREAM_CANCEL, sid, 0, new byte[0]);
                    return UploadOutcome.transportFailed("CANCELLED");
                }
                long now = System.currentTimeMillis();
                if (now - us.lastProgressMs > 8500L) {
                    sendPacket(PTYPE_STREAM_CANCEL, sid, 0, new byte[0]);
                    disconnectInternal(false);
                    return UploadOutcome.transportFailed("P2P 上传停滞");
                }

                // Retransmit lost or timed-out packets
                List<InflightTx> resend = us.collectRetransmits(now);
                for (InflightTx tx : resend) {
                    if (sendRaw(tx.pkt, null)) {
                        tx.sentAtMs = now;
                        tx.retransmits++;
                    }
                }

                // Send fresh chunks up to min(cwnd, peerWin); self-clocked by incoming SACKs
                int sentFresh = 0;
                while (!eof && sentFresh < 64 && us.canSendMore(nextSeq)) {
                    int n = readExactly(in, readBuf);
                    if (n <= 0) {
                        eof = true;
                        us.setActualTotalChunks(nextSeq);
                        break;
                    }
                    byte[] slice = new byte[n];
                    System.arraycopy(readBuf, 0, slice, 0, n);
                    if (n < readBuf.length) {
                        eof = true;
                    }
                    sha.update(slice);
                    byte[] pkt = sealPacket(PTYPE_DATA, sid, nextSeq, slice);
                    if (pkt == null) {
                        return UploadOutcome.transportFailed("加密失败");
                    }
                    us.recordSent(nextSeq, pkt, n);
                    sendRaw(pkt, null);
                    nextSeq++;
                    sentFresh++;
                    if (eof) {
                        us.setActualTotalChunks(nextSeq);
                    }
                }

                if (eof && us.allAcked()) {
                    break;
                }
                if (sentFresh == 0 && resend.isEmpty()) {
                    us.waitAck(6L);
                }
            }

            if (us.aborted) {
                return UploadOutcome.transportFailed(us.abortReason != null ? us.abortReason : "P2P 上传中断");
            }

            byte[] digest = sha.digest();
            StringBuilder hex = new StringBuilder(digest.length * 2);
            for (byte b : digest) hex.append(String.format("%02x", b & 0xFF));

            JSONObject fin = new JSONObject();
            fin.put("sha256", hex.toString());
            byte[] finBytes = fin.toString().getBytes(StandardCharsets.UTF_8);

            long finDeadline = System.currentTimeMillis() + 5000L;
            while (!us.resultReceived && !us.aborted && System.currentTimeMillis() < finDeadline) {
                sendPacket(PTYPE_PUT_FINISH, sid, nextSeq, finBytes);
                us.waitResult(180L);
            }

            if (!us.resultReceived) {
                return UploadOutcome.transportFailed("P2P 上传校验超时");
            }
            if (us.resultOk) {
                return UploadOutcome.success(us.resultRawJson);
            }
            return UploadOutcome.rejected(400, us.resultRawJson, us.resultError);
        } catch (Exception e) {
            try { sendPacket(PTYPE_STREAM_CANCEL, sid, 0, new byte[0]); } catch (Exception ignored) {}
            return UploadOutcome.transportFailed(e.getMessage() != null ? e.getMessage() : "P2P 上传异常");
        } finally {
            uploads.remove(sid);
        }
    }

    private static int readExactly(InputStream in, byte[] buf) throws IOException {
        int off = 0;
        while (off < buf.length) {
            int n = in.read(buf, off, buf.length - off);
            if (n < 0) break;
            off += n;
        }
        return off;
    }

    private static final class InflightTx {
        final byte[] pkt;
        final int length;
        long sentAtMs;
        int retransmits;

        InflightTx(byte[] pkt, int length, long sentAtMs) {
            this.pkt = pkt;
            this.length = length;
            this.sentAtMs = sentAtMs;
        }
    }

    private final class UploadStream {
        final int streamId;
        final long totalSize;
        final TransferProgress progress;
        final AtomicBoolean cancelFlag;
        final Object lock = new Object();
        final Map<Integer, InflightTx> inflight = new HashMap<>();
        final long startMs = System.currentTimeMillis();

        int actualTotalChunks;
        int baseSeq = 0;
        int maxSacked = -1;
        int peerWin = MAX_RECV_WIN;
        double cwnd = INIT_CWND;
        double ssthresh = 140.0;
        double srttMs = Math.max(20.0, rttMs > 0 ? rttMs : 40.0);
        long lastCcDropMs = 0L;
        long ackedBytes = 0L;
        long lastEmitMs = 0L;
        volatile long lastProgressMs = System.currentTimeMillis();

        volatile boolean readyReceived = false;
        volatile boolean readyOk = false;
        volatile String readyError = "";
        volatile String readyRawJson = "";

        volatile boolean resultReceived = false;
        volatile boolean resultOk = false;
        volatile String resultError = "";
        volatile String resultRawJson = "";

        volatile boolean aborted = false;
        volatile String abortReason = null;

        UploadStream(int streamId, long totalSize, int totalChunks, TransferProgress progress, AtomicBoolean cancelFlag) {
            this.streamId = streamId;
            this.totalSize = totalSize;
            this.actualTotalChunks = totalChunks;
            this.progress = progress;
            this.cancelFlag = cancelFlag;
        }

        void setActualTotalChunks(int c) {
            synchronized (lock) { actualTotalChunks = c; }
        }

        boolean canSendMore(int nextSeq) {
            synchronized (lock) {
                int lim = Math.min((int) cwnd, Math.min(peerWin, MAX_CWND));
                return (nextSeq - baseSeq) < lim && inflight.size() < lim;
            }
        }

        void recordSent(int seq, byte[] pkt, int length) {
            synchronized (lock) {
                inflight.put(seq, new InflightTx(pkt, length, System.currentTimeMillis()));
            }
        }

        boolean allAcked() {
            synchronized (lock) {
                return baseSeq >= actualTotalChunks && inflight.isEmpty();
            }
        }

        List<InflightTx> collectRetransmits(long now) {
            List<InflightTx> out = new ArrayList<>();
            synchronized (lock) {
                long rto = (long) Math.max(45.0, Math.min(650.0, srttMs * 2.5));
                long fastRto = (long) Math.max(20.0, srttMs * 0.85);
                int curMax = maxSacked;
                for (Map.Entry<Integer, InflightTx> e : inflight.entrySet()) {
                    int seq = e.getKey();
                    InflightTx tx = e.getValue();
                    long age = now - tx.sentAtMs;
                    boolean gapLost = (seq < curMax - 1) && (age >= fastRto);
                    if (age >= rto || gapLost) {
                        out.add(tx);
                        if (out.size() >= 24) break;
                    }
                }
                if (!out.isEmpty() && (now - lastCcDropMs) >= Math.max(40L, (long) srttMs)) {
                    ssthresh = Math.max(MIN_CWND, cwnd * 0.72);
                    cwnd = Math.max(MIN_CWND, cwnd * 0.72);
                    lastCcDropMs = now;
                }
            }
            return out;
        }

        void onReady(byte[] plain) {
            synchronized (lock) {
                if (readyReceived) return;
                readyRawJson = new String(plain, StandardCharsets.UTF_8);
                try {
                    JSONObject o = new JSONObject(readyRawJson);
                    readyOk = o.optBoolean("ok", false);
                    readyError = o.optString("error", "上传被拒绝");
                } catch (Exception e) {
                    readyOk = false;
                    readyError = "响应格式错误";
                }
                readyReceived = true;
                lastProgressMs = System.currentTimeMillis();
                lock.notifyAll();
            }
        }

        void onSack(int sackBase, int recvWin, byte[] bitmap) {
            long now = System.currentTimeMillis();
            int newlyAcked = 0;
            long emitDone = -1L;
            long emitBps = 0L;

            synchronized (lock) {
                peerWin = Math.max(16, Math.min(MAX_RECV_WIN, recvWin));
                if (sackBase > baseSeq) {
                    for (int s = baseSeq; s < sackBase; s++) {
                        InflightTx tx = inflight.remove(s);
                        if (tx != null) {
                            newlyAcked++;
                            ackedBytes += tx.length;
                            if (tx.retransmits == 0) {
                                double sample = Math.max(2.0, Math.min(1000.0, now - tx.sentAtMs));
                                srttMs = 0.85 * srttMs + 0.15 * sample;
                            }
                        }
                    }
                    baseSeq = sackBase;
                    if (sackBase - 1 > maxSacked) maxSacked = sackBase - 1;
                }
                for (int bi = 0; bi < bitmap.length; bi++) {
                    int bval = bitmap[bi] & 0xFF;
                    if (bval == 0) continue;
                    int bitBase = sackBase + (bi << 3);
                    for (int bit = 0; bit < 8; bit++) {
                        if ((bval & (1 << bit)) != 0) {
                            int s = bitBase + bit;
                            if (s > maxSacked) maxSacked = s;
                            InflightTx tx = inflight.remove(s);
                            if (tx != null) {
                                newlyAcked++;
                                ackedBytes += tx.length;
                            }
                        }
                    }
                }
                if (newlyAcked > 0) {
                    lastProgressMs = now;
                    if (cwnd < ssthresh) {
                        cwnd = Math.min(MAX_CWND, cwnd + newlyAcked * 0.6);
                    } else {
                        cwnd = Math.min(MAX_CWND, cwnd + Math.max(0.5, newlyAcked / Math.max(1.0, cwnd)));
                    }
                    if (progress != null && (now - lastEmitMs >= 100L || baseSeq >= actualTotalChunks)) {
                        lastEmitMs = now;
                        emitDone = ackedBytes;
                        long elapsed = Math.max(1L, now - startMs);
                        emitBps = (ackedBytes * 1000L) / elapsed;
                    }
                    lock.notifyAll();
                }
            }
            if (emitDone >= 0L && progress != null) {
                try {
                    progress.onProgress(emitDone, Math.max(totalSize, emitDone), emitBps);
                } catch (Exception ignored) {
                }
            }
        }

        void onResult(byte[] plain) {
            synchronized (lock) {
                if (resultReceived) return;
                resultRawJson = new String(plain, StandardCharsets.UTF_8);
                try {
                    JSONObject o = new JSONObject(resultRawJson);
                    resultOk = o.optBoolean("ok", false);
                    resultError = o.optString("error", "上传失败");
                } catch (Exception e) {
                    resultOk = false;
                    resultError = "响应格式错误";
                }
                resultReceived = true;
                lock.notifyAll();
            }
        }

        void abortTransport(String reason) {
            synchronized (lock) {
                if (!aborted) {
                    aborted = true;
                    abortReason = reason;
                    inflight.clear();
                    lock.notifyAll();
                }
            }
        }

        void waitReady(long ms) {
            synchronized (lock) {
                if (!readyReceived && !aborted) {
                    try { lock.wait(ms); } catch (InterruptedException ignored) {}
                }
            }
        }

        void waitAck(long ms) {
            synchronized (lock) {
                if (!aborted) {
                    try { lock.wait(ms); } catch (InterruptedException ignored) {}
                }
            }
        }

        void waitResult(long ms) {
            synchronized (lock) {
                if (!resultReceived && !aborted) {
                    try { lock.wait(ms); } catch (InterruptedException ignored) {}
                }
            }
        }
    }
}
