package com.aiteam.workbench;

import android.annotation.SuppressLint;
import android.app.Activity;
import android.content.ClipData;
import android.content.ClipboardManager;
import android.content.Context;
import android.content.Intent;
import android.content.SharedPreferences;
import android.content.pm.PackageManager;
import android.content.res.AssetFileDescriptor;
import android.database.Cursor;
import android.net.ConnectivityManager;
import android.net.Network;
import android.net.Uri;
import android.os.Build;
import android.os.Bundle;
import android.provider.OpenableColumns;
import android.view.HapticFeedbackConstants;
import android.webkit.JavascriptInterface;
import android.webkit.WebChromeClient;
import android.webkit.WebResourceRequest;
import android.webkit.WebResourceResponse;
import android.webkit.WebSettings;
import android.webkit.WebView;
import android.webkit.WebViewClient;
import android.widget.Toast;

import org.json.JSONObject;

import java.io.BufferedInputStream;
import java.io.ByteArrayOutputStream;
import java.io.File;
import java.io.FileInputStream;
import java.io.InputStream;
import java.net.URLEncoder;
import java.nio.charset.StandardCharsets;
import java.util.HashMap;
import java.util.Map;
import java.util.concurrent.ConcurrentHashMap;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import java.util.concurrent.atomic.AtomicInteger;

/**
 * Main native Activity hosting the bundled offline mobile workbench UI
 * and bridging hardware Keystore signing, Camera2 QR scanning, SSE streaming,
 * and native file upload/download.
 */
public final class MainActivity extends Activity {
    private static final int REQ_QR_SCAN = 201;
    private static final int REQ_PICK_FILE = 202;
    private static final int REQ_PICK_QR_IMAGE = 203;
    private static final int REQ_NOTIF_PERM = 204;

    private WebView webView;
    private DeviceIdentity identity;
    private ApiClient apiClient;
    private LocalCache localCache;
    private VoiceSpeaker voiceSpeaker;
    private final ExecutorService pool = Executors.newCachedThreadPool();
    private final ExecutorService imgPool = Executors.newFixedThreadPool(3);
    private volatile String pendingUploadConvId = "";
    private final ConcurrentHashMap<String, ApiClient.UploadHandle> activeUploads = new ConcurrentHashMap<>();
    private final AtomicInteger uploadSeq = new AtomicInteger(0);
    private volatile Uri lastPickedUploadUri = null;
    private volatile String lastPickedUploadConvId = "";
    private boolean hasPaused = false;
    private ConnectivityManager connectivityManager = null;
    private ConnectivityManager.NetworkCallback networkCallback = null;
    private volatile long lastActiveNetHandle = -1L;
    private volatile long netCallbackRegisteredAtMs = 0L;
    private final ApiClient.SseListener sseListener = new ApiClient.SseListener() {
        @Override
        public void onConnectionState(String mode, String activeUrl) {
            emitJs("__onStreamState", mode, activeUrl);
        }
        @Override
        public void onEvent(String eventType, String jsonData) {
            if (voiceSpeaker != null) {
                voiceSpeaker.onSseEvent(eventType, jsonData);
            }
            emitJs("__onStreamEvent", eventType, jsonData);
        }
    };

    @SuppressLint({"SetJavaScriptEnabled", "AddJavascriptInterface"})
    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);

        identity = new DeviceIdentity(this);
        apiClient = new ApiClient(this, identity);
        localCache = new LocalCache(this);
        voiceSpeaker = new VoiceSpeaker(this, apiClient, stateJson -> emitJs("__onVoiceState", stateJson.toString()));
        voiceSpeaker.ensureServiceIfEnabled();

        webView = new WebView(this);
        WebSettings ws = webView.getSettings();
        ws.setJavaScriptEnabled(true);
        ws.setDomStorageEnabled(true);
        ws.setAllowFileAccess(true);
        ws.setAllowFileAccessFromFileURLs(true);
        ws.setAllowUniversalAccessFromFileURLs(false);
        ws.setBuiltInZoomControls(false);
        ws.setDisplayZoomControls(false);
        ws.setTextZoom(100);
        webView.setWebChromeClient(new WebChromeClient());
        webView.setWebViewClient(new WebViewClient() {
            @Override
            public WebResourceResponse shouldInterceptRequest(WebView view, WebResourceRequest request) {
                if (request != null && request.getUrl() != null) {
                    String rawUrl = request.getUrl().toString();
                    if (rawUrl.startsWith(LocalCache.IMG_URL_PREFIX)) {
                        String name = rawUrl.substring(LocalCache.IMG_URL_PREFIX.length());
                        int qIdx = name.indexOf('?');
                        if (qIdx >= 0) name = name.substring(0, qIdx);
                        File f = localCache.resolveInterceptedImage(name);
                        if (f != null) {
                            try {
                                String mime = LocalCache.mimeFromFileName(f.getName());
                                return new WebResourceResponse(mime, null, new BufferedInputStream(new FileInputStream(f)));
                            } catch (Exception ignored) {
                            }
                        }
                    }
                }
                return super.shouldInterceptRequest(view, request);
            }
        });
        webView.addJavascriptInterface(new NativeBridge(), "AndroidBridge");

        setContentView(webView);
        registerNetworkWatcher();
        webView.loadUrl("file:///android_asset/ui/index.html");
    }

    private void registerNetworkWatcher() {
        if (Build.VERSION.SDK_INT < Build.VERSION_CODES.N) return;
        try {
            connectivityManager = (ConnectivityManager) getSystemService(Context.CONNECTIVITY_SERVICE);
            if (connectivityManager == null) return;
            Network cur = connectivityManager.getActiveNetwork();
            lastActiveNetHandle = cur != null ? cur.getNetworkHandle() : -1L;
            netCallbackRegisteredAtMs = System.currentTimeMillis();
            networkCallback = new ConnectivityManager.NetworkCallback() {
                @Override
                public void onAvailable(Network network) {
                    if (network == null) return;
                    long handle = network.getNetworkHandle();
                    long prev = lastActiveNetHandle;
                    lastActiveNetHandle = handle;
                    if (System.currentTimeMillis() - netCallbackRegisteredAtMs < 1500L && prev == handle) {
                        return;
                    }
                    if (prev != handle && apiClient != null && apiClient.isPaired()) {
                        apiClient.onNetworkChanged();
                    }
                }

                @Override
                public void onLost(Network network) {
                    if (network == null) return;
                    if (network.getNetworkHandle() == lastActiveNetHandle) {
                        lastActiveNetHandle = -1L;
                        if (apiClient != null && apiClient.isPaired()) {
                            apiClient.onNetworkChanged();
                        }
                    }
                }
            };
            connectivityManager.registerDefaultNetworkCallback(networkCallback);
        } catch (Exception ignored) {
        }
    }

    @Override
    protected void onStop() {
        hasPaused = true;
        boolean keepAlive = voiceSpeaker != null && voiceSpeaker.isVoiceModeEnabled()
                && apiClient != null && apiClient.isPaired();
        if (keepAlive) {
            // Keep SSE & native VoiceSpeaker alive while locked / backgrounded
            voiceSpeaker.ensureServiceIfEnabled();
        } else if (apiClient != null && apiClient.isPaired()) {
            apiClient.onBackgrounded();
        }
        super.onStop();
    }

    @Override
    protected void onResume() {
        super.onResume();
        if (hasPaused) {
            hasPaused = false;
            if (apiClient != null && apiClient.isPaired()) {
                if (voiceSpeaker != null && voiceSpeaker.isVoiceModeEnabled()) {
                    apiClient.ensureSseAlive();
                    voiceSpeaker.ensureServiceIfEnabled();
                    emitJs("__onVoiceState", voiceSpeaker.getStateJson().toString());
                } else {
                    apiClient.wakeUpNow();
                }
                emitJs("__onAppResume");
            }
        }
    }

    @Override
    protected void onDestroy() {
        if (connectivityManager != null && networkCallback != null) {
            try {
                connectivityManager.unregisterNetworkCallback(networkCallback);
            } catch (Exception ignored) {
            }
            networkCallback = null;
        }
        if (voiceSpeaker != null) {
            voiceSpeaker.destroy();
        }
        apiClient.stopSse();
        pool.shutdownNow();
        imgPool.shutdownNow();
        if (webView != null) {
            webView.destroy();
        }
        super.onDestroy();
    }

    private void requestNotificationPermissionIfNeeded() {
        if (Build.VERSION.SDK_INT >= 33) {
            try {
                if (checkSelfPermission("android.permission.POST_NOTIFICATIONS") != PackageManager.PERMISSION_GRANTED) {
                    requestPermissions(new String[]{"android.permission.POST_NOTIFICATIONS"}, REQ_NOTIF_PERM);
                }
            } catch (Exception ignored) {
            }
        }
    }

    @Override
    public void onBackPressed() {
        evalJs("window.__onAndroidBack ? window.__onAndroidBack() : false", res -> {
            if (!"true".equals(res)) {
                super.onBackPressed();
            }
        });
    }

    private void evalJs(String js) {
        evalJs(js, null);
    }

    private void evalJs(String js, android.webkit.ValueCallback<String> cb) {
        runOnUiThread(() -> {
            if (webView != null) {
                webView.evaluateJavascript(js, cb);
            }
        });
    }

    private void emitJs(String fnName, Object... jsonReadyArgs) {
        StringBuilder sb = new StringBuilder();
        sb.append("if(window.").append(fnName).append("){window.").append(fnName).append('(');
        for (int i = 0; i < jsonReadyArgs.length; i++) {
            if (i > 0) sb.append(',');
            Object arg = jsonReadyArgs[i];
            if (arg == null) {
                sb.append("null");
            } else if (arg instanceof Boolean || arg instanceof Number) {
                sb.append(arg.toString());
            } else {
                sb.append(JSONObject.quote(arg.toString()));
            }
        }
        sb.append(");}");
        evalJs(sb.toString());
    }

    @Override
    protected void onActivityResult(int requestCode, int resultCode, Intent data) {
        super.onActivityResult(requestCode, resultCode, data);
        if (requestCode == REQ_QR_SCAN && resultCode == RESULT_OK && data != null) {
            String qr = data.getStringExtra(QrScanActivity.EXTRA_QR_RESULT);
            if (qr != null && !qr.isEmpty()) {
                emitJs("__onQrScanned", qr);
            }
        } else if (requestCode == REQ_PICK_FILE && resultCode == RESULT_OK && data != null) {
            Uri uri = data.getData();
            if (uri != null) {
                String cid = pendingUploadConvId;
                if (cid == null || cid.isEmpty()) {
                    cid = getSharedPreferences("aiteam_ui_state", MODE_PRIVATE).getString("pending_upload_conv_id", "");
                }
                handlePickedFile(uri, cid);
            }
        } else if (requestCode == REQ_PICK_QR_IMAGE && resultCode == RESULT_OK && data != null) {
            Uri uri = data.getData();
            if (uri != null) {
                handlePickedQrImage(uri);
            }
        }
    }

    private void handlePickedQrImage(Uri uri) {
        runOnUiThread(() -> Toast.makeText(MainActivity.this, "正在识别图片中的二维码…", Toast.LENGTH_SHORT).show());
        pool.execute(() -> {
            String qr = QrImageDecoder.decodeFromUri(MainActivity.this, uri);
            if (!qr.isEmpty()) {
                emitJs("__onQrScanned", qr);
            } else {
                runOnUiThread(() -> Toast.makeText(
                        MainActivity.this,
                        "未在所选图片中识别到二维码，可截图放大二维码后重试",
                        Toast.LENGTH_LONG
                ).show());
            }
        });
    }

    private void handlePickedFile(Uri uri, String convId) {
        if (convId == null || convId.trim().isEmpty()) {
            emitJs("__onFileUploaded", false, "未选中对话，请先打开一个对话后再上传文件");
            return;
        }
        lastPickedUploadUri = uri;
        lastPickedUploadConvId = convId;
        final String clientUpId = "up_" + uploadSeq.incrementAndGet() + "_" + System.currentTimeMillis();
        final ApiClient.UploadHandle handle = new ApiClient.UploadHandle(clientUpId, convId);
        activeUploads.put(clientUpId, handle);

        pool.execute(() -> {
            String name = queryDisplayName(uri);
            long knownSize = queryFileSize(uri);
            try {
                if (knownSize > 100L * 1024L * 1024L) {
                    emitJs("__onUploadProgress", clientUpId, name, 0, knownSize, 0, "error", "单个附件不能超过 100 MB");
                    emitJs("__onFileUploaded", false, "单个附件不能超过 100 MB", clientUpId);
                    return;
                }
                ApiClient.HttpResult r = apiClient.uploadFileChunked(
                        uri, name, knownSize, convId, handle,
                        (sent, total, bps, phase, detail) ->
                                emitJs("__onUploadProgress", clientUpId, name, sent, total, bps, phase, detail)
                );
                if (handle.cancelled.get() || "CANCELLED".equals(r.error)) {
                    emitJs("__onUploadProgress", clientUpId, name, 0, knownSize, 0, "cancelled", "已取消上传");
                    return;
                }
                if (r.code == 200) {
                    long finSize = knownSize > 0 ? knownSize : 0L;
                    try {
                        JSONObject j = new JSONObject(r.bodyText());
                        if (j.optLong("size", 0L) > 0) finSize = j.optLong("size");
                    } catch (Exception ignored) {
                    }
                    emitJs("__onUploadProgress", clientUpId, name, finSize, finSize, 0, "done", "上传完成");
                    emitJs("__onFileUploaded", true, r.bodyText(), clientUpId);
                } else {
                    String err = (r.error != null && !r.error.isEmpty()) ? r.error : r.bodyText();
                    if (err == null || err.isEmpty()) err = "HTTP " + r.code;
                    emitJs("__onUploadProgress", clientUpId, name, 0, knownSize, 0, "error", err);
                    emitJs("__onFileUploaded", false, err, clientUpId);
                }
            } catch (Exception e) {
                if (handle.cancelled.get()) {
                    emitJs("__onUploadProgress", clientUpId, name, 0, knownSize, 0, "cancelled", "已取消上传");
                } else {
                    String msg = e.getMessage() != null ? e.getMessage() : "上传失败";
                    emitJs("__onUploadProgress", clientUpId, name, 0, knownSize, 0, "error", msg);
                    emitJs("__onFileUploaded", false, msg, clientUpId);
                }
            } finally {
                activeUploads.remove(clientUpId);
            }
        });
    }

    private long queryFileSize(Uri uri) {
        try (Cursor c = getContentResolver().query(uri, null, null, null, null)) {
            if (c != null && c.moveToFirst()) {
                int idx = c.getColumnIndex(OpenableColumns.SIZE);
                if (idx >= 0 && !c.isNull(idx)) {
                    long sz = c.getLong(idx);
                    if (sz > 0) return sz;
                }
            }
        } catch (Exception ignored) {
        }
        try (AssetFileDescriptor afd = getContentResolver().openAssetFileDescriptor(uri, "r")) {
            if (afd != null && afd.getLength() > 0) {
                return afd.getLength();
            }
        } catch (Exception ignored) {
        }
        return -1L;
    }

    private String queryDisplayName(Uri uri) {
        String name = "upload_" + System.currentTimeMillis();
        try (Cursor c = getContentResolver().query(uri, null, null, null, null)) {
            if (c != null && c.moveToFirst()) {
                int idx = c.getColumnIndex(OpenableColumns.DISPLAY_NAME);
                if (idx >= 0) {
                    String s = c.getString(idx);
                    if (s != null && !s.trim().isEmpty()) name = s.trim();
                }
            }
        } catch (Exception ignored) {
        }
        return name;
    }

    public final class NativeBridge {
        @JavascriptInterface
        public String getDeviceIdentity() {
            return identity.toDeviceInfoJson().toString();
        }

        @JavascriptInterface
        public String getSavedHost() {
            return apiClient.getSavedHostJson().toString();
        }

        @JavascriptInterface
        public void openQrScanner() {
            runOnUiThread(() -> startActivityForResult(new Intent(MainActivity.this, QrScanActivity.class), REQ_QR_SCAN));
        }

        @JavascriptInterface
        public void pickQrFromImage() {
            runOnUiThread(() -> {
                Intent i = new Intent(Intent.ACTION_GET_CONTENT);
                i.setType("image/*");
                i.addCategory(Intent.CATEGORY_OPENABLE);
                startActivityForResult(Intent.createChooser(i, "选择包含配对二维码的图片"), REQ_PICK_QR_IMAGE);
            });
        }

        @JavascriptInterface
        public void startPairing(String payloadJson) {
            pool.execute(() -> apiClient.pairWithPayload(payloadJson, (status, message, info) -> {
                JSONObject ev = new JSONObject();
                try {
                    ev.put("status", status);
                    ev.put("message", message);
                    if (info != null) ev.put("info", info);
                } catch (Exception ignored) {
                }
                emitJs("__onPairProgress", ev.toString());
            }));
        }

        @JavascriptInterface
        public void apiRequest(String reqId, String method, String route, String bodyJson) {
            pool.execute(() -> {
                byte[] body = (bodyJson != null && !bodyJson.isEmpty())
                        ? bodyJson.getBytes(StandardCharsets.UTF_8) : null;
                boolean allowPostRetry = false;
                if ("POST".equalsIgnoreCase(method)) {
                    String rStr = route == null ? "" : route;
                    allowPostRetry = (bodyJson != null && bodyJson.contains("\"client_msg_id\""))
                            || rStr.endsWith("/stop")
                            || rStr.contains("/queue/")
                            || rStr.equals("api/external/open")
                            || rStr.startsWith("api/employees/")
                            || rStr.startsWith("api/interactions/");
                }
                int timeoutMs = route != null && route.startsWith("api/employees/") && route.endsWith("/quota")
                        ? 65000 : 25000;
                ApiClient.HttpResult r = apiClient.signedRequest(method, route, body, null, timeoutMs, allowPostRetry);
                JSONObject out = new JSONObject();
                try {
                    out.put("code", r.code);
                    out.put("body", r.bodyText());
                    out.put("error", r.error != null ? r.error : "");
                    out.put("mode", apiClient.getActiveMode());
                } catch (Exception ignored) {
                }
                emitJs("__onApiResult", reqId, out.toString());
            });
        }

        @JavascriptInterface
        public void connectStream() {
            apiClient.startSse(sseListener);
        }

        @JavascriptInterface
        public void disconnectStream() {
            apiClient.stopSse();
        }

        @JavascriptInterface
        public void pickFileToUpload(String convId) {
            pendingUploadConvId = convId == null ? "" : convId;
            SharedPreferences sp = getSharedPreferences("aiteam_ui_state", MODE_PRIVATE);
            sp.edit().putString("pending_upload_conv_id", pendingUploadConvId).apply();
            runOnUiThread(() -> {
                Intent i = new Intent(Intent.ACTION_GET_CONTENT);
                i.setType("*/*");
                i.addCategory(Intent.CATEGORY_OPENABLE);
                startActivityForResult(Intent.createChooser(i, "选择要发送给电脑 AI 的文件"), REQ_PICK_FILE);
            });
        }

        @JavascriptInterface
        public void cancelUpload(String uploadId) {
            if (uploadId == null || uploadId.isEmpty()) {
                for (ApiClient.UploadHandle h : activeUploads.values()) {
                    h.cancel();
                    if (!h.serverUploadId.isEmpty()) {
                        apiClient.sendCancelUploadBestEffort(h.convId, h.serverUploadId);
                    }
                }
                return;
            }
            ApiClient.UploadHandle h = activeUploads.get(uploadId);
            if (h != null) {
                h.cancel();
                if (!h.serverUploadId.isEmpty()) {
                    apiClient.sendCancelUploadBestEffort(h.convId, h.serverUploadId);
                }
            }
        }

        @JavascriptInterface
        public void retryLastUpload() {
            Uri uri = lastPickedUploadUri;
            String cid = lastPickedUploadConvId;
            if (uri == null || cid == null || cid.isEmpty()) {
                runOnUiThread(() -> Toast.makeText(MainActivity.this, "请重新选择要上传的文件", Toast.LENGTH_SHORT).show());
                return;
            }
            handlePickedFile(uri, cid);
        }

        @JavascriptInterface
        public String readCacheText(String key) {
            return localCache != null ? localCache.readText(key) : "";
        }

        @JavascriptInterface
        public void writeCacheText(String key, String content) {
            if (localCache == null) return;
            pool.execute(() -> localCache.writeText(key, content));
        }

        @JavascriptInterface
        public String getUiPref(String key) {
            if (key == null || key.isEmpty()) return "";
            try {
                return getSharedPreferences("aiteam_ui_prefs", MODE_PRIVATE).getString(key, "");
            } catch (Exception ignored) {
                return "";
            }
        }

        @JavascriptInterface
        public void setUiPref(String key, String value) {
            if (key == null || key.isEmpty()) return;
            try {
                getSharedPreferences("aiteam_ui_prefs", MODE_PRIVATE)
                    .edit()
                    .putString(key, value == null ? "" : value)
                    .apply();
            } catch (Exception ignored) {
            }
        }

        @JavascriptInterface
        public String getCachedImageUrl(String remotePath, String convId) {
            return localCache != null ? localCache.getCachedImageUrl(convId, remotePath) : "";
        }

        @JavascriptInterface
        public String getCachedFullImageUrl(String remotePath, String convId) {
            return localCache != null ? localCache.getCachedFullImageUrl(convId, remotePath) : "";
        }

        @JavascriptInterface
        public String readCachedImageDataUri(String remotePath, String convId) {
            return localCache != null ? localCache.readCachedImageAsDataUri(convId, remotePath) : "";
        }

        @JavascriptInterface
        public String getCacheStats() {
            return localCache != null ? localCache.getStatsJson().toString() : "{}";
        }

        @JavascriptInterface
        public void clearLocalCache() {
            if (localCache != null) {
                localCache.clearAll();
            }
            runOnUiThread(() -> Toast.makeText(MainActivity.this, "已清理本地消息与图片缓存", Toast.LENGTH_SHORT).show());
        }

        @JavascriptInterface
        public void fetchAuthImage(String reqId, String remotePath, String convId) {
            imgPool.execute(() -> {
                ApiClient.ImageFetchResult res = apiClient.fetchImageToCacheEx(localCache, remotePath, convId, true, false);
                emitJs("__onImageFetched", reqId, res.url, res.code, res.error);
            });
        }

        @JavascriptInterface
        public void fetchAuthImageFull(String reqId, String remotePath, String convId, boolean forceRefresh) {
            imgPool.execute(() -> {
                ApiClient.ImageFetchResult res = apiClient.fetchImageToCacheEx(localCache, remotePath, convId, false, forceRefresh);
                emitJs("__onImageFetched", reqId, res.url, res.code, res.error);
            });
        }

        @JavascriptInterface
        public void fetchAuthImageForce(String reqId, String remotePath, String convId) {
            fetchAuthImageFull(reqId, remotePath, convId, true);
        }

        @JavascriptInterface
        public void downloadFile(String remotePath, String convId) {
            handleFileAction(remotePath, convId, "save");
        }

        @JavascriptInterface
        public void handleFileAction(String remotePath, String convId, String action) {
            final String act = action == null ? "save" : action;
            final boolean toGallery = "save_image".equals(act) || "share_image".equals(act);
            String cleanName = remotePath == null ? "文件" : remotePath.replace('\\', '/');
            if (cleanName.contains("/")) cleanName = cleanName.substring(cleanName.lastIndexOf('/') + 1);
            cleanName = cleanName.replace(">", "").replace("<", "").trim();
            final String dispName = cleanName.isEmpty() ? "文件" : cleanName;

            pool.execute(() -> {
                emitJs("__onDownloadProgress", dispName, 0, -1, "start");
                try {
                    ApiClient.DownloadResult res = apiClient.downloadFile(remotePath, convId, toGallery, (done, total) ->
                            emitJs("__onDownloadProgress", dispName, done, total, "progress"), localCache);
                    emitJs("__onDownloadProgress", res.fileName, res.bytes, res.bytes, "done");
                    runOnUiThread(() -> {
                        if ("open".equals(act) && res.contentUri != null && "content".equals(res.contentUri.getScheme())) {
                            try {
                                Intent view = new Intent(Intent.ACTION_VIEW);
                                view.setDataAndType(res.contentUri, res.mime);
                                view.addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION | Intent.FLAG_ACTIVITY_NEW_TASK);
                                startActivity(Intent.createChooser(view, "打开 " + res.fileName));
                                return;
                            } catch (Exception ignored) {
                            }
                        } else if (("share".equals(act) || "share_image".equals(act))
                                && res.contentUri != null && "content".equals(res.contentUri.getScheme())) {
                            try {
                                Intent share = new Intent(Intent.ACTION_SEND);
                                share.setType(res.mime);
                                share.putExtra(Intent.EXTRA_STREAM, res.contentUri);
                                share.addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION);
                                startActivity(Intent.createChooser(share, "分享 " + res.fileName));
                                return;
                            } catch (Exception ignored) {
                            }
                        }
                        Toast.makeText(MainActivity.this, "已保存到 " + res.displayPath, Toast.LENGTH_LONG).show();
                    });
                } catch (Exception e) {
                    emitJs("__onDownloadProgress", dispName, 0, 0, "error");
                    runOnUiThread(() -> Toast.makeText(MainActivity.this, "下载失败：" + e.getMessage(), Toast.LENGTH_LONG).show());
                }
            });
        }

        @JavascriptInterface
        public void copyToClipboard(String text) {
            runOnUiThread(() -> {
                ClipboardManager cm = (ClipboardManager) getSystemService(Context.CLIPBOARD_SERVICE);
                if (cm != null) {
                    cm.setPrimaryClip(ClipData.newPlainText("AI员工群", text));
                    Toast.makeText(MainActivity.this, "已复制", Toast.LENGTH_SHORT).show();
                }
            });
        }

        @JavascriptInterface
        public void showToast(String msg) {
            runOnUiThread(() -> Toast.makeText(MainActivity.this, msg, Toast.LENGTH_SHORT).show());
        }

        @JavascriptInterface
        public void hapticTick() {
            runOnUiThread(() -> {
                if (webView != null) {
                    webView.performHapticFeedback(HapticFeedbackConstants.LONG_PRESS);
                }
            });
        }

        @JavascriptInterface
        public String getVoiceConfig() {
            return voiceSpeaker != null ? voiceSpeaker.getStateJson().toString() : "{}";
        }

        @JavascriptInterface
        public void setVoiceConfig(boolean enabled, String voice, String rate, String engine) {
            if (enabled) {
                runOnUiThread(() -> requestNotificationPermissionIfNeeded());
            }
            if (voiceSpeaker != null) {
                voiceSpeaker.setConfig(enabled, voice, rate, engine);
            }
        }

        @JavascriptInterface
        public void setActiveConvForVoice(String convId) {
            if (voiceSpeaker != null) {
                voiceSpeaker.setActiveConvId(convId);
            }
        }

        @JavascriptInterface
        public void seedVoiceBaseline(String convId, String msgIdsJson) {
            if (voiceSpeaker != null) {
                voiceSpeaker.seedBaseline(convId, msgIdsJson);
            }
        }

        @JavascriptInterface
        public void notifyVoiceTurnDispatched(String convId, String existingMsgIdsJson) {
            if (voiceSpeaker != null) {
                voiceSpeaker.notifyTurnDispatched(convId, existingMsgIdsJson);
            }
        }

        @JavascriptInterface
        public void syncVoiceMessageSnapshot(String convId, String msgId, String status, String content) {
            if (voiceSpeaker != null) {
                voiceSpeaker.onMessageSnapshot(convId, msgId, status, content);
            }
        }

        @JavascriptInterface
        public void interruptVoiceForNewTurn() {
            if (voiceSpeaker != null) {
                voiceSpeaker.interruptForNewTurn();
            }
        }

        @JavascriptInterface
        public void stopVoicePlayback() {
            if (voiceSpeaker != null) {
                voiceSpeaker.stopPlayback();
            }
        }

        @JavascriptInterface
        public void speakMessage(String msgId, String rawContent) {
            if (voiceSpeaker != null) {
                voiceSpeaker.speakMessageManual(msgId, rawContent);
            }
        }

        @JavascriptInterface
        public void unpairHost() {
            if (voiceSpeaker != null) {
                voiceSpeaker.setConfig(false, "", "", "");
            }
            apiClient.clearHost();
            if (localCache != null) {
                localCache.clearAll();
            }
        }
    }
}
