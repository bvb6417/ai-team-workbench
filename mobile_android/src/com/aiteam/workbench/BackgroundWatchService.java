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
 * Lightweight low-priority foreground service that keeps the SSE connection alive while
 * the user switches to another app or locks the screen, so AI completion push notifications
 * arrive promptly. Automatically stops when returning to foreground.
 */
public final class BackgroundWatchService extends Service {
    public static final String CHANNEL_ID = "aiteam_bg_watch_v1";
    public static final int NOTIF_ID = 4112;

    public static final String ACTION_START = "com.aiteam.workbench.BG_WATCH_START";
    public static final String ACTION_UPDATE = "com.aiteam.workbench.BG_WATCH_UPDATE";
    public static final String ACTION_STOP_WATCH = "com.aiteam.workbench.BG_WATCH_STOP";

    public static final String EXTRA_STATUS = "status";
    public static final String EXTRA_BUSY = "busy";

    public interface StopCallback {
        void onUserStoppedBackgroundWatch();
    }

    private static volatile StopCallback sStopCallback = null;
    private static volatile boolean sRunning = false;

    private PowerManager.WakeLock wakeLock = null;

    public static void setStopCallback(StopCallback cb) {
        sStopCallback = cb;
    }

    public static boolean isRunning() {
        return sRunning;
    }

    public static void startOrUpdate(Context ctx, String statusText, boolean busy) {
        if (ctx == null) return;
        Context app = ctx.getApplicationContext();
        Intent i = new Intent(app, BackgroundWatchService.class);
        i.setAction(sRunning ? ACTION_UPDATE : ACTION_START);
        i.putExtra(EXTRA_STATUS, statusText == null ? "后台消息提醒已开启" : statusText);
        i.putExtra(EXTRA_BUSY, busy);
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
        sRunning = false;
        Context app = ctx.getApplicationContext();
        try {
            app.stopService(new Intent(app, BackgroundWatchService.class));
        } catch (Exception ignored) {
        }
    }

    @Override
    public void onCreate() {
        super.onCreate();
        ensureChannel();
    }

    @Override
    public int onStartCommand(Intent intent, int flags, int startId) {
        String action = intent != null ? intent.getAction() : ACTION_START;
        if (ACTION_STOP_WATCH.equals(action)) {
            StopCallback cb = sStopCallback;
            if (cb != null) cb.onUserStoppedBackgroundWatch();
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
            status = "后台消息提醒已开启 · 等待电脑端新回复";
        }
        boolean busy = intent != null && intent.getBooleanExtra(EXTRA_BUSY, false);
        if (busy) {
            acquireWakeLock();
        } else {
            releaseWakeLock();
        }
        promoteForeground(status, busy);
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
                        "后台消息提醒保活",
                        NotificationManager.IMPORTANCE_LOW
                );
                ch.setDescription("应用退到后台时保持连接，以便 AI 回复完成后及时推送手机通知");
                ch.setShowBadge(false);
                ch.setSound(null, null);
                nm.createNotificationChannel(ch);
            }
        }
    }

    private void promoteForeground(String statusText, boolean busy) {
        Notification notif = buildNotification(statusText, busy);
        try {
            if (Build.VERSION.SDK_INT >= 34) {
                startForeground(NOTIF_ID, notif, ServiceInfo.FOREGROUND_SERVICE_TYPE_DATA_SYNC);
            } else {
                startForeground(NOTIF_ID, notif);
            }
        } catch (Exception ignored) {
        }
    }

    private Notification buildNotification(String statusText, boolean busy) {
        int piFlags = PendingIntent.FLAG_UPDATE_CURRENT;
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.M) {
            piFlags |= PendingIntent.FLAG_IMMUTABLE;
        }

        Intent openIntent = new Intent(this, MainActivity.class);
        openIntent.setFlags(Intent.FLAG_ACTIVITY_SINGLE_TOP | Intent.FLAG_ACTIVITY_CLEAR_TOP);
        PendingIntent contentPi = PendingIntent.getActivity(this, 11, openIntent, piFlags);

        Intent stopIntent = new Intent(this, BackgroundWatchService.class);
        stopIntent.setAction(ACTION_STOP_WATCH);
        PendingIntent stopPi = PendingIntent.getService(this, 12, stopIntent, piFlags);

        Notification.Builder nb = Build.VERSION.SDK_INT >= Build.VERSION_CODES.O
                ? new Notification.Builder(this, CHANNEL_ID)
                : new Notification.Builder(this);

        nb.setSmallIcon(android.R.drawable.stat_notify_chat)
                .setContentTitle(busy ? "AI 员工群 · 任务运行中" : "AI 员工群 · 后台监听中")
                .setContentText(statusText)
                .setContentIntent(contentPi)
                .setOngoing(true)
                .setOnlyAlertOnce(true)
                .setColor(0xFF07C160)
                .setCategory(Notification.CATEGORY_SERVICE)
                .setVisibility(Notification.VISIBILITY_PUBLIC);

        nb.addAction(new Notification.Action.Builder(
                android.R.drawable.ic_menu_close_clear_cancel,
                "暂停提醒",
                stopPi
        ).build());
        return nb.build();
    }

    private synchronized void acquireWakeLock() {
        try {
            if (wakeLock == null) {
                PowerManager pm = (PowerManager) getSystemService(Context.POWER_SERVICE);
                if (pm != null) {
                    wakeLock = pm.newWakeLock(PowerManager.PARTIAL_WAKE_LOCK, "AITeamWorkbench:BgWatch");
                    wakeLock.setReferenceCounted(false);
                }
            }
            if (wakeLock != null && !wakeLock.isHeld()) {
                wakeLock.acquire(45L * 60L * 1000L);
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
