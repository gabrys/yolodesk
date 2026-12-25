package pl.lastlook.holodeck;

import android.content.Context;

/** Process-local state: a restarted background process has no visible activity. */
final class AppVisibility {
    static final Object LOCK = new Object();
    private static boolean visible;

    private AppVisibility() { }

    static boolean isVisible() {
        synchronized (LOCK) {
            return visible;
        }
    }

    static void setVisible(Context context, boolean value) {
        synchronized (LOCK) {
            visible = value;
            if (value) {
                PanelNotificationService.clearRequestNotifications(context);
            }
        }
    }
}
