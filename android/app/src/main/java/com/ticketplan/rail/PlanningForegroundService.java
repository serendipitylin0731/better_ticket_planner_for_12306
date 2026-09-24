package com.ticketplan.rail;

import android.Manifest;
import android.app.Notification;
import android.app.NotificationChannel;
import android.app.NotificationManager;
import android.app.PendingIntent;
import android.app.Service;
import android.content.Context;
import android.content.Intent;
import android.content.pm.PackageManager;
import android.os.Build;
import android.os.IBinder;

import java.text.SimpleDateFormat;
import java.util.Date;
import java.util.Locale;

public final class PlanningForegroundService extends Service {
    private static final String ACTION_START = "com.ticketplan.rail.START_PLANNING";
    private static final String ACTION_COMPLETE = "com.ticketplan.rail.COMPLETE_PLANNING";
    private static final String ACTION_FAIL = "com.ticketplan.rail.FAIL_PLANNING";
    private static final String EXTRA_ESTIMATED_SECONDS = "estimated_seconds";
    private static final String EXTRA_RESULT_COUNT = "result_count";
    private static final String EXTRA_ERROR_MESSAGE = "error_message";
    private static final String ACTIVE_CHANNEL = "planning_active";
    private static final String COMPLETE_CHANNEL = "planning_complete";
    private static final int ACTIVE_NOTIFICATION_ID = 2101;
    private long planningStartedAtMillis;
    private boolean terminalNotificationPosted;

    public static void start(Context context, int estimatedSeconds) {
        Intent intent = new Intent(context, PlanningForegroundService.class);
        intent.setAction(ACTION_START);
        intent.putExtra(EXTRA_ESTIMATED_SECONDS, estimatedSeconds);
        if (Build.VERSION.SDK_INT >= 26) {
            context.startForegroundService(intent);
        } else {
            context.startService(intent);
        }
    }

    public static void complete(Context context, int resultCount) {
        Intent intent = new Intent(context, PlanningForegroundService.class);
        intent.setAction(ACTION_COMPLETE);
        intent.putExtra(EXTRA_RESULT_COUNT, Math.max(0, resultCount));
        context.startService(intent);
    }

    public static void fail(Context context, String errorMessage) {
        Intent intent = new Intent(context, PlanningForegroundService.class);
        intent.setAction(ACTION_FAIL);
        intent.putExtra(EXTRA_ERROR_MESSAGE, errorMessage == null ? "未知错误" : errorMessage);
        context.startService(intent);
    }

    public static void cancel(Context context) {
        NotificationManager manager = context.getSystemService(NotificationManager.class);
        manager.cancel(ACTIVE_NOTIFICATION_ID);
        context.stopService(new Intent(context, PlanningForegroundService.class));
    }

    @Override
    public int onStartCommand(Intent intent, int flags, int startId) {
        String action = intent == null ? null : intent.getAction();
        if (ACTION_COMPLETE.equals(action) || ACTION_FAIL.equals(action)) {
            finishPlanning(intent, ACTION_COMPLETE.equals(action), startId);
            return START_NOT_STICKY;
        }
        int estimatedSeconds = intent == null
            ? 0
            : Math.max(0, intent.getIntExtra(EXTRA_ESTIMATED_SECONDS, 0));
        if (planningStartedAtMillis == 0 || estimatedSeconds == 0) {
            planningStartedAtMillis = System.currentTimeMillis();
        }
        NotificationManager manager = getSystemService(NotificationManager.class);
        createChannels(manager);
        String detail = estimatedSeconds > 0
            ? "预计 " + estimatedCompletionTime(estimatedSeconds) + " 完成"
            : "正在估算首次查询时间";
        Notification.Builder builder = notificationBuilder(this, ACTIVE_CHANNEL)
            .setSmallIcon(android.R.drawable.stat_notify_sync)
            .setContentTitle("正在后台规划铁路行程")
            .setContentText(detail)
            .setContentIntent(contentIntent(this))
            .setOngoing(true)
            .setOnlyAlertOnce(true)
            .setCategory(Notification.CATEGORY_PROGRESS);
        startForeground(ACTIVE_NOTIFICATION_ID, builder.build());
        return START_NOT_STICKY;
    }

    private void finishPlanning(Intent intent, boolean success, int startId) {
        NotificationManager manager = getSystemService(NotificationManager.class);
        createChannels(manager);
        boolean canNotify = Build.VERSION.SDK_INT < 33
            || checkSelfPermission(Manifest.permission.POST_NOTIFICATIONS)
                == PackageManager.PERMISSION_GRANTED;
        stopForeground(canNotify ? STOP_FOREGROUND_DETACH : STOP_FOREGROUND_REMOVE);
        if (canNotify) {
            String title;
            String detail;
            int icon;
            String category;
            if (success) {
                int resultCount = Math.max(0, intent.getIntExtra(EXTRA_RESULT_COUNT, 0));
                title = "铁路行程规划完成";
                detail = "共找到 " + resultCount + " 条方案，点击查看";
                icon = android.R.drawable.stat_sys_download_done;
                category = Notification.CATEGORY_STATUS;
            } else {
                title = "铁路行程规划失败";
                detail = conciseError(intent.getStringExtra(EXTRA_ERROR_MESSAGE));
                icon = android.R.drawable.stat_notify_error;
                category = Notification.CATEGORY_ERROR;
            }
            Notification.Builder builder = notificationBuilder(this, COMPLETE_CHANNEL)
                .setSmallIcon(icon)
                .setContentTitle(title)
                .setContentText(detail)
                .setContentIntent(contentIntent(this))
                .setAutoCancel(true)
                .setOnlyAlertOnce(false)
                .setCategory(category);
            manager.notify(ACTIVE_NOTIFICATION_ID, builder.build());
            terminalNotificationPosted = true;
        }
        stopSelf(startId);
    }

    private static String conciseError(String message) {
        String normalized = message == null
            ? "未知错误，点击返回应用查看"
            : message.replace('\n', ' ').replace('\r', ' ').trim();
        if (normalized.isEmpty()) {
            normalized = "未知错误，点击返回应用查看";
        }
        return normalized.length() <= 80
            ? normalized
            : normalized.substring(0, 79) + "…";
    }

    private String estimatedCompletionTime(int estimatedSeconds) {
        long completionMillis = planningStartedAtMillis + estimatedSeconds * 1000L;
        return new SimpleDateFormat("HH:mm", Locale.CHINA)
            .format(new Date(completionMillis));
    }

    @Override
    public void onDestroy() {
        if (!terminalNotificationPosted) {
            stopForeground(STOP_FOREGROUND_REMOVE);
        }
        super.onDestroy();
    }

    @Override
    public IBinder onBind(Intent intent) {
        return null;
    }

    private static Notification.Builder notificationBuilder(
        Context context,
        String channel
    ) {
        if (Build.VERSION.SDK_INT >= 26) {
            return new Notification.Builder(context, channel);
        }
        return new Notification.Builder(context);
    }

    private static PendingIntent contentIntent(Context context) {
        Intent intent = new Intent(context, MainActivity.class);
        intent.addFlags(Intent.FLAG_ACTIVITY_CLEAR_TOP | Intent.FLAG_ACTIVITY_SINGLE_TOP);
        int flags = PendingIntent.FLAG_UPDATE_CURRENT;
        if (Build.VERSION.SDK_INT >= 23) {
            flags |= PendingIntent.FLAG_IMMUTABLE;
        }
        return PendingIntent.getActivity(context, 0, intent, flags);
    }

    private static void createChannels(NotificationManager manager) {
        if (Build.VERSION.SDK_INT < 26) {
            return;
        }
        NotificationChannel active = new NotificationChannel(
            ACTIVE_CHANNEL,
            "后台行程规划",
            NotificationManager.IMPORTANCE_LOW
        );
        active.setDescription("在应用进入后台时继续获取车次并规划行程");
        active.setSound(null, null);
        manager.createNotificationChannel(active);

        NotificationChannel complete = new NotificationChannel(
            COMPLETE_CHANNEL,
            "行程规划结果",
            NotificationManager.IMPORTANCE_HIGH
        );
        complete.setDescription("行程规划完成或失败提醒");
        complete.enableVibration(true);
        manager.createNotificationChannel(complete);
    }
}
