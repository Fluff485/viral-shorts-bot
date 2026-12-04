package com.viralshorts.dashboard;

import android.annotation.SuppressLint;
import android.app.Activity;
import android.app.DownloadManager;
import android.content.Context;
import android.content.Intent;
import android.content.SharedPreferences;
import android.graphics.Color;
import android.net.Uri;
import android.os.Bundle;
import android.os.Environment;
import android.view.View;
import android.webkit.DownloadListener;
import android.webkit.JavascriptInterface;
import android.webkit.URLUtil;
import android.webkit.WebChromeClient;
import android.webkit.WebResourceRequest;
import android.webkit.WebSettings;
import android.webkit.WebView;
import android.webkit.WebViewClient;
import android.widget.Toast;

public class MainActivity extends Activity {
    private static final String PREFS_NAME = "viral_shorts_bot_prefs";
    private static final String KEY_SERVER_URL = "server_url";
    private static final String KEY_SERVER_PIN = "server_pin";
    private static final String KEY_CONN_MODE = "conn_mode";
    private static final String KEY_GH_REPO = "gh_repo";
    private static final String KEY_GH_TOKEN = "gh_token";
    private static final String DEFAULT_SERVER_URL = "http://192.168.68.67:8787";
    private static final String DEFAULT_GH_REPO = "Fluff485/viral-shorts-bot";

    private WebView webView;
    private SharedPreferences prefs;

    @SuppressLint({"SetJavaScriptEnabled", "JavascriptInterface"})
    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);

        getWindow().setStatusBarColor(Color.parseColor("#0B0E14"));
        getWindow().setNavigationBarColor(Color.parseColor("#121722"));

        prefs = getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE);

        webView = new WebView(this);
        webView.setBackgroundColor(Color.parseColor("#0B0E14"));
        webView.setOverScrollMode(View.OVER_SCROLL_NEVER);

        WebSettings settings = webView.getSettings();
        settings.setJavaScriptEnabled(true);
        settings.setDomStorageEnabled(true);
        settings.setDatabaseEnabled(true);
        settings.setAllowFileAccess(true);
        settings.setAllowFileAccessFromFileURLs(true);
        settings.setAllowUniversalAccessFromFileURLs(true);
        settings.setMediaPlaybackRequiresUserGesture(false);
        settings.setMixedContentMode(WebSettings.MIXED_CONTENT_ALWAYS_ALLOW);
        settings.setCacheMode(WebSettings.LOAD_DEFAULT);

        webView.addJavascriptInterface(new AndroidBridge(), "AndroidBridge");

        webView.setWebChromeClient(new WebChromeClient());
        webView.setWebViewClient(new WebViewClient() {
            @Override
            public boolean shouldOverrideUrlLoading(WebView view, WebResourceRequest request) {
                Uri uri = request.getUrl();
                String scheme = uri.getScheme();
                String path = uri.getPath();
                if (path != null && path.startsWith("/api/media/")) {
                    return false;
                }
                if ("http".equalsIgnoreCase(scheme) || "https".equalsIgnoreCase(scheme)) {
                    try {
                        Intent intent = new Intent(Intent.ACTION_VIEW, uri);
                        startActivity(intent);
                        return true;
                    } catch (Exception ignored) {
                        return false;
                    }
                }
                return false;
            }
        });

        webView.setDownloadListener(new DownloadListener() {
            @Override
            public void onDownloadStart(
                    String url,
                    String userAgent,
                    String contentDisposition,
                    String mimetype,
                    long contentLength
            ) {
                try {
                    DownloadManager.Request req = new DownloadManager.Request(Uri.parse(url));
                    req.setMimeType(mimetype);
                    String filename = URLUtil.guessFileName(url, contentDisposition, mimetype);
                    req.setTitle(filename);
                    req.setDescription("Downloading rendered Short from Viral Shorts Bot");
                    req.setNotificationVisibility(DownloadManager.Request.VISIBILITY_VISIBLE_NOTIFY_COMPLETED);
                    req.setDestinationInExternalPublicDir(Environment.DIRECTORY_DOWNLOADS, filename);
                    DownloadManager dm = (DownloadManager) getSystemService(Context.DOWNLOAD_SERVICE);
                    if (dm != null) {
                        dm.enqueue(req);
                        Toast.makeText(MainActivity.this, "Downloading " + filename + "…", Toast.LENGTH_SHORT).show();
                    }
                } catch (Exception e) {
                    Toast.makeText(MainActivity.this, "Download failed: " + e.getMessage(), Toast.LENGTH_LONG).show();
                }
            }
        });

        setContentView(webView);
        webView.loadUrl("file:///android_asset/web/index.html");
    }

    @Override
    public void onBackPressed() {
        if (webView != null && webView.canGoBack()) {
            webView.goBack();
        } else {
            super.onBackPressed();
        }
    }

    public final class AndroidBridge {
        @JavascriptInterface
        public String getServerUrl() {
            String saved = prefs.getString(KEY_SERVER_URL, DEFAULT_SERVER_URL);
            if (saved != null && saved.contains(":8765")) {
                saved = saved.replace(":8765", ":8787");
                prefs.edit().putString(KEY_SERVER_URL, saved).apply();
            }
            return saved;
        }

        @JavascriptInterface
        public String getServerPin() {
            return prefs.getString(KEY_SERVER_PIN, "");
        }

        @JavascriptInterface
        public void saveServerConfig(String url, String pin) {
            prefs.edit()
                    .putString(KEY_SERVER_URL, url != null ? url.trim() : "")
                    .putString(KEY_SERVER_PIN, pin != null ? pin.trim() : "")
                    .apply();
        }

        @JavascriptInterface
        public String getConnMode() {
            return prefs.getString(KEY_CONN_MODE, "auto");
        }

        @JavascriptInterface
        public String getGithubRepo() {
            return prefs.getString(KEY_GH_REPO, DEFAULT_GH_REPO);
        }

        @JavascriptInterface
        public String getGithubToken() {
            return prefs.getString(KEY_GH_TOKEN, "");
        }

        @JavascriptInterface
        public void saveCloudConfig(String mode, String repo, String token) {
            prefs.edit()
                    .putString(KEY_CONN_MODE, mode != null ? mode.trim() : "auto")
                    .putString(KEY_GH_REPO, (repo != null && !repo.trim().isEmpty()) ? repo.trim() : DEFAULT_GH_REPO)
                    .putString(KEY_GH_TOKEN, token != null ? token.trim() : "")
                    .apply();
        }

        @JavascriptInterface
        public void openExternalUrl(String url) {
            if (url == null || url.trim().isEmpty()) return;
            runOnUiThread(() -> {
                try {
                    startActivity(new Intent(Intent.ACTION_VIEW, Uri.parse(url)));
                } catch (Exception ignored) {
                }
            });
        }
    }
}
