package com.aiteam.workbench;

import android.app.Notification;
import android.app.NotificationChannel;
import android.app.NotificationManager;
import android.app.PendingIntent;
import android.content.Context;
import android.content.Intent;
import android.content.SharedPreferences;
import android.content.pm.PackageManager;
import android.graphics.Bitmap;
import android.graphics.BitmapFactory;
import android.os.Build;

import org.json.JSONObject;

import java.util.Iterator;
import java.util.LinkedHashSet;
import java.util.concurrent.ConcurrentHashMap;
import java.util.regex.Matcher;
import java.util.regex.Pattern;

/**
 * Native Android completion & interaction push notifier.
 * Decodes SSE events directly in Java so notifications fire reliably even when
 * the app is backgrounded or the screen is locked and WebView JS is paused.
 */
public final class ReplyNotifier {
    public static final String CHANNEL_ID = "aiteam_reply_alerts_v1";
    public static final String ACTION_OPEN_CONV = "com.aiteam.workbench.OPEN_CONV";
    public static final String EXTRA_CONV_ID = "open_conv_id";

    private static final String PREFS = "aiteam_notify_prefs";
    private static final int BASE_NOTIF_ID = 5200;
    private static final int MAX_NOTIFIED_CACHE = 160;

    private static final Pattern FULL_HDR_RE = Pattern.compile(
            "(?m)^\\s*(?:\\*\\*)?[\\[【]\\s*完整回复\\s*[\\]】](?:\\*\\*)?\\s*[:：]?\\s*"
    );
    private static final Pattern VOICE_HDR_RE = Pattern.compile(
            "^\\s*(?:\\*\\*)?[\\[【]\\s*语音播报\\s*[\\]】](?:\\*\\*)?\\s*[:：]?\\s*"
    );
    private static final Pattern CODE_BLOCK_RE = Pattern.compile("```[\\s\\S]*?```");
    private static final Pattern MD_LINK_RE = Pattern.compile("!?\\[([^\\]]+)\\]\\([^)]+\\)");

    private final Context ctx;
    private final SharedPreferences prefs;
    private final NotificationManager nm;

    private volatile boolean enabled;
    private volatile boolean foreground = true;
    private volatile String currentView = "home"; // "home" | "chat" | "pair"
    private volatile String currentConvId = "";

    private final ConcurrentHashMap<String, String> runningConvs = new ConcurrentHashMap<>();
    private final LinkedHashSet<String> notifiedIds = new LinkedHashSet<>();
    private volatile Bitmap largeIconCache = null;

    public ReplyNotifier(Context context) {
        this.ctx = context.getApplicationContext();
        this.prefs = this.ctx.getSharedPreferences(PREFS, Context.MODE_PRIVATE);
        this.nm = (NotificationManager) this.ctx.getSystemService(Context.NOTIFICATION_SERVICE);
        this.enabled = prefs.getBoolean("enabled", true);
        ensureChannel();
    }

    public boolean isEnabled() {
        return enabled;
    }

    public boolean hasPermission() {
        if (Build.VERSION.SDK_INT < 33) return true;
        try {
            return ctx.checkSelfPermission("android.permission.POST_NOTIFICATIONS") == PackageManager.PERMISSION_GRANTED;
        } catch (Exception ignored) {
            return true;
        }
    }

    public boolean hasPromptedPermission() {
        return prefs.getBoolean("perm_prompted", false);
    }

    public void markPermissionPrompted() {
        prefs.edit().putBoolean("perm_prompted", true).apply();
    }

    public void setConfig(boolean enabled) {
        this.enabled = enabled;
        prefs.edit().putBoolean("enabled", enabled).apply();
    }

    public JSONObject getConfigJson() {
        JSONObject obj = new JSONObject();
        try {
            obj.put("enabled", enabled);
            obj.put("perm_granted", hasPermission());
        } catch (Exception ignored) {
        }
        return obj;
    }

    public void setForeground(boolean fg) {
        this.foreground = fg;
        if (fg && "chat".equals(currentView) && currentConvId != null && !currentConvId.isEmpty()) {
            cancelForConversation(currentConvId);
        }
    }

    public void setUiContext(String viewName, String convId) {
        this.currentView = viewName == null ? "home" : viewName;
        this.currentConvId = convId == null ? "" : convId;
        if (foreground && "chat".equals(this.currentView) && !this.currentConvId.isEmpty()) {
            cancelForConversation(this.currentConvId);
        }
    }

    public void onSseEvent(String eventType, String jsonData) {
        if (eventType == null || jsonData == null || jsonData.isEmpty()) return;
        try {
            if ("message_start".equals(eventType)) {
                JSONObject data = new JSONObject(jsonData);
                String cid = data.optString("conversation_id", "");
                String title = data.optString("conv_title", "");
                JSONObject msg = data.optJSONObject("message");
                if (!cid.isEmpty() && msg != null && "agent".equals(msg.optString("sender_type"))) {
                    runningConvs.put(cid, title);
                }
                return;
            }

            if ("conv_read".equals(eventType)) {
                JSONObject data = new JSONObject(jsonData);
                String cid = data.optString("conversation_id", "");
                if (!cid.isEmpty()) {
                    cancelForConversation(cid);
                }
                return;
            }

            if ("batch_done".equals(eventType)) {
                JSONObject data = new JSONObject(jsonData);
                String cid = data.optString("conversation_id", "");
                if (!cid.isEmpty()) {
                    runningConvs.remove(cid);
                }
                return;
            }

            if ("message_done".equals(eventType)) {
                JSONObject data = new JSONObject(jsonData);
                String cid = data.optString("conversation_id", "");
                JSONObject msg = data.optJSONObject("message");
                if (msg == null) return;
                String senderType = msg.optString("sender_type", "");
                String status = msg.optString("status", "");
                String msgId = msg.optString("id", "");
                if (!"agent".equals(senderType)) return;
                if (!"done".equals(status) && !"error".equals(status)) return;

                String rawContent = msg.optString("content", "").trim();
                if (rawContent.isEmpty()
                        || "（无回复内容）".equals(rawContent)
                        || "（已停止生成）".equals(rawContent)
                        || "（已在处理中途接收实时插话）".equals(rawContent)
                        || "No response requested.".equals(rawContent)) {
                    return;
                }

                if (!enabled || !hasPermission()) return;
                if (isViewingSameInForeground(cid)) return;
                if (!markNotifiedOnce("msg:" + msgId)) return;

                String senderName = msg.optString("sender_name", "AI 员工");
                String convTitle = data.optString("conv_title", "").trim();
                if (convTitle.isEmpty()) {
                    String cached = runningConvs.get(cid);
                    if (cached != null) convTitle = cached;
                }
                String summary = data.optString("summary", "").trim();
                if (summary.isEmpty()) {
                    summary = cleanPreview(rawContent);
                }
                if (summary.isEmpty()) summary = "点击查看回复内容";

                String title;
                if ("error".equals(status)) {
                    title = convTitle.isEmpty() ? (senderName + " 回复出错") : (senderName + " 回复出错 · " + convTitle);
                } else {
                    title = convTitle.isEmpty() ? (senderName + " 回复完成") : (senderName + " 回复完成 · " + convTitle);
                }
                postAlert(cid, title, summary, "error".equals(status));
                return;
            }

            if ("interaction_request".equals(eventType)) {
                JSONObject data = new JSONObject(jsonData);
                JSONObject ix = data.optJSONObject("interaction");
                if (ix == null) return;
                String ixId = ix.optString("id", "");
                String cid = ix.optString("conversation_id", data.optString("conversation_id", ""));
                if (!enabled || !hasPermission()) return;
                if (isViewingSameInForeground(cid)) return;
                if (!markNotifiedOnce("ix:" + ixId)) return;

                String empName = ix.optString("employee_name", "AI 员工");
                String convTitle = ix.optString("conversation_title", "").trim();
                String qTitle = ix.optString("title", "等待你的确认").trim();
                String title = convTitle.isEmpty() ? (empName + " 等待你确认") : (empName + " 等待确认 · " + convTitle);
                postAlert(cid, title, qTitle, false);
            }
        } catch (Exception ignored) {
        }
    }

    private boolean isViewingSameInForeground(String convId) {
        return foreground
                && "chat".equals(currentView)
                && convId != null
                && !convId.isEmpty()
                && convId.equals(currentConvId);
    }

    private boolean markNotifiedOnce(String key) {
        if (key == null || key.isEmpty()) return true;
        synchronized (notifiedIds) {
            if (notifiedIds.contains(key)) return false;
            notifiedIds.add(key);
            while (notifiedIds.size() > MAX_NOTIFIED_CACHE) {
                Iterator<String> it = notifiedIds.iterator();
                if (it.hasNext()) {
                    it.next();
                    it.remove();
                } else {
                    break;
                }
            }
            return true;
        }
    }

    private int notifIdForConv(String convId) {
        if (convId == null || convId.isEmpty()) return BASE_NOTIF_ID;
        return BASE_NOTIF_ID + (convId.hashCode() & 0x3FFF);
    }

    public void cancelForConversation(String convId) {
        if (nm == null || convId == null || convId.isEmpty()) return;
        try {
            nm.cancel(notifIdForConv(convId));
        } catch (Exception ignored) {
        }
    }

    public void cancelAll() {
        runningConvs.clear();
        if (nm == null) return;
        try {
            nm.cancelAll();
        } catch (Exception ignored) {
        }
    }

    private void ensureChannel() {
        if (nm == null || Build.VERSION.SDK_INT < Build.VERSION_CODES.O) return;
        try {
            NotificationChannel ch = new NotificationChannel(
                    CHANNEL_ID,
                    "AI 回复完成通知",
                    NotificationManager.IMPORTANCE_HIGH
            );
            ch.setDescription("AI 员工完成回复或需要你确认时弹出手机消息提示");
            ch.setShowBadge(true);
            ch.enableVibration(true);
            ch.setVibrationPattern(new long[]{0, 140, 80, 140});
            ch.setLockscreenVisibility(Notification.VISIBILITY_PUBLIC);
            nm.createNotificationChannel(ch);
        } catch (Exception ignored) {
        }
    }

    private Bitmap getLargeIcon() {
        Bitmap cached = largeIconCache;
        if (cached != null) return cached;
        try {
            Bitmap bm = BitmapFactory.decodeResource(ctx.getResources(), R.mipmap.ic_launcher);
            if (bm != null) {
                largeIconCache = bm;
                return bm;
            }
        } catch (Exception ignored) {
        }
        return null;
    }

    private void postAlert(String convId, String title, String body, boolean isErr) {
        if (nm == null) return;
        ensureChannel();
        int nid = notifIdForConv(convId);

        int piFlags = PendingIntent.FLAG_UPDATE_CURRENT;
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.M) {
            piFlags |= PendingIntent.FLAG_IMMUTABLE;
        }
        Intent openIntent = new Intent(ctx, MainActivity.class);
        openIntent.setAction(ACTION_OPEN_CONV);
        openIntent.putExtra(EXTRA_CONV_ID, convId == null ? "" : convId);
        openIntent.setFlags(Intent.FLAG_ACTIVITY_SINGLE_TOP | Intent.FLAG_ACTIVITY_CLEAR_TOP | Intent.FLAG_ACTIVITY_NEW_TASK);
        PendingIntent pi = PendingIntent.getActivity(ctx, nid, openIntent, piFlags);

        Notification.Builder nb = Build.VERSION.SDK_INT >= Build.VERSION_CODES.O
                ? new Notification.Builder(ctx, CHANNEL_ID)
                : new Notification.Builder(ctx);

        nb.setSmallIcon(android.R.drawable.stat_notify_chat)
                .setContentTitle(title)
                .setContentText(body)
                .setStyle(new Notification.BigTextStyle().bigText(body))
                .setContentIntent(pi)
                .setAutoCancel(true)
                .setWhen(System.currentTimeMillis())
                .setShowWhen(true)
                .setColor(isErr ? 0xFFDC2626 : 0xFF07C160)
                .setCategory(Notification.CATEGORY_MESSAGE)
                .setVisibility(Notification.VISIBILITY_PUBLIC);

        if (Build.VERSION.SDK_INT < Build.VERSION_CODES.O) {
            nb.setPriority(Notification.PRIORITY_HIGH);
            nb.setDefaults(Notification.DEFAULT_ALL);
        }
        Bitmap large = getLargeIcon();
        if (large != null) {
            nb.setLargeIcon(large);
        }

        try {
            nm.notify(nid, nb.build());
        } catch (Exception ignored) {
        }
    }

    private static String cleanPreview(String raw) {
        if (raw == null) return "";
        String s = raw.trim();
        if (s.isEmpty()) return "";
        Matcher mf = FULL_HDR_RE.matcher(s);
        if (mf.find()) {
            String after = s.substring(mf.end()).trim();
            if (!after.isEmpty()) s = after;
        } else {
            s = VOICE_HDR_RE.matcher(s).replaceFirst("");
        }
        s = CODE_BLOCK_RE.matcher(s).replaceAll(" [代码] ");
        s = MD_LINK_RE.matcher(s).replaceAll("$1");
        s = s.replaceAll("[#*_~>`]+", " ");
        s = s.replaceAll("\\s+", " ").trim();
        return s.length() > 140 ? (s.substring(0, 140) + "…") : s;
    }
}
