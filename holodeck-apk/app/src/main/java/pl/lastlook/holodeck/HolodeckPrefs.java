package pl.lastlook.holodeck;

import android.content.Context;
import android.content.SharedPreferences;
import android.webkit.JavascriptInterface;

/** App-wide web preferences, independent of the configured server origin. */
public final class HolodeckPrefs {
    private final SharedPreferences preferences;

    public HolodeckPrefs(Context context) {
        preferences = context.getSharedPreferences("holodeck_web_prefs", Context.MODE_PRIVATE);
    }

    @JavascriptInterface
    public String getItem(String key) {
        return preferences.getString(key, null);
    }

    @JavascriptInterface
    public void setItem(String key, String value) {
        preferences.edit().putString(key, value).apply();
    }
}
