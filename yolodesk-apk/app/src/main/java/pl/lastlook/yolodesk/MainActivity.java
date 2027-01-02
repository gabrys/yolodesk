package pl.lastlook.yolodesk;

import android.app.Activity;
import android.app.AlertDialog;
import android.content.ClipData;
import android.content.Intent;
import android.net.Uri;
import android.os.Bundle;
import android.os.Handler;
import android.os.Looper;
import android.Manifest;
import android.content.pm.PackageManager;
import android.os.Build;
import android.text.InputType;
import android.util.Log;
import android.view.View;
import android.view.ViewGroup;
import android.webkit.CookieManager;
import android.webkit.HttpAuthHandler;
import android.webkit.ValueCallback;
import android.webkit.WebChromeClient;
import android.webkit.WebResourceError;
import android.webkit.WebResourceRequest;
import android.webkit.WebResourceResponse;
import android.webkit.WebSettings;
import android.webkit.WebView;
import android.webkit.WebViewClient;
import android.widget.EditText;
import android.widget.FrameLayout;
import android.widget.LinearLayout;

import java.io.IOException;
import java.security.GeneralSecurityException;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;

import static pl.lastlook.yolodesk.PanelClient.TAG;

public class MainActivity extends Activity {

    private static final int FILE_CHOOSER_REQUEST = 1;
    private static final int NOTIFICATION_PERMISSION_REQUEST = 2;
    private static final long HEALTH_INTERVAL_MS = 30_000;
    private static final long OFFLINE_HEALTH_INTERVAL_MS = 4_500;

    private final ExecutorService executor = Executors.newSingleThreadExecutor();
    private final Handler main = new Handler(Looper.getMainLooper());

    private WebView webView;
    private WebView loadingView;
    private ValueCallback<Uri[]> filePathCallback;
    private AlertDialog setupDialog;
    private volatile PanelClient.Settings settings;
    private boolean panelLoaded;
    private boolean pageFailed;
    private boolean authAttempted;
    private boolean checkInProgress;

    private final Runnable healthTick = new Runnable() {
        @Override
        public void run() {
            runHealthCheck();
            long delay = (!panelLoaded || pageFailed) ? OFFLINE_HEALTH_INTERVAL_MS : HEALTH_INTERVAL_MS;
            main.postDelayed(this, delay);
        }
    };

    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);
        buildUi();
        settings = PanelClient.load(this);
        if (settings == null) {
            showSetup();
            return;
        }

        startNotificationService();
        if (savedInstanceState != null && settings.url.equals(savedInstanceState.getString("connectionUrl"))
                && webView.restoreState(savedInstanceState) != null) {
            panelLoaded = true;
            showWebView();
        } else {
            panelLoaded = false;
            showLoading();
        }
    }

    // ---------------------------------------------------------------- UI

    private void buildUi() {
        FrameLayout root = new FrameLayout(this);

        webView = new WebView(this);
        webView.setVisibility(View.INVISIBLE);
        root.addView(webView, new FrameLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.MATCH_PARENT));

        loadingView = new WebView(this);
        loadingView.setBackgroundColor(android.graphics.Color.rgb(13, 17, 23));
        loadingView.getSettings().setLoadWithOverviewMode(true);
        loadingView.getSettings().setUseWideViewPort(true);
        loadingView.loadUrl("file:///android_asset/yolodesk_placeholder.html");
        root.addView(loadingView, new FrameLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.MATCH_PARENT));

        setContentView(root);
        configureWebView();
    }

    private void configureWebView() {
        WebSettings s = webView.getSettings();
        s.setJavaScriptEnabled(true);
        s.setDomStorageEnabled(true);
        s.setDatabaseEnabled(true);
        s.setLoadWithOverviewMode(true);
        s.setUseWideViewPort(true);
        s.setBuiltInZoomControls(true);
        s.setDisplayZoomControls(false);
        s.setMediaPlaybackRequiresUserGesture(false);
        s.setMixedContentMode(WebSettings.MIXED_CONTENT_COMPATIBILITY_MODE);
        s.setUserAgentString(s.getUserAgentString() + " yolodesk-app/1");
        webView.addJavascriptInterface(new YolodeskPrefs(this), "YolodeskPrefs");

        CookieManager.getInstance().setAcceptCookie(true);
        CookieManager.getInstance().setAcceptThirdPartyCookies(webView, true);

        webView.setWebViewClient(new WebViewClient() {
            @Override
            public boolean shouldOverrideUrlLoading(WebView view, WebResourceRequest request) {
                if (settings != null && settings.sameOrigin(request.getUrl().toString())) return false;
                if (!request.isForMainFrame()) return true;
                try {
                    startActivity(new Intent(Intent.ACTION_VIEW, request.getUrl()));
                } catch (Exception ignored) {
                }
                return true;
            }

            @Override
            public WebResourceResponse shouldInterceptRequest(WebView view, WebResourceRequest request) {
                String scheme = request.getUrl().getScheme();
                PanelClient.Settings current = settings;
                if (current != null && ("http".equals(scheme) || "https".equals(scheme))
                        && !current.sameOrigin(request.getUrl().toString())) {
                    return new WebResourceResponse("text/plain", "UTF-8", null);
                }
                return null;
            }

            @Override
            public void onReceivedHttpAuthRequest(
                    WebView view, HttpAuthHandler handler, String host, String realm) {
                PanelClient.Settings current = settings;
                if (current == null || !current.matchesHost(host)) {
                    handler.cancel();
                } else if (authAttempted) {
                    handler.cancel();
                    showSetup();
                } else {
                    authAttempted = true;
                    handler.proceed(current.username, current.password);
                }
            }

            @Override
            public void onReceivedHttpError(
                    WebView view, WebResourceRequest request, WebResourceResponse response) {
                int code = response.getStatusCode();
                if (request.isForMainFrame() && (code == 401 || code == 403)) showSetup();
            }

            @Override
            public void onPageFinished(WebView view, String url) {
                authAttempted = false;
                showWebView();
            }

            @Override
            public void onReceivedError(WebView view, WebResourceRequest request, WebResourceError error) {
                if (request.isForMainFrame()) {
                    Log.w(TAG, "Main frame error: " + error.getDescription());
                    pageFailed = true;
                    showWebView();
                    runHealthCheck();
                }
            }
        });

        webView.setWebChromeClient(new WebChromeClient() {
            @Override
            public boolean onShowFileChooser(WebView view, ValueCallback<Uri[]> callback,
                                             FileChooserParams params) {
                if (filePathCallback != null) filePathCallback.onReceiveValue(null);
                filePathCallback = callback;
                try {
                    Intent intent = params.createIntent();
                    if (params.getMode() == FileChooserParams.MODE_OPEN_MULTIPLE) {
                        intent.putExtra(Intent.EXTRA_ALLOW_MULTIPLE, true);
                    }
                    startActivityForResult(intent, FILE_CHOOSER_REQUEST);
                } catch (Exception e) {
                    filePathCallback = null;
                    return false;
                }
                return true;
            }
        });
    }

    private void showLoading() {
        loadingView.setVisibility(View.VISIBLE);
    }

    private void showWebView() {
        loadingView.setVisibility(View.GONE);
        webView.setVisibility(View.VISIBLE);
    }

    private void showSetup() {
        if (isFinishing() || isDestroyed() || setupDialog != null) return;
        LinearLayout fields = new LinearLayout(this);
        fields.setOrientation(LinearLayout.VERTICAL);
        int padding = (int) (24 * getResources().getDisplayMetrics().density);
        fields.setPadding(padding, 0, padding, 0);

        EditText url = addField(fields, "Yolodesk URL", InputType.TYPE_TEXT_VARIATION_URI);
        EditText user = addField(fields, "Username", InputType.TYPE_TEXT_VARIATION_NORMAL);
        EditText password = addField(fields, "Password", InputType.TYPE_TEXT_VARIATION_PASSWORD);
        password.setSaveEnabled(false);
        if (settings != null) {
            url.setText(settings.url);
            user.setText(settings.username);
        }

        AlertDialog dialog = new AlertDialog.Builder(this)
                .setTitle("Connect to Yolodesk")
                .setView(fields)
                .setPositiveButton("Connect", null)
                .setNegativeButton("Close", (d, w) -> finish())
                .setCancelable(false)
                .create();
        setupDialog = dialog;
        dialog.setOnDismissListener(d -> setupDialog = null);
        dialog.show();
        dialog.getButton(AlertDialog.BUTTON_POSITIVE).setOnClickListener(v -> {
            PanelClient.Settings candidate;
            try {
                candidate = new PanelClient.Settings(url.getText().toString(),
                        user.getText().toString(), password.getText().toString());
            } catch (IllegalArgumentException e) {
                url.setError("Check the HTTPS URL, username and password (HTTP is allowed only on localhost).");
                return;
            }

            v.setEnabled(false);
            executor.execute(() -> {
                PanelClient.Response status = PanelClient.status(candidate);
                main.post(() -> {
                    if (isFinishing() || isDestroyed() || setupDialog != dialog) return;
                    v.setEnabled(true);
                    if (status.code == 401 || status.code == 403) {
                        password.setError("Yolodesk rejected the username or password.");
                    } else if (!PanelClient.isOnline(status)) {
                        url.setError("Could not connect to Yolodesk at this URL.");
                    } else {
                        try {
                            PanelClient.save(this, candidate);
                        } catch (GeneralSecurityException | IOException e) {
                            Log.e(TAG, "Could not securely save the connection settings.", e);
                            password.setError("Could not save the connection settings securely.");
                            return;
                        }
                        settings = candidate;
                        dialog.dismiss();
                        loadPanel();
                        startNotificationService();
                    }
                });
            });
        });
    }

    private EditText addField(LinearLayout parent, String hint, int variation) {
        EditText field = new EditText(this);
        field.setHint(hint);
        field.setSingleLine(true);
        field.setInputType(InputType.TYPE_CLASS_TEXT | variation);
        parent.addView(field);
        return field;
    }

    private void loadPanel() {
        panelLoaded = true;
        pageFailed = false;
        authAttempted = false;
        showLoading();
        webView.loadUrl(settings.url);
    }

    // ---------------------------------------------------------------- notification

    private void startNotificationService() {
        if (Build.VERSION.SDK_INT >= 33
                && checkSelfPermission(Manifest.permission.POST_NOTIFICATIONS) != PackageManager.PERMISSION_GRANTED) {
            requestPermissions(new String[]{Manifest.permission.POST_NOTIFICATIONS}, NOTIFICATION_PERMISSION_REQUEST);
            // Start the monitor anyway - without permission notifications just stay hidden.
        }
        // Monitoring and the online status also run while the window is visible.
        PanelMonitor.enableAndCheckNow(this);
    }

    private void runHealthCheck() {
        PanelClient.Settings current = settings;
        if (current == null || checkInProgress || setupDialog != null || isFinishing()) return;
        checkInProgress = true;
        executor.execute(() -> {
            PanelClient.Response status = PanelClient.status(current);
            main.post(() -> {
                checkInProgress = false;
                if (settings != current || isFinishing() || isDestroyed()) return;
                if (status.code == 401 || status.code == 403) {
                    showSetup();
                } else if ((!panelLoaded || pageFailed) && PanelClient.isOnline(status)) {
                    loadPanel();
                }
            });
        });
    }

    // ---------------------------------------------------------------- lifecycle

    /** Several chosen files come as ClipData, which parseResult() may ignore. */
    private static Uri[] chosenFiles(int resultCode, Intent data) {
        ClipData clip = resultCode == RESULT_OK && data != null ? data.getClipData() : null;
        if (clip == null || clip.getItemCount() == 0) {
            return WebChromeClient.FileChooserParams.parseResult(resultCode, data);
        }
        Uri[] files = new Uri[clip.getItemCount()];
        for (int i = 0; i < files.length; i++) files[i] = clip.getItemAt(i).getUri();
        return files;
    }

    @Override
    protected void onActivityResult(int requestCode, int resultCode, Intent data) {
        if (requestCode == FILE_CHOOSER_REQUEST && filePathCallback != null) {
            filePathCallback.onReceiveValue(chosenFiles(resultCode, data));
            filePathCallback = null;
            return;
        }
        super.onActivityResult(requestCode, resultCode, data);
    }

    @Override
    @SuppressWarnings("deprecation")
    public void onBackPressed() {
        if (webView.canGoBack()) {
            webView.goBack();
        } else {
            super.onBackPressed();
        }
    }

    @Override
    protected void onSaveInstanceState(Bundle outState) {
        super.onSaveInstanceState(outState);
        if (settings != null) outState.putString("connectionUrl", settings.url);
        webView.saveState(outState);
    }

    @Override
    protected void onStart() {
        super.onStart();
        AppVisibility.setVisible(this, true);
    }

    @Override
    protected void onStop() {
        super.onStop();
        AppVisibility.setVisible(this, false);
    }

    @Override
    protected void onResume() {
        super.onResume();
        webView.onResume();
        loadingView.onResume();
        main.removeCallbacks(healthTick);
        main.post(healthTick);
    }

    @Override
    protected void onPause() {
        main.removeCallbacks(healthTick);
        webView.onPause();
        loadingView.onPause();
        CookieManager.getInstance().flush();
        super.onPause();
    }

    @Override
    protected void onDestroy() {
        main.removeCallbacksAndMessages(null);
        executor.shutdownNow();
        if (setupDialog != null) setupDialog.dismiss();
        webView.destroy();
        loadingView.destroy();
        super.onDestroy();
    }
}
