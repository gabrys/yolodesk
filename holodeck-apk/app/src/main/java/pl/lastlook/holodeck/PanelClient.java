package pl.lastlook.holodeck;

import android.content.Context;
import android.content.SharedPreferences;
import android.util.Base64;
import android.webkit.CookieManager;

import org.json.JSONException;
import org.json.JSONObject;

import java.io.BufferedReader;
import java.io.IOException;
import java.io.InputStream;
import java.io.InputStreamReader;
import java.net.HttpURLConnection;
import java.net.URI;
import java.net.URL;
import java.nio.charset.StandardCharsets;
import java.security.GeneralSecurityException;

/** Connection settings and authenticated requests to the configured Holodeck server. */
final class PanelClient {
    static final String TAG = "Yolodesk";
    private static final String PREFS = "holodeck_connection";
    private static final String ENCRYPTED_PASSWORD = "password_encrypted";

    private PanelClient() {}

    static final class Settings {
        final String url;
        final String username;
        final String password;
        private final URI address;

        Settings(String url, String username, String password) {
            address = URI.create(url.trim());
            String scheme = address.getScheme();
            String host = address.getHost();
            boolean secureScheme = "https".equalsIgnoreCase(scheme);
            boolean localHttp = "http".equalsIgnoreCase(scheme) && isLoopbackHost(host);
            if ((!secureScheme && !localHttp) || host == null || address.getRawUserInfo() != null
                    || address.getPort() == 0 || address.getPort() > 65535) {
                throw new IllegalArgumentException("Use HTTPS except for localhost.");
            }
            this.url = address.toASCIIString();
            this.username = username.trim();
            this.password = password;
            if (this.username.isEmpty() || this.username.indexOf(':') >= 0 || password.isEmpty()) {
                throw new IllegalArgumentException("Enter a username without a colon and a password.");
            }
        }

        private static boolean isLoopbackHost(String host) {
            return host != null && ("localhost".equalsIgnoreCase(host)
                    || "127.0.0.1".equals(host)
                    || "::1".equals(host)
                    || "[::1]".equals(host));
        }

        boolean sameOrigin(String url) {
            try {
                URI other = URI.create(url);
                return address.getScheme().equalsIgnoreCase(other.getScheme())
                        && address.getHost().equalsIgnoreCase(other.getHost())
                        && port(address) == port(other);
            } catch (IllegalArgumentException e) {
                return false;
            }
        }

        boolean matchesHost(String host) {
            return address.getHost().equalsIgnoreCase(host)
                    || address.getRawAuthority().equalsIgnoreCase(host);
        }

        private static int port(URI uri) {
            if (uri.getPort() >= 0) return uri.getPort();
            return "https".equalsIgnoreCase(uri.getScheme()) ? 443 : 80;
        }
    }

    static Settings load(Context context) {
        SharedPreferences prefs = context.getSharedPreferences(PREFS, Context.MODE_PRIVATE);
        String url = prefs.getString("url", null);
        if (url == null) return null;
        try {
            String password = loadPassword(prefs);
            if (password == null) return null;
            return new Settings(url, prefs.getString("username", ""), password);
        } catch (IllegalArgumentException e) {
            return null;
        } catch (GeneralSecurityException | IOException e) {
            android.util.Log.e(TAG, "Could not decrypt the saved password; asking the user to reconnect.", e);
            prefs.edit().remove(ENCRYPTED_PASSWORD).remove("password").apply();
            return null;
        }
    }

    private static String loadPassword(SharedPreferences prefs)
            throws GeneralSecurityException, IOException {
        String encrypted = prefs.getString(ENCRYPTED_PASSWORD, null);
        if (encrypted != null) {
            try {
                return PasswordStore.decrypt(encrypted);
            } catch (IllegalArgumentException e) {
                throw new GeneralSecurityException("Saved password is malformed.", e);
            }
        }

        String legacyPassword = prefs.getString("password", null);
        if (legacyPassword == null) return null;
        String encryptedPassword = PasswordStore.encrypt(legacyPassword);
        if (!prefs.edit().putString(ENCRYPTED_PASSWORD, encryptedPassword)
                .remove("password").commit()) {
            throw new IOException("Could not migrate the saved password to encrypted storage.");
        }
        return legacyPassword;
    }

    static void save(Context context, Settings settings) throws GeneralSecurityException, IOException {
        String encryptedPassword = PasswordStore.encrypt(settings.password);
        if (!context.getSharedPreferences(PREFS, Context.MODE_PRIVATE).edit()
                .putString("url", settings.url)
                .putString("username", settings.username)
                .putString(ENCRYPTED_PASSWORD, encryptedPassword)
                .remove("password")
                .commit()) {
            throw new IOException("Could not save the connection settings.");
        }
    }

    static final class Response {
        final int code;
        final String body;

        Response(int code, String body) {
            this.code = code;
            this.body = body;
        }

        boolean ok() {
            return code == HttpURLConnection.HTTP_OK;
        }
    }

    static Response get(Settings settings, String path) {
        HttpURLConnection conn = null;
        try {
            String url = settings.address.resolve(path).toASCIIString();
            conn = (HttpURLConnection) new URL(url).openConnection();
            conn.setInstanceFollowRedirects(false);
            conn.setConnectTimeout(10_000);
            conn.setReadTimeout(10_000);
            conn.setUseCaches(false);
            conn.setRequestProperty("Accept", "application/json");
            String credentials = settings.username + ":" + settings.password;
            conn.setRequestProperty("Authorization", "Basic "
                    + Base64.encodeToString(credentials.getBytes(StandardCharsets.UTF_8), Base64.NO_WRAP));
            try {
                String cookies = CookieManager.getInstance().getCookie(url);
                if (cookies != null) conn.setRequestProperty("Cookie", cookies);
            } catch (RuntimeException ignored) {
                // CookieManager may be unavailable in a background check.
            }
            int code = conn.getResponseCode();
            return new Response(code, code == 200 ? readBody(conn.getInputStream()) : "");
        } catch (IOException e) {
            return new Response(-1, "");
        } finally {
            if (conn != null) conn.disconnect();
        }
    }

    static Response status(Settings settings) {
        return get(settings, "/api/status");
    }

    static boolean isOnline(Response response) {
        if (!response.ok()) return false;
        try {
            return "ok".equalsIgnoreCase(new JSONObject(response.body).optString("status"));
        } catch (JSONException e) {
            return false;
        }
    }

    private static String readBody(InputStream in) throws IOException {
        StringBuilder body = new StringBuilder();
        try (BufferedReader reader = new BufferedReader(new InputStreamReader(in, StandardCharsets.UTF_8))) {
            String line;
            while ((line = reader.readLine()) != null) body.append(line).append('\n');
        }
        return body.toString();
    }
}
