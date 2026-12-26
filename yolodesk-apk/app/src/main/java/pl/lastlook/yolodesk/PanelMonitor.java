package pl.lastlook.yolodesk;

import android.app.AlarmManager;
import android.app.PendingIntent;
import android.content.BroadcastReceiver;
import android.content.Context;
import android.content.Intent;
import android.os.Build;
import android.os.SystemClock;
import android.util.Log;

import static pl.lastlook.yolodesk.PanelClient.TAG;

/**
 * Checks the panel while it is offline (no notification).
 *
 * Online  -> {@link PanelNotificationService} runs with a persistent "online" notification.
 * Offline -> the service stops (the notification goes away) and this receiver checks
 *            the panel every 15 s (exact alarm); when it is back, it starts the service.
 *            Starting a foreground service from an exact alarm is allowed in the background.
 */
public class PanelMonitor extends BroadcastReceiver {

    static final long OFFLINE_INTERVAL_MS = 15_000;
    private static final String PREFS = "monitor";
    private static final String KEY_ENABLED = "enabled";

    /** Enables monitoring and checks right away (called when the app opens). */
    static void enableAndCheckNow(Context ctx) {
        setEnabled(ctx, true);
        ctx.sendBroadcast(new Intent(ctx, PanelMonitor.class));
    }

    /** "Turn off" from the notification: stop monitoring until the app is opened again. */
    static void disable(Context ctx) {
        setEnabled(ctx, false);
        alarms(ctx).cancel(pendingCheck(ctx));
    }

    static boolean isEnabled(Context ctx) {
        return ctx.getSharedPreferences(PREFS, Context.MODE_PRIVATE).getBoolean(KEY_ENABLED, true);
    }

    private static void setEnabled(Context ctx, boolean on) {
        ctx.getSharedPreferences(PREFS, Context.MODE_PRIVATE).edit().putBoolean(KEY_ENABLED, on).apply();
    }

    /** Schedule the next offline check. */
    static void scheduleCheck(Context ctx, long delayMs) {
        if (!isEnabled(ctx) || PanelClient.load(ctx) == null) return;
        AlarmManager am = alarms(ctx);
        long at = SystemClock.elapsedRealtime() + delayMs;
        PendingIntent pi = pendingCheck(ctx);
        if (Build.VERSION.SDK_INT < 31 || am.canScheduleExactAlarms()) {
            am.setExactAndAllowWhileIdle(AlarmManager.ELAPSED_REALTIME_WAKEUP, at, pi);
        } else {
            am.setAndAllowWhileIdle(AlarmManager.ELAPSED_REALTIME_WAKEUP, at, pi);
        }
    }

    /** Check the configured server off the UI thread. */
    static boolean checkOnline(Context ctx) {
        PanelClient.Settings settings = PanelClient.load(ctx);
        return settings != null && PanelClient.isOnline(PanelClient.status(settings));
    }

    @Override
    public void onReceive(Context context, Intent intent) {
        final Context ctx = context.getApplicationContext();
        if (!isEnabled(ctx) || PanelClient.load(ctx) == null) return;
        final PendingResult result = goAsync();
        new Thread(() -> {
            try {
                if (checkOnline(ctx)) {
                    try {
                        PanelNotificationService.start(ctx);
                        return;
                    } catch (Exception e) {
                        // E.g. ForegroundServiceStartNotAllowedException with an inexact alarm.
                        Log.w(TAG, "Monitor: cannot start the service", e);
                    }
                }
                scheduleCheck(ctx, OFFLINE_INTERVAL_MS);
            } finally {
                result.finish();
            }
        }, "panel-monitor").start();
    }

    private static AlarmManager alarms(Context ctx) {
        return (AlarmManager) ctx.getSystemService(Context.ALARM_SERVICE);
    }

    private static PendingIntent pendingCheck(Context ctx) {
        return PendingIntent.getBroadcast(ctx, 0, new Intent(ctx, PanelMonitor.class),
                PendingIntent.FLAG_UPDATE_CURRENT | PendingIntent.FLAG_IMMUTABLE);
    }
}
