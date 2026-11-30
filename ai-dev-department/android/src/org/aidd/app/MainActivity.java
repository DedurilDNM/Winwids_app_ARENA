package org.aidd.app;

import android.app.Activity;
import android.content.ContentValues;
import android.content.Intent;
import android.content.SharedPreferences;
import android.net.Uri;
import android.os.Build;
import android.os.Bundle;
import android.os.Environment;
import android.provider.MediaStore;
import android.util.Base64;
import android.view.View;
import android.webkit.CookieManager;
import android.webkit.JavascriptInterface;
import android.webkit.ValueCallback;
import android.webkit.WebChromeClient;
import android.webkit.WebResourceError;
import android.webkit.WebResourceRequest;
import android.webkit.WebSettings;
import android.webkit.WebView;
import android.webkit.WebViewClient;
import android.widget.Toast;

import java.io.File;
import java.io.FileOutputStream;
import java.io.InputStream;
import java.io.OutputStream;
import java.net.HttpURLConnection;
import java.net.URL;
import java.net.URLEncoder;

/**
 * AIDD for Android: one window onto the user's AIDD server (the same app as in the browser,
 * at <server>/app/). Everything runs on the server; the app remembers the server's address,
 * lets the page attach files and save downloads, and opens outside links in the browser.
 */
public class MainActivity extends Activity {
    private static final String SETUP = "file:///android_asset/setup.html";
    private static final int PICK_FILES = 7;
    private WebView web;
    private SharedPreferences prefs;
    private ValueCallback<Uri[]> pending;

    @Override
    protected void onCreate(Bundle state) {
        super.onCreate(state);
        prefs = getSharedPreferences("aidd", MODE_PRIVATE);
        web = new WebView(this);
        web.setBackgroundColor(0xff181818);
        setContentView(web);

        WebSettings s = web.getSettings();
        s.setJavaScriptEnabled(true);
        s.setDomStorageEnabled(true);
        s.setDatabaseEnabled(true);
        s.setAllowFileAccess(false);
        s.setAllowContentAccess(false);
        s.setMediaPlaybackRequiresUserGesture(true);
        s.setMixedContentMode(WebSettings.MIXED_CONTENT_NEVER_ALLOW);
        s.setUserAgentString(s.getUserAgentString() + " AIDDAndroid/1.0");
        CookieManager.getInstance().setAcceptCookie(true);
        web.addJavascriptInterface(new Bridge(), "aiddAndroid");

        web.setWebViewClient(new WebViewClient() {
            @Override
            public boolean shouldOverrideUrlLoading(WebView view, WebResourceRequest request) {
                Uri url = request.getUrl();
                String scheme = url.getScheme() == null ? "" : url.getScheme();
                if (scheme.equals("file")) return !url.toString().startsWith(SETUP);
                if (isServer(url)) return false;
                if (scheme.equals("http") || scheme.equals("https")) openOutside(url);
                return true;
            }

            @Override
            public void onReceivedError(WebView view, WebResourceRequest request, WebResourceError error) {
                if (request.isForMainFrame() && !request.getUrl().toString().startsWith("file:")) {
                    showSetup(String.valueOf(error.getDescription()));
                }
            }
        });
        web.setWebChromeClient(new WebChromeClient() {
            @Override
            public boolean onShowFileChooser(WebView view, ValueCallback<Uri[]> callback, FileChooserParams params) {
                if (pending != null) pending.onReceiveValue(null);
                pending = callback;
                Intent pick = new Intent(Intent.ACTION_GET_CONTENT);
                pick.addCategory(Intent.CATEGORY_OPENABLE);
                pick.setType("*/*");
                pick.putExtra(Intent.EXTRA_ALLOW_MULTIPLE, params.getMode() == FileChooserParams.MODE_OPEN_MULTIPLE);
                try {
                    startActivityForResult(Intent.createChooser(pick, null), PICK_FILES);
                } catch (Exception e) {
                    pending = null;
                    return false;
                }
                return true;
            }
        });
        web.setDownloadListener((url, userAgent, disposition, mime, length) -> {
            Uri uri = Uri.parse(url);
            if (isServer(uri) || "https".equals(uri.getScheme())) openOutside(uri);
        });

        if (state != null) web.restoreState(state);
        else openApp();
    }

    private String server() { return prefs.getString("server", null); }

    private boolean isServer(Uri url) {
        String origin = server();
        if (origin == null || url.getScheme() == null || url.getAuthority() == null) return false;
        return origin.equals(url.getScheme() + "://" + url.getAuthority());
    }

    private void openApp() {
        String origin = server();
        if (origin == null) showSetup("");
        else web.loadUrl(origin + "/app/");
    }

    private void showSetup(String reason) {
        try {
            String s = server();
            web.loadUrl(SETUP + "?reason=" + URLEncoder.encode(reason == null ? "" : reason, "UTF-8")
                    + "&server=" + URLEncoder.encode(s == null ? "" : s, "UTF-8"));
        } catch (Exception e) {
            web.loadUrl(SETUP);
        }
    }

    private void openOutside(Uri url) {
        try {
            startActivity(new Intent(Intent.ACTION_VIEW, url));
        } catch (Exception ignored) {
        }
    }

    /** «aidd.example.com», «https://host/app/#/new» → «https://host». */
    static String normalize(String input) {
        String s = input == null ? "" : input.trim();
        if (s.isEmpty()) return null;
        if (!s.matches("(?i)^https?://.*")) s = "https://" + s;
        Uri u = Uri.parse(s);
        if (u.getHost() == null || u.getHost().isEmpty()) return null;
        return u.getScheme().toLowerCase() + "://" + u.getAuthority();
    }

    private void answer(String code) {
        runOnUiThread(() -> web.evaluateJavascript("window.onServerResult && onServerResult('" + code + "')", null));
    }

    private boolean onSetupPage() {
        String url = web.getUrl();
        return url != null && url.startsWith(SETUP);
    }

    /** What the pages may ask of the app. saveServer works only from the app's own setup page. */
    private class Bridge {
        @JavascriptInterface
        public void saveServer(String input) {
            runOnUiThread(() -> {
                if (!onSetupPage()) return;
                String origin = normalize(input);
                if (origin == null) { answer("bad-address"); return; }
                new Thread(() -> {
                    String result = check(origin);
                    if (!result.equals("ok")) { answer(result); return; }
                    prefs.edit().putString("server", origin).apply();
                    runOnUiThread(() -> web.loadUrl(origin + "/app/"));
                }).start();
            });
        }

        @JavascriptInterface
        public void changeServer() {
            runOnUiThread(() -> showSetup(""));
        }

        /** A file the page made (a zip of a session, a downloaded attachment) → Downloads. */
        @JavascriptInterface
        public void saveFile(String name, String base64, String mime) {
            String clean = name == null ? "file" : name.replaceAll("[\\\\/:*?\"<>|]", "_");
            try {
                byte[] data = Base64.decode(base64, Base64.DEFAULT);
                if (Build.VERSION.SDK_INT >= 29) {
                    ContentValues v = new ContentValues();
                    v.put(MediaStore.Downloads.DISPLAY_NAME, clean);
                    v.put(MediaStore.Downloads.MIME_TYPE, mime == null || mime.isEmpty() ? "application/octet-stream" : mime);
                    Uri target = getContentResolver().insert(MediaStore.Downloads.EXTERNAL_CONTENT_URI, v);
                    try (OutputStream out = getContentResolver().openOutputStream(target)) { out.write(data); }
                } else {
                    File dir = getExternalFilesDir(Environment.DIRECTORY_DOWNLOADS);
                    try (OutputStream out = new FileOutputStream(new File(dir, clean))) { out.write(data); }
                }
                runOnUiThread(() -> Toast.makeText(MainActivity.this, "↓ " + clean, Toast.LENGTH_SHORT).show());
            } catch (Exception e) {
                runOnUiThread(() -> Toast.makeText(MainActivity.this, "✗ " + clean, Toast.LENGTH_LONG).show());
            }
        }
    }

    /** GET <origin>/health → "ok" | "not-aidd" | "unreachable". */
    static String check(String origin) {
        HttpURLConnection c = null;
        try {
            c = (HttpURLConnection) new URL(origin + "/health").openConnection();
            c.setConnectTimeout(10000);
            c.setReadTimeout(10000);
            if (c.getResponseCode() != 200) return "not-aidd";
            byte[] buf = new byte[512];
            int n;
            StringBuilder sb = new StringBuilder();
            try (InputStream in = c.getInputStream()) {
                while ((n = in.read(buf)) > 0 && sb.length() < 2048) sb.append(new String(buf, 0, n, "UTF-8"));
            }
            return sb.toString().replace(" ", "").contains("\"status\":\"ok\"") ? "ok" : "not-aidd";
        } catch (Exception e) {
            return "unreachable";
        } finally {
            if (c != null) c.disconnect();
        }
    }

    @Override
    protected void onActivityResult(int request, int result, Intent data) {
        if (request != PICK_FILES || pending == null) { super.onActivityResult(request, result, data); return; }
        Uri[] picked = null;
        if (result == RESULT_OK && data != null) {
            if (data.getClipData() != null) {
                picked = new Uri[data.getClipData().getItemCount()];
                for (int i = 0; i < picked.length; i++) picked[i] = data.getClipData().getItemAt(i).getUri();
            } else if (data.getData() != null) {
                picked = new Uri[] {data.getData()};
            }
        }
        pending.onReceiveValue(picked);
        pending = null;
    }

    @Override
    public void onBackPressed() {
        if (web.canGoBack()) web.goBack();
        else super.onBackPressed();
    }

    @Override
    protected void onSaveInstanceState(Bundle out) {
        super.onSaveInstanceState(out);
        web.saveState(out);
    }

    @Override
    protected void onPause() {
        super.onPause();
        CookieManager.getInstance().flush();
    }

    @Override
    protected void onDestroy() {
        web.setVisibility(View.GONE);
        web.destroy();
        super.onDestroy();
    }
}
