package com.aiteam.workbench;

import android.app.Notification;
import android.app.NotificationChannel;
import android.app.NotificationManager;
import android.app.PendingIntent;
import android.app.Service;
import android.content.Context;
import android.content.Intent;
import android.content.pm.ServiceInfo;
import android.os.Build;
import android.os.IBinder;
import android.os.PowerManager;

/**
 * Media-playback foreground service keeping SSE and real-time voice broadcast alive
 * when the phone screen is locked or the app is switched to the background.
 */
public final class VoiceKeepAliveService extends Service {
    public static final String CHANNEL_ID = "aiteam_voice_broadcast";
    public static final int NOTIF_ID = 4108;

    public static final String ACTION_START = "com.aiteam.workbench.VOICE_START";
    public static final String ACTION_UPDATE = "com.aiteam.workbench.VOICE_UPDATE";
    public static final String ACTION_STOP_PLAYBACK = "com.aiteam.workbench.VOICE_STOP_PLAYBACK";
    public static final String ACTION_DISABLE_MODE = "com.aiteam.workbench.VOICE_DISABLE_MODE";

    public static final String EXTRA_STATUS = "status";
    public static final String EXTRA_SPEAKING = "speaking";

    public interface ControlCallback {
        void onStopPlayback();
        void onDisableVoiceMode();
    }

    private static volatile ControlCallback sCallback = null;
    private static volatile boolean sRunning = false;

    private PowerManager.WakeLock wakeLock = null;

    public static void setControlCallback(ControlCallback cb) {
        sCallback = cb;
    }

    public static boolean isRunning() {
        return sRunning;
    }

    public static void startOrUpdate(Context ctx, String statusText, boolean speaking) {
        if (ctx == null) return;
        Context app = ctx.getApplicationContext();
        Intent i = new Intent(app, VoiceKeepAliveService.class);
        i.setAction(sRunning ? ACTION_UPDATE : ACTION_START);
        i.putExtra(EXTRA_STATUS, statusText == null ? "朗读模式已开启 · 等待 AI 回复…" : statusText);
        i.putExtra(EXTRA_SPEAKING, speaking);
        try {
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
                app.startForegroundService(i);
            } else {
                app.startService(i);
            }
        } catch (Exception ignored) {
        }
    }

    public static void stopService(Context ctx) {
        if (ctx == null) return;
        Context app = ctx.getApplicationContext();
        try {
            app.stopService(new Intent(app, VoiceKeepAliveService.class));
        } catch (Exception ignored) {
        }
    }

    @Override
    public void onCreate() {
        super.onCreate();
        ensureChannel();
        acquireWakeLock();
    }

    @Override
    public int onStartCommand(Intent intent, int flags, int startId) {
        String action = intent != null ? intent.getAction() : ACTION_START;

        if (ACTION_STOP_PLAYBACK.equals(action)) {
            ControlCallback cb = sCallback;
            if (cb != null) cb.onStopPlayback();
            promoteForeground("朗读模式已开启 · 等待 AI 回复…", false);
            return START_STICKY;
        }

        if (ACTION_DISABLE_MODE.equals(action)) {
            ControlCallback cb = sCallback;
            if (cb != null) cb.onDisableVoiceMode();
            releaseWakeLock();
            sRunning = false;
            try {
                stopForeground(true);
            } catch (Exception ignored) {
            }
            stopSelf();
            return START_NOT_STICKY;
        }

        String status = intent != null ? intent.getStringExtra(EXTRA_STATUS) : null;
        if (status == null || status.trim().isEmpty()) {
            status = "朗读模式已开启 · 等待 AI 回复…";
        }
        boolean speaking = intent != null && intent.getBooleanExtra(EXTRA_SPEAKING, false);
        acquireWakeLock();
        promoteForeground(status, speaking);
        sRunning = true;
        return START_STICKY;
    }

    @Override
    public void onDestroy() {
        sRunning = false;
        releaseWakeLock();
        super.onDestroy();
    }

    @Override
    public IBinder onBind(Intent intent) {
        return null;
    }

    private void ensureChannel() {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
            NotificationManager nm = (NotificationManager) getSystemService(Context.NOTIFICATION_SERVICE);
            if (nm != null) {
                NotificationChannel ch = new NotificationChannel(
                        CHANNEL_ID,
                        "实时语音朗读",
                        NotificationManager.IMPORTANCE_LOW
                );
                ch.setDescription("开启朗读模式后在熄屏或后台保持连接并播报 AI 回复");
                ch.setShowBadge(false);
                ch.setSound(null, null);
                nm.createNotificationChannel(ch);
            }
        }
    }

    private void promoteForeground(String statusText, boolean speaking) {
        Notification notif = buildNotification(statusText, speaking);
        try {
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
                startForeground(NOTIF_ID, notif, ServiceInfo.FOREGROUND_SERVICE_TYPE_MEDIA_PLAYBACK);
            } else {
                startForeground(NOTIF_ID, notif);
            }
        } catch (Exception ignored) {
        }
    }

    private Notification buildNotification(String statusText, boolean speaking) {
        int piFlags = PendingIntent.FLAG_UPDATE_CURRENT;
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.M) {
            piFlags |= PendingIntent.FLAG_IMMUTABLE;
        }

        Intent openIntent = new Intent(this, MainActivity.class);
        openIntent.setFlags(Intent.FLAG_ACTIVITY_SINGLE_TOP | Intent.FLAG_ACTIVITY_CLEAR_TOP);
        PendingIntent contentPi = PendingIntent.getActivity(this, 1, openIntent, piFlags);

        Intent stopPlayIntent = new Intent(this, VoiceKeepAliveService.class);
        stopPlayIntent.setAction(ACTION_STOP_PLAYBACK);
        PendingIntent stopPlayPi = PendingIntent.getService(this, 2, stopPlayIntent, piFlags);

        Intent disableIntent = new Intent(this, VoiceKeepAliveService.class);
        disableIntent.setAction(ACTION_DISABLE_MODE);
        PendingIntent disablePi = PendingIntent.getService(this, 3, disableIntent, piFlags);

        Notification.Builder nb;
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
            nb = new Notification.Builder(this, CHANNEL_ID);
        } else {
            nb = new Notification.Builder(this);
        }
        nb.setSmallIcon(android.R.drawable.ic_lock_silent_mode_off)
                .setContentTitle(speaking ? "AI 员工群 · 正在语音播报" : "AI 员工群 · 朗读待命")
                .setContentText(statusText)
                .setContentIntent(contentPi)
                .setOngoing(true)
                .setOnlyAlertOnce(true)
                .setCategory(Notification.CATEGORY_TRANSPORT)
                .setVisibility(Notification.VISIBILITY_PUBLIC);

        if (speaking) {
            nb.addAction(new Notification.Action.Builder(
                    android.R.drawable.ic_media_pause,
                    "停止播报",
                    stopPlayPi
            ).build());
        }
        nb.addAction(new Notification.Action.Builder(
                android.R.drawable.ic_menu_close_clear_cancel,
                "关闭朗读",
                disablePi
        ).build());
        return nb.build();
    }

    private synchronized void acquireWakeLock() {
        try {
            if (wakeLock == null) {
                PowerManager pm = (PowerManager) getSystemService(Context.POWER_SERVICE);
                if (pm != null) {
                    wakeLock = pm.newWakeLock(PowerManager.PARTIAL_WAKE_LOCK, "AITeamWorkbench:VoiceKeepAlive");
                    wakeLock.setReferenceCounted(false);
                }
            }
            if (wakeLock != null && !wakeLock.isHeld()) {
                wakeLock.acquire(6L * 60L * 60L * 1000L);
            }
        } catch (Exception ignored) {
        }
    }

    private synchronized void releaseWakeLock() {
        try {
            if (wakeLock != null && wakeLock.isHeld()) {
                wakeLock.release();
            }
        } catch (Exception ignored) {
        }
    }
}
