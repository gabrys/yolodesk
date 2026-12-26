package pl.lastlook.yolodesk;

import android.app.Notification;
import android.app.NotificationChannel;
import android.app.NotificationManager;
import android.app.PendingIntent;
import android.app.Service;
import android.content.Context;
import android.content.Intent;
import android.content.SharedPreferences;
import android.content.pm.ServiceInfo;
import android.os.Build;
import android.os.IBinder;
import android.service.notification.StatusBarNotification;
import android.util.Log;

import org.json.JSONArray;
import org.json.JSONObject;

import java.util.HashSet;
import java.util.LinkedHashMap;
import java.util.Map;
import java.util.Set;
import java.util.concurrent.Executors;
import java.util.concurrent.ScheduledExecutorService;
import java.util.concurrent.TimeUnit;

import static pl.lastlook.yolodesk.PanelClient.TAG;

/**
 * Foreground service:
 *  - a persistent notification with the panel status, refreshed every 15 s,
 *  - a separate notification for each request waiting for approval
 *    (GET {panel}/api/mobile/notification -> [{"id","title","text"}, ...]).
 * Synced by id: new id -> new notification (sound once),
 * known id with a new title -> notification updated silently (if still shown),
 * id gone from the list -> notification removed.
 * Tapping any notification just brings the app window to the front.
 */
public class PanelNotificationService extends Service {

    static final String ACTION_STOP = "com.github.gabrys.yolodesk.STOP_NOTIFICATION";

    private static final String CHANNEL_STATUS = "panel_status";
    private static final String CHANNEL_REQUESTS = "approval_requests";
    private static final int STATUS_ID = 1;
    private static final int REQUEST_ID = 2; // + tag = request id
    private static final long INTERVAL_S = 15;
    private static final String ENDPOINT = "/api/mobile/notification";
    private static final int OFFLINE_AFTER_FAILURES = 2;

    private static final String PREFS = "notifications";
    private static final String KEY_SHOWN = "shownRequestIds";
    private static final String KEY_TITLES = "shownRequestTitles"; // JSON {id: title}

    private ScheduledExecutorService scheduler;
    private NotificationManager nm;
    private SharedPreferences prefs;
    private int failures;
    private volatile boolean stopped;

    static void start(Context ctx) {
        if (!PanelMonitor.isEnabled(ctx)) return;
        Intent i = new Intent(ctx, PanelNotificationService.class);
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
            ctx.startForegroundService(i);
        } else {
            ctx.startService(i);
        }
    }

    @Override
    public void onCreate() {
        super.onCreate();
        nm = getSystemService(NotificationManager.class);
        prefs = getSharedPreferences(PREFS, MODE_PRIVATE);
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
            NotificationChannel status = new NotificationChannel(
                    CHANNEL_STATUS, "Panel status", NotificationManager.IMPORTANCE_LOW);
            status.setShowBadge(false);
            status.setSound(null, null);
            nm.createNotificationChannel(status);

            NotificationChannel requests = new NotificationChannel(
                    CHANNEL_REQUESTS, "Approval requests", NotificationManager.IMPORTANCE_HIGH);
            requests.enableVibration(true);
            nm.createNotificationChannel(requests);
        }
    }

    @Override
    public int onStartCommand(Intent intent, int flags, int startId) {
        if (intent != null && ACTION_STOP.equals(intent.getAction())) {
            PanelMonitor.disable(this);
            // Under the lock, so an in-flight tick cannot repost what we cancel here.
            synchronized (AppVisibility.LOCK) {
                stopped = true;
                cancelAllRequests();
            }
            shutdown();
            return START_NOT_STICKY;
        }

        stopped = false;
        // The service starts only after the panel is confirmed to respond (PanelMonitor).
        failures = 0;
        Notification initial = buildStatus();
        if (Build.VERSION.SDK_INT >= 34) {
            startForeground(STATUS_ID, initial, ServiceInfo.FOREGROUND_SERVICE_TYPE_SPECIAL_USE);
        } else {
            startForeground(STATUS_ID, initial);
        }

        if (scheduler == null) {
            scheduler = Executors.newSingleThreadScheduledExecutor();
            scheduler.scheduleWithFixedDelay(this::tick, 0, INTERVAL_S, TimeUnit.SECONDS);
        }
        return START_NOT_STICKY;
    }

    /** Connection lost: hide the notification, stop the service, PanelMonitor keeps checking. */
    private void goOffline() {
        Log.i(TAG, "Panel offline - stopping the service, checking via alarm");
        PanelMonitor.scheduleCheck(this, PanelMonitor.OFFLINE_INTERVAL_MS);
        shutdown();
    }

    private void shutdown() {
        stopped = true;
        stopPolling();
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.N) {
            stopForeground(STOP_FOREGROUND_REMOVE);
        } else {
            stopForeground(true);
        }
        stopSelf();
    }

    // ---------------------------------------------------------------- polling

    private void tick() {
        if (stopped) return;
        try {
            PanelClient.Settings settings = PanelClient.load(this);
            if (settings == null) {
                shutdown();
                return;
            }

            PanelClient.Response response = PanelClient.get(settings, ENDPOINT);
            if (response.ok()) {
                failures = 0;
                syncRequests(parseRequests(response.body));
                return;
            }

            // Leave existing request notifications alone while their status is unknown.
            if (PanelClient.isOnline(PanelClient.status(settings))) {
                failures = 0;
                return;
            }
            onFailure();
        } catch (Exception e) {
            Log.w(TAG, "Notification tick", e);
            onFailure();
        }
    }

    /** Two failed checks in a row (~15-30 s) = connection lost. */
    private void onFailure() {
        if (!stopped && ++failures >= OFFLINE_AFTER_FAILURES) goOffline();
    }

    /** Accepts [..] and {"requests":[..]}; keeps the server order. */
    private static Map<String, JSONObject> parseRequests(String body) throws Exception {
        String b = body.trim();
        JSONArray arr = b.startsWith("{")
                ? new JSONObject(b).optJSONArray("requests")
                : new JSONArray(b);
        Map<String, JSONObject> out = new LinkedHashMap<>();
        if (arr == null) return out;
        for (int i = 0; i < arr.length(); i++) {
            JSONObject o = arr.optJSONObject(i);
            if (o == null) continue;
            String id = o.optString("id", "");
            if (!id.isEmpty()) out.put(id, o);
        }
        return out;
    }

    private void syncRequests(Map<String, JSONObject> current) {
        synchronized (AppVisibility.LOCK) {
            if (stopped) return;
            if (AppVisibility.isVisible()) {
                // Remember requests already seen in the app, without posting alerts.
                saveShown(current);
                return;
            }
            syncBackgroundRequests(current);
        }
    }

    private void syncBackgroundRequests(Map<String, JSONObject> current) {
        Set<String> shown = new HashSet<>(prefs.getStringSet(KEY_SHOWN, new HashSet<>()));
        JSONObject titles = loadTitles();
        Set<String> active = activeRequestTags();

        for (String id : shown) {
            if (!current.containsKey(id)) nm.cancel(id, REQUEST_ID);
        }
        for (Map.Entry<String, JSONObject> e : current.entrySet()) {
            String id = e.getKey();
            String title = title(e.getValue());
            boolean isNew = !shown.contains(id);
            // Known id whose status changed (e.g. "waiting" -> "auto-approved"): update it
            // in place, silently, but only if the user has not dismissed it.
            boolean changed = !isNew && active.contains(id) && !title.equals(titles.optString(id, null));
            if (isNew || changed) {
                nm.notify(id, REQUEST_ID, buildRequest(title, e.getValue().optString("text", "")));
            }
        }
        saveShown(current);
    }

    private static String title(JSONObject o) {
        return o.optString("title", "Approval request");
    }

    private JSONObject loadTitles() {
        try {
            return new JSONObject(prefs.getString(KEY_TITLES, "{}"));
        } catch (Exception e) {
            return new JSONObject();
        }
    }

    private void saveShown(Map<String, JSONObject> current) {
        JSONObject titles = new JSONObject();
        for (Map.Entry<String, JSONObject> e : current.entrySet()) {
            try {
                titles.put(e.getKey(), title(e.getValue()));
            } catch (Exception ignored) {
                // put() only throws for a null key or a non-finite number.
            }
        }
        prefs.edit()
                .putStringSet(KEY_SHOWN, new HashSet<>(current.keySet()))
                .putString(KEY_TITLES, titles.toString())
                .apply();
    }

    /** Tags of request notifications still in the shade. */
    private Set<String> activeRequestTags() {
        Set<String> out = new HashSet<>();
        try {
            for (StatusBarNotification sbn : nm.getActiveNotifications()) {
                if (sbn.getId() == REQUEST_ID && sbn.getTag() != null) out.add(sbn.getTag());
            }
        } catch (Exception e) {
            Log.w(TAG, "Active notifications", e);
        }
        return out;
    }

    private void cancelAllRequests() {
        for (String id : prefs.getStringSet(KEY_SHOWN, new HashSet<>())) {
            nm.cancel(id, REQUEST_ID);
        }
        prefs.edit().remove(KEY_SHOWN).remove(KEY_TITLES).apply();
    }

    /** Called under the visibility lock, so an in-flight response cannot repost requests. */
    static void clearRequestNotifications(Context context) {
        NotificationManager manager = context.getSystemService(NotificationManager.class);
        SharedPreferences preferences = context.getSharedPreferences(PREFS, MODE_PRIVATE);
        for (String id : preferences.getStringSet(KEY_SHOWN, new HashSet<>())) {
            manager.cancel(id, REQUEST_ID);
        }
        // Keep the IDs so opening and closing the app does not alert for them again.
    }

    // ---------------------------------------------------------------- notifications

    /** Brings the app window to the front as it is (like the launcher icon). */
    private PendingIntent bringToFront() {
        Intent open = new Intent(this, MainActivity.class)
                .setAction(Intent.ACTION_MAIN)
                .addCategory(Intent.CATEGORY_LAUNCHER)
                .addFlags(Intent.FLAG_ACTIVITY_NEW_TASK | Intent.FLAG_ACTIVITY_RESET_TASK_IF_NEEDED);
        return PendingIntent.getActivity(this, 0, open,
                PendingIntent.FLAG_UPDATE_CURRENT | PendingIntent.FLAG_IMMUTABLE);
    }

    private Notification buildStatus() {
        PendingIntent stopIntent = PendingIntent.getService(this, 1,
                new Intent(this, PanelNotificationService.class).setAction(ACTION_STOP),
                PendingIntent.FLAG_IMMUTABLE);

        Notification.Builder b = builder(CHANNEL_STATUS, false)
                .setContentTitle(getString(R.string.app_name))
                .setContentText("online")
                .setOngoing(true)
                .setOnlyAlertOnce(true)
                .setShowWhen(false)
                .addAction(new Notification.Action.Builder(null, "Turn off", stopIntent).build());
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S) {
            b.setForegroundServiceBehavior(Notification.FOREGROUND_SERVICE_IMMEDIATE);
        }
        return b.build();
    }

    private Notification buildRequest(String title, String text) {
        return builder(CHANNEL_REQUESTS, true)
                .setContentTitle(title)
                .setContentText(text)
                .setStyle(new Notification.BigTextStyle().bigText(text))
                .setCategory(Notification.CATEGORY_REMINDER)
                .setAutoCancel(true)
                .setOnlyAlertOnce(true) // status updates of a shown request stay silent
                .setShowWhen(true)
                .setWhen(System.currentTimeMillis())
                .build();
    }

    @SuppressWarnings("deprecation")
    private Notification.Builder builder(String channel, boolean important) {
        Notification.Builder b;
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
            b = new Notification.Builder(this, channel);
        } else {
            b = new Notification.Builder(this)
                    .setPriority(important ? Notification.PRIORITY_HIGH : Notification.PRIORITY_LOW);
            if (important) b.setDefaults(Notification.DEFAULT_ALL);
        }
        return b.setSmallIcon(R.drawable.ic_stat_shield)
                .setColor(0xFF238636)
                .setContentIntent(bringToFront());
    }

    private void stopPolling() {
        if (scheduler != null) {
            scheduler.shutdownNow();
            scheduler = null;
        }
    }

    @Override
    public void onDestroy() {
        stopped = true;
        stopPolling();
        super.onDestroy();
    }

    @Override
    public IBinder onBind(Intent intent) {
        return null;
    }
}
