package com.jiurongzhaozs.dsq;

import android.Manifest;
import android.app.Activity;
import android.app.AlertDialog;
import android.app.Dialog;
import android.app.DownloadManager;
import android.app.PictureInPictureParams;
import android.content.ActivityNotFoundException;
import android.content.Intent;
import android.content.SharedPreferences;
import android.content.pm.PackageInfo;
import android.content.pm.PackageManager;
import android.content.res.Configuration;
import android.graphics.Bitmap;
import android.graphics.Color;
import android.graphics.Path;
import android.graphics.Typeface;
import android.graphics.drawable.ColorDrawable;
import android.graphics.drawable.GradientDrawable;
import android.net.Uri;
import android.os.Build;
import android.os.Bundle;
import android.os.Environment;
import android.os.Handler;
import android.os.Looper;
import android.os.Message;
import android.provider.Settings;
import android.text.method.ScrollingMovementMethod;
import android.util.Log;
import android.util.Rational;
import android.view.Gravity;
import android.view.View;
import android.view.ViewGroup;
import android.view.Window;
import android.view.WindowInsetsController;
import android.webkit.CookieManager;
import android.webkit.ConsoleMessage;
import android.webkit.PermissionRequest;
import android.webkit.URLUtil;
import android.webkit.ValueCallback;
import android.webkit.WebChromeClient;
import android.webkit.WebResourceRequest;
import android.webkit.WebResourceResponse;
import android.webkit.WebSettings;
import android.webkit.WebView;
import android.webkit.WebViewClient;
import android.widget.Button;
import android.widget.FrameLayout;
import android.widget.LinearLayout;
import android.widget.ProgressBar;
import android.widget.ScrollView;
import android.widget.TextView;
import android.widget.Toast;

import androidx.webkit.WebViewCompat;
import androidx.webkit.WebViewFeature;

import rikka.shizuku.Shizuku;

import java.io.ByteArrayInputStream;
import java.io.ByteArrayOutputStream;
import java.io.File;
import java.io.InputStream;
import java.net.HttpURLConnection;
import java.net.URL;
import java.nio.charset.StandardCharsets;
import java.util.Collections;
import java.util.Locale;
import java.util.Map;
import java.util.regex.Matcher;
import java.util.regex.Pattern;

/**
 * Shows the unmodified official DeepSeek Harness web UI. The app is only a
 * WebView shell plus a foreground service that runs the official runtime.
 */
public final class MainActivity extends Activity {
    public static final String ACTION_OPEN_OVERLAY =
            "com.jiurongzhaozs.dsq.action.OPEN_OVERLAY";
    public static final String ACTION_OPEN_TOOLS =
            "com.jiurongzhaozs.dsq.action.OPEN_TOOLS";
    public static final String ACTION_ENTER_PIP =
            "com.jiurongzhaozs.dsq.action.ENTER_PIP";
    public static final String EXTRA_OPEN_OVERLAY = "open_overlay";
    private static final int REQUEST_SHIZUKU = 2001;

    private static final int REQUEST_FILE_CHOOSER = 1001;
    private static final int REQUEST_NOTIFICATION = 1002;
    private static final int MIN_WEBVIEW_CHROMIUM = 125;
    private static final String TAG = "DshWeb";
    private static final int STARTUP_BG = 0xFF0B1220;
    private static final int PAGE_DEFAULT_BG = 0xFFFFFFFF;
    private static final String THEME_PREFIX = "[dsq-theme] ";
    private static final Pattern THEME_BG_PATTERN =
            Pattern.compile("\"bg\"\\s*:\\s*\"(#[0-9a-fA-F]{6})\"");
    private static final Pattern THEME_DARK_PATTERN =
            Pattern.compile("\"dark\"\\s*:\\s*(true|false)");

    private final Handler handler = new Handler(Looper.getMainLooper());
    private FrameLayout root;
    private WebView webView;
    private WebView popupView;
    private ScrollView statusOverlay;
    private TextView statusText;
    private TextView logText;
    private Button actionButton;
    private ProgressBar spinner;
    private ValueCallback<Uri[]> filePathCallback;
    private String loadedUrl;
    private String compatScript;
    private volatile boolean htmlCompatFallback;
    private volatile boolean compatHtmlInjected;
    private boolean compatReloadTried;
    private String webViewPackageName;
    private String webViewVersionName;
    private int webViewChromiumMajor;
    private boolean oldWebViewWarningShown;
    private boolean oldWebViewWarningVisible;
    private String lastExternalPopupUrl;
    private long lastExternalPopupAt;
    private boolean pageVisible;
    private int pageBarColor = PAGE_DEFAULT_BG;
    private boolean pageBarDarkIcons = true;
    private boolean suppressPip;
    private boolean pendingOverlayRequest;
    private boolean pendingEnterPip;
    private int pipEnterAttempts;
    private int pipFullW;
    private int pipFullH;
    private int pipThumbAttempts;
    private long lastPipExitAt;

    private final Runnable pipThumbRetry = new Runnable() {
        @Override
        public void run() {
            if (isInPictureInPictureMode()) {
                applyPipThumbnail(null);
            }
        }
    };

    private final Runnable poll = new Runnable() {
        @Override
        public void run() {
            renderState();
            if (!pendingEnterPip) {
                captureFullscreenSize();
            }
            handler.postDelayed(this, 400L);
        }
    };

    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);
        if (Build.VERSION.SDK_INT >= 33
                && checkSelfPermission(Manifest.permission.POST_NOTIFICATIONS)
                != PackageManager.PERMISSION_GRANTED) {
            requestPermissions(
                    new String[] {Manifest.permission.POST_NOTIFICATIONS},
                    REQUEST_NOTIFICATION);
        }
        try {
            PackageInfo webViewPackage = WebView.getCurrentWebViewPackage();
            if (webViewPackage != null) {
                webViewPackageName = webViewPackage.packageName;
                webViewVersionName = webViewPackage.versionName;
                webViewChromiumMajor = chromiumMajor(webViewPackage.versionName);
            }
            Log.i(TAG, "WebView package: " + (webViewPackage == null
                    ? "unknown" : webViewPackage.packageName + " "
                    + webViewPackage.versionName)
                    + " (Chromium " + webViewChromiumMajor + ")");
        } catch (Throwable t) {
            Log.w(TAG, "WebView package query failed", t);
        }
        Log.i(TAG, "App version: " + appVersionName());

        root = new FrameLayout(this);
        root.setBackgroundColor(Color.parseColor("#0B1220"));
        webView = new WebView(this);
        configureWebView();
        root.addView(webView, new FrameLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.MATCH_PARENT));
        buildStatusOverlay();
        setContentView(root);
        applySystemBars(STARTUP_BG, false);
        startRuntime();
        handler.postDelayed(this::warnIfOldWebView, 700L);
        registerShizukuListeners();
        handleLaunchIntent(getIntent());
    }

    @Override
    protected void onStart() {
        super.onStart();
        handler.removeCallbacks(poll);
        handler.post(poll);
    }

    @Override
    public void onConfigurationChanged(Configuration newConfig) {
        super.onConfigurationChanged(newConfig);
        if (isInPictureInPictureMode()) {
            // The user resized/rotated the PiP window: recompute the thumbnail
            // scale once the new window bounds are laid out.
            pipThumbAttempts = 0;
            handler.removeCallbacks(pipThumbRetry);
            handler.postDelayed(pipThumbRetry, 80L);
        } else {
            captureFullscreenSize();
            updatePipParams();
        }
    }

    @Override
    protected void onResume() {
        super.onResume();
        suppressPip = false;
        if (webView != null) {
            applySystemBars(pageVisible ? pageBarColor : STARTUP_BG,
                    pageVisible && pageBarDarkIcons);
        }
        captureFullscreenSize();
        updatePipParams();
        if (pendingOverlayRequest) {
            pendingOverlayRequest = false;
            if (Settings.canDrawOverlays(this)) {
                startOverlayService(true);
            } else {
                Toast.makeText(this, "尚未授予“显示在其他应用上层”权限",
                        Toast.LENGTH_SHORT).show();
            }
        }
        if (pendingEnterPip) {
            scheduleEnterPip(300L);
        }
    }

    @Override
    protected void onNewIntent(Intent intent) {
        super.onNewIntent(intent);
        setIntent(intent);
        handleLaunchIntent(intent);
    }

    @Override
    protected void onUserLeaveHint() {
        super.onUserLeaveHint();
        // Android 12+ uses setAutoEnterEnabled; older versions enter PiP here.
        if (Build.VERSION.SDK_INT < 31 && pageVisible && !suppressPip
                && popupView == null && !DshOverlayService.isActive()
                && !isInPictureInPictureMode()) {
            captureFullscreenSize();
            updatePipParams();
            try {
                enterPictureInPictureMode(buildPipParams(false));
            } catch (Throwable t) {
                Log.w(TAG, "enter PiP failed", t);
            }
        }
    }

    @Override
    public void onPictureInPictureModeChanged(boolean inPip,
            Configuration newConfig) {
        super.onPictureInPictureModeChanged(inPip, newConfig);
        Log.i(TAG, "picture-in-picture=" + inPip);
        // PiP shows a live thumbnail of the fullscreen DSH page: keep the
        // WebView laid out at fullscreen size and scale it down as a whole,
        // inside the system PiP window (no custom title bar).
        if (webView != null) {
            webView.setVisibility(View.VISIBLE);
        }
        if (inPip) {
            if (statusOverlay != null) {
                statusOverlay.setVisibility(View.GONE);
            }
            pipThumbAttempts = 0;
            applyPipThumbnail(newConfig);
        } else {
            handler.removeCallbacks(pipThumbRetry);
            pipThumbAttempts = 0;
            lastPipExitAt = System.currentTimeMillis();
            resetPipThumbnail();
            applySystemBars(pageVisible ? pageBarColor : STARTUP_BG,
                    pageVisible && pageBarDarkIcons);
            renderState();
            updatePipParams();
        }
    }

    @Override
    protected void onStop() {
        super.onStop();
        handler.removeCallbacks(poll);
    }

    @Override
    protected void onDestroy() {
        handler.removeCallbacks(poll);
        closePopup();
        if (webView != null) {
            webView.stopLoading();
            webView.destroy();
            webView = null;
        }
        super.onDestroy();
    }

    @Override
    public void onBackPressed() {
        if (popupView != null) {
            if (popupView.canGoBack()) {
                popupView.goBack();
            } else {
                closePopup();
            }
            return;
        }
        if (webView != null && webView.canGoBack()) {
            webView.goBack();
        } else {
            super.onBackPressed();
        }
    }

    private void startRuntime() {
        Intent intent = new Intent(this, DshService.class)
                .setAction(DshService.ACTION_START);
        startForegroundService(intent);
    }

    private void buildStatusOverlay() {
        statusOverlay = new ScrollView(this);
        statusOverlay.setFillViewport(true);
        statusOverlay.setBackgroundColor(Color.parseColor("#0B1220"));

        LinearLayout box = new LinearLayout(this);
        box.setOrientation(LinearLayout.VERTICAL);
        box.setGravity(Gravity.CENTER_HORIZONTAL);
        box.setPadding(dp(24), dp(48), dp(24), dp(32));
        statusOverlay.addView(box, new ScrollView.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT));

        TextView title = new TextView(this);
        String version = appVersionName();
        title.setText(version == null || version.isEmpty()
                ? "DeepSeek Harness" : "DeepSeek Harness v" + version);
        title.setTextColor(Color.WHITE);
        title.setTextSize(24);
        title.setGravity(Gravity.CENTER);
        box.addView(title);

        TextView webViewInfo = new TextView(this);
        if (webViewVersionName == null || webViewVersionName.isEmpty()) {
            webViewInfo.setText("系统 WebView：版本未知");
        } else if (webViewChromiumMajor > 0
                && webViewChromiumMajor < MIN_WEBVIEW_CHROMIUM) {
            webViewInfo.setText("系统 WebView：" + webViewVersionName
                    + "（版本过低，建议更新到 Chromium "
                    + MIN_WEBVIEW_CHROMIUM + "+）");
        } else {
            webViewInfo.setText("系统 WebView：" + webViewVersionName);
        }
        webViewInfo.setTextColor(Color.parseColor("#94A3B8"));
        webViewInfo.setTextSize(13);
        webViewInfo.setGravity(Gravity.CENTER);
        LinearLayout.LayoutParams webViewInfoParams =
                new LinearLayout.LayoutParams(
                        ViewGroup.LayoutParams.MATCH_PARENT,
                        ViewGroup.LayoutParams.WRAP_CONTENT);
        webViewInfoParams.topMargin = dp(8);
        box.addView(webViewInfo, webViewInfoParams);

        spinner = new ProgressBar(this);
        LinearLayout.LayoutParams spinnerParams = new LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.WRAP_CONTENT,
                ViewGroup.LayoutParams.WRAP_CONTENT);
        spinnerParams.topMargin = dp(28);
        box.addView(spinner, spinnerParams);

        statusText = new TextView(this);
        statusText.setTextColor(Color.parseColor("#E6EDF7"));
        statusText.setTextSize(15);
        statusText.setGravity(Gravity.CENTER);
        LinearLayout.LayoutParams statusParams = new LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT);
        statusParams.topMargin = dp(18);
        box.addView(statusText, statusParams);

        actionButton = new Button(this);
        actionButton.setText("重试");
        actionButton.setVisibility(View.GONE);
        actionButton.setOnClickListener(v -> startRuntime());
        LinearLayout.LayoutParams buttonParams = new LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.WRAP_CONTENT,
                ViewGroup.LayoutParams.WRAP_CONTENT);
        buttonParams.topMargin = dp(12);
        box.addView(actionButton, buttonParams);

        logText = new TextView(this);
        logText.setTypeface(Typeface.MONOSPACE);
        logText.setTextSize(11);
        logText.setTextColor(Color.parseColor("#9FB0C7"));
        logText.setMovementMethod(new ScrollingMovementMethod());
        logText.setTextIsSelectable(true);
        LinearLayout.LayoutParams logParams = new LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT);
        logParams.topMargin = dp(18);
        box.addView(logText, logParams);

        root.addView(statusOverlay, new FrameLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.MATCH_PARENT));
    }

    private void configureWebView() {
        WebSettings settings = webView.getSettings();
        applyCommonSettings(settings);
        // The official account login pre-opens a tab and navigates it to the
        // DeepSeek authorization page. Without multiple-window support the
        // popup is blocked and the login flow cannot complete.
        settings.setSupportMultipleWindows(true);
        settings.setJavaScriptCanOpenWindowsAutomatically(true);
        CookieManager cookies = CookieManager.getInstance();
        cookies.setAcceptCookie(true);
        cookies.setAcceptThirdPartyCookies(webView, true);
        installCompatPolyfills(webView);

        webView.setWebViewClient(new WebViewClient() {
            @Override
            public boolean shouldOverrideUrlLoading(WebView view,
                    WebResourceRequest request) {
                return handleUri(request.getUrl());
            }

            @Override
            @SuppressWarnings("deprecation")
            public boolean shouldOverrideUrlLoading(WebView view, String url) {
                return handleUri(Uri.parse(url));
            }

            @Override
            public void onPageFinished(WebView view, String url) {
                Log.i(TAG, "main page finished: " + describeUrl(url));
                if (htmlCompatFallback && !compatHtmlInjected && !compatReloadTried
                        && url != null && isLoopbackHost(Uri.parse(url).getHost())) {
                    compatReloadTried = true;
                    Log.i(TAG, "reloading main page for compat HTML injection");
                    view.reload();
                }
            }

            @Override
            public void onPageStarted(WebView view, String url, Bitmap favicon) {
                Log.i(TAG, "main page started: " + describeUrl(url));
                compatHtmlInjected = false;
            }

            @Override
            public WebResourceResponse shouldInterceptRequest(
                    WebView view, WebResourceRequest request) {
                return interceptCompatHtml(request);
            }
        });

        webView.setWebChromeClient(new WebChromeClient() {
            @Override
            public boolean onShowFileChooser(WebView view,
                    ValueCallback<Uri[]> callback,
                    FileChooserParams params) {
                if (filePathCallback != null) {
                    filePathCallback.onReceiveValue(null);
                }
                filePathCallback = callback;
                Intent intent;
                try {
                    intent = params.createIntent();
                } catch (Exception e) {
                    intent = new Intent(Intent.ACTION_GET_CONTENT);
                    intent.setType("*/*");
                    intent.addCategory(Intent.CATEGORY_OPENABLE);
                }
                if (params != null
                        && params.getMode() == FileChooserParams.MODE_OPEN_MULTIPLE) {
                    intent.putExtra(Intent.EXTRA_ALLOW_MULTIPLE, true);
                }
                try {
                    suppressPipForExternalLaunch();
                    startActivityForResult(
                            Intent.createChooser(intent, "选择文件"),
                            REQUEST_FILE_CHOOSER);
                } catch (ActivityNotFoundException e) {
                    filePathCallback = null;
                    callback.onReceiveValue(null);
                    return false;
                }
                return true;
            }

            @Override
            public void onPermissionRequest(PermissionRequest request) {
                request.deny();
            }

            @Override
            public boolean onCreateWindow(WebView view, boolean isDialog,
                    boolean isUserGesture, Message resultMsg) {
                return openPopupWindow(resultMsg);
            }

            @Override
            public boolean onConsoleMessage(ConsoleMessage message) {
                return logConsoleMessage(message);
            }
        });

        webView.setDownloadListener((url, userAgent, contentDisposition,
                mimetype, contentLength) -> handleDownload(
                url, userAgent, contentDisposition, mimetype));
    }

    private void applyCommonSettings(WebSettings settings) {
        settings.setJavaScriptEnabled(true);
        settings.setDomStorageEnabled(true);
        settings.setDatabaseEnabled(true);
        settings.setAllowFileAccess(false);
        settings.setAllowContentAccess(true);
        settings.setLoadWithOverviewMode(true);
        settings.setUseWideViewPort(true);
        settings.setMixedContentMode(WebSettings.MIXED_CONTENT_NEVER_ALLOW);
        settings.setMediaPlaybackRequiresUserGesture(false);
    }

    private boolean openPopupWindow(Message resultMsg) {
        if (root == null || resultMsg == null) {
            return false;
        }
        if (popupView != null) {
            closePopup();
        }
        WebView popup = new WebView(this);
        WebSettings settings = popup.getSettings();
        applyCommonSettings(settings);
        settings.setSupportMultipleWindows(true);
        settings.setJavaScriptCanOpenWindowsAutomatically(true);
        popup.setBackgroundColor(Color.WHITE);
        popup.setVisibility(View.INVISIBLE);
        CookieManager.getInstance().setAcceptThirdPartyCookies(popup, true);
        installCompatPolyfills(popup);
        popup.setWebViewClient(new WebViewClient() {
            @Override
            public boolean shouldOverrideUrlLoading(WebView view,
                    WebResourceRequest request) {
                Log.i(TAG, "popup navigation: "
                        + describeUrl(request.getUrl().toString()));
                if (handlePopupNavigation(view, request.getUrl())) {
                    return true;
                }
                revealPopupFor(view, request.getUrl().toString());
                return false;
            }

            @Override
            @SuppressWarnings("deprecation")
            public boolean shouldOverrideUrlLoading(WebView view, String url) {
                Log.i(TAG, "popup navigation: " + describeUrl(url));
                if (handlePopupNavigation(view, url == null ? null : Uri.parse(url))) {
                    return true;
                }
                revealPopupFor(view, url);
                return false;
            }

            @Override
            public void onPageStarted(WebView view, String url, Bitmap favicon) {
                Log.i(TAG, "popup page started: " + describeUrl(url));
                // A redirect may reach the popup without passing through
                // shouldOverrideUrlLoading; never render external pages in the
                // hidden popup WebView.
                if (handlePopupNavigation(view, url == null ? null : Uri.parse(url))) {
                    view.stopLoading();
                    return;
                }
                revealPopupFor(view, url);
            }

            @Override
            public void onPageFinished(WebView view, String url) {
                Log.i(TAG, "popup page finished: " + describeUrl(url));
            }
        });

        popup.setWebChromeClient(new WebChromeClient() {
            @Override
            public void onPermissionRequest(PermissionRequest request) {
                request.deny();
            }

            @Override
            public boolean onCreateWindow(WebView view, boolean isDialog,
                    boolean isUserGesture, Message resultMsg) {
                return openPopupWindow(resultMsg);
            }

            @Override
            public void onCloseWindow(WebView window) {
                Log.i(TAG, "popup requested close: " + describeUrl(window.getUrl()));
                if (window == popupView) {
                    closePopup();
                }
            }

            @Override
            public boolean onConsoleMessage(ConsoleMessage message) {
                return logConsoleMessage(message);
            }
        });

        popup.setDownloadListener((url, userAgent, contentDisposition,
                mimetype, contentLength) -> handleDownload(
                url, userAgent, contentDisposition, mimetype));

        WebView.WebViewTransport transport = (WebView.WebViewTransport) resultMsg.obj;
        if (transport == null) {
            popup.destroy();
            return false;
        }
        root.addView(popup, new FrameLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.MATCH_PARENT));
        popupView = popup;
        updatePipParams();
        transport.setWebView(popup);
        resultMsg.sendToTarget();
        Log.i(TAG, "popup window created");
        return true;
    }

    /**
     * Keep loopback pages inside the popup WebView, but send authorization and
     * other external pages to the system browser. The login flow pre-opens an
     * about:blank popup and only navigates it once the host returns the
     * authorization URL; opening that page externally also lets the OAuth
     * callback hit the local DSH server from the browser and lets the main
     * WebView receive the signed-in account state.
     */
    private boolean handlePopupNavigation(WebView popup, Uri uri) {
        if (popup == null || uri == null) {
            return false;
        }
        String scheme = uri.getScheme();
        String url = uri.toString();
        long now = System.currentTimeMillis();
        if (url.equals(lastExternalPopupUrl) && now - lastExternalPopupAt < 1500L) {
            return true;
        }
        boolean handled = handleUri(uri);
        if (handled) {
            lastExternalPopupUrl = url;
            lastExternalPopupAt = now;
            Log.i(TAG, "popup external navigation: " + describeUrl(url));
            if ("http".equals(scheme) || "https".equals(scheme)) {
                Toast.makeText(this, "已切换到系统浏览器", Toast.LENGTH_SHORT).show();
            }
            schedulePopupClose(popup);
        }
        return handled;
    }

    private void schedulePopupClose(WebView popup) {
        final WebView target = popup;
        handler.postDelayed(() -> {
            if (popupView == target) {
                closePopup();
            }
        }, 150L);
    }

    private void revealPopupFor(WebView view, String url) {
        if (view == null || url == null) {
            return;
        }
        if (url.startsWith("about:") || url.startsWith("javascript:")) {
            return;
        }
        // The official login flow pre-opens an about:blank tab before it has
        // the authorization URL. Keep that blank tab hidden instead of
        // covering the app with a white screen.
        view.setVisibility(View.VISIBLE);
    }

    private void installCompatPolyfills(WebView target) {
        try {
            loadCompatScript();
            if (compatScript == null || compatScript.isEmpty()) {
                return;
            }
            if (!WebViewFeature.isFeatureSupported(WebViewFeature.DOCUMENT_START_SCRIPT)) {
                htmlCompatFallback = true;
                Log.w(TAG, "DOCUMENT_START_SCRIPT unsupported; using HTML injection fallback");
                return;
            }
            WebViewCompat.addDocumentStartJavaScript(
                    target, compatScript, Collections.singleton("*"));
            Log.i(TAG, "compat polyfills installed");
        } catch (Throwable t) {
            htmlCompatFallback = true;
            Log.w(TAG, "compat polyfill install failed", t);
        }
    }

    private void loadCompatScript() {
        if (compatScript != null) {
            return;
        }
        try {
            compatScript = RuntimeInstaller.readAssetText(this, "dsh_compat.js");
        } catch (Throwable t) {
            Log.w(TAG, "compat script asset unavailable", t);
        }
    }

    private WebResourceResponse interceptCompatHtml(WebResourceRequest request) {
        if (!htmlCompatFallback || compatScript == null || compatScript.isEmpty()
                || request == null || !request.isForMainFrame()) {
            return null;
        }
        HttpURLConnection connection = null;
        try {
            Uri uri = request.getUrl();
            if (uri == null || !"http".equals(uri.getScheme())
                    || uri.getHost() == null) {
                return null;
            }
            String host = uri.getHost();
            if (!isLoopbackHost(host)) {
                return null;
            }
            if (!"GET".equalsIgnoreCase(request.getMethod())
                    || uri.getQueryParameter("token") != null) {
                return null;
            }
            String path = uri.getPath();
            if (path != null && path.startsWith("/oauth/")) {
                return null;
            }
            connection = (HttpURLConnection) new URL(uri.toString()).openConnection();
            connection.setInstanceFollowRedirects(false);
            connection.setConnectTimeout(8000);
            connection.setReadTimeout(12000);
            connection.setRequestProperty("Accept", "text/html,application/xhtml+xml");
            boolean sentCookie = false;
            Map<String, String> headers = request.getRequestHeaders();
            if (headers != null) {
                for (Map.Entry<String, String> entry : headers.entrySet()) {
                    String key = entry.getKey();
                    String value = entry.getValue();
                    if (key == null || value == null) {
                        continue;
                    }
                    if ("Cookie".equalsIgnoreCase(key)) {
                        connection.setRequestProperty("Cookie", value);
                        sentCookie = true;
                    } else if ("User-Agent".equalsIgnoreCase(key)
                            || "Accept-Language".equalsIgnoreCase(key)) {
                        connection.setRequestProperty(key, value);
                    }
                }
            }
            if (!sentCookie) {
                String cookie = CookieManager.getInstance().getCookie(uri.toString());
                if (cookie != null) {
                    connection.setRequestProperty("Cookie", cookie);
                }
            }
            int status = connection.getResponseCode();
            if (status != HttpURLConnection.HTTP_OK) {
                return null;
            }
            String contentType = connection.getContentType();
            if (contentType == null
                    || !contentType.toLowerCase(Locale.US).contains("text/html")) {
                return null;
            }
            byte[] data;
            try (InputStream input = connection.getInputStream()) {
                ByteArrayOutputStream output = new ByteArrayOutputStream();
                byte[] buffer = new byte[8192];
                int read;
                while ((read = input.read(buffer)) > 0) {
                    output.write(buffer, 0, read);
                }
                data = output.toByteArray();
            }
            String html = new String(data, StandardCharsets.UTF_8);
            int head = indexOfIgnoreCase(html, "<head");
            if (head < 0) {
                return null;
            }
            int tagEnd = html.indexOf('>', head);
            if (tagEnd < 0) {
                return null;
            }
            String embedded = compatScript.replace("</script>", "<\\/script>");
            String injected = html.substring(0, tagEnd + 1)
                    + "<script>" + embedded + "</script>"
                    + html.substring(tagEnd + 1);
            Log.i(TAG, "compat HTML injected: " + describeUrl(uri.toString())
                    + " bytes=" + injected.length());
            compatHtmlInjected = true;
            return new WebResourceResponse("text/html", "utf-8",
                    new ByteArrayInputStream(injected.getBytes(StandardCharsets.UTF_8)));
        } catch (Throwable t) {
            Log.w(TAG, "compat HTML injection failed", t);
            return null;
        } finally {
            if (connection != null) {
                connection.disconnect();
            }
        }
    }

    private static int indexOfIgnoreCase(String text, String needle) {
        return text.toLowerCase(Locale.ROOT).indexOf(needle.toLowerCase(Locale.ROOT));
    }

    private static boolean isLoopbackHost(String host) {
        return "127.0.0.1".equals(host) || "localhost".equals(host)
                || "::1".equals(host);
    }

    private boolean logConsoleMessage(ConsoleMessage message) {
        if (message != null) {
            Log.i(TAG, "console[" + message.messageLevel() + "] "
                    + message.message() + " (" + message.sourceId() + ":"
                    + message.lineNumber() + ")");
            String text = message.message();
            if (text != null && text.startsWith(THEME_PREFIX)) {
                handleThemeReport(text.substring(THEME_PREFIX.length()));
            }
        }
        return true;
    }

    /**
     * The DSH page paints its own background (white by default, #151517 in
     * dark mode). Mirror that color in the status/navigation bars and flip the
     * icon tint accordingly so the system bars blend with the page like a
     * browser instead of showing a fixed dark strip.
     */
    private void handleThemeReport(String payload) {
        if (payload == null) {
            return;
        }
        int color = 0;
        Matcher bg = THEME_BG_PATTERN.matcher(payload);
        if (bg.find()) {
            try {
                color = Color.parseColor(bg.group(1));
            } catch (Throwable ignored) {
                color = 0;
            }
        }
        Matcher darkMatcher = THEME_DARK_PATTERN.matcher(payload);
        boolean darkTheme = darkMatcher.find()
                && "true".equals(darkMatcher.group(1));
        if (color == 0) {
            color = darkTheme ? 0xFF151517 : PAGE_DEFAULT_BG;
        }
        final int barColor = color;
        final boolean darkIcons = Color.luminance(barColor) > 0.5f;
        Log.i(TAG, "page theme bars: bg=#" + String.format(Locale.US, "%06X",
                barColor & 0xFFFFFF) + " darkIcons=" + darkIcons
                + " darkTheme=" + darkTheme);
        handler.post(() -> {
            pageBarColor = barColor;
            pageBarDarkIcons = darkIcons;
            if (pageVisible) {
                applySystemBars(barColor, darkIcons);
            }
        });
    }

    private void applySystemBars(int color, boolean darkIcons) {
        Window window = getWindow();
        if (window == null) {
            return;
        }
        window.setStatusBarColor(color);
        window.setNavigationBarColor(color);
        if (Build.VERSION.SDK_INT >= 29) {
            window.setStatusBarContrastEnforced(false);
            window.setNavigationBarContrastEnforced(false);
        }
        if (Build.VERSION.SDK_INT >= 30) {
            WindowInsetsController controller = window.getInsetsController();
            if (controller != null) {
                int mask = WindowInsetsController.APPEARANCE_LIGHT_STATUS_BARS
                        | WindowInsetsController.APPEARANCE_LIGHT_NAVIGATION_BARS;
                controller.setSystemBarsAppearance(darkIcons ? mask : 0, mask);
            }
        } else {
            View decor = window.getDecorView();
            int flags = decor.getSystemUiVisibility();
            flags &= ~(View.SYSTEM_UI_FLAG_LIGHT_STATUS_BAR
                    | View.SYSTEM_UI_FLAG_LIGHT_NAVIGATION_BAR);
            if (darkIcons) {
                flags |= View.SYSTEM_UI_FLAG_LIGHT_STATUS_BAR
                        | View.SYSTEM_UI_FLAG_LIGHT_NAVIGATION_BAR;
            }
            decor.setSystemUiVisibility(flags);
        }
    }

    private String appVersionName() {
        try {
            PackageInfo info = getPackageManager().getPackageInfo(getPackageName(), 0);
            return info.versionName == null ? "" : info.versionName;
        } catch (Throwable t) {
            return "";
        }
    }

    private static int chromiumMajor(String versionName) {
        if (versionName == null) {
            return 0;
        }
        int end = 0;
        while (end < versionName.length()
                && Character.isDigit(versionName.charAt(end))) {
            end++;
        }
        if (end == 0) {
            return 0;
        }
        try {
            return Integer.parseInt(versionName.substring(0, end));
        } catch (Throwable t) {
            return 0;
        }
    }

    /**
     * The official web client relies on CSS features that only recent Chromium
     * WebViews implement. JS polyfills cannot repair missing CSS support, so
     * tell the operator plainly instead of hiding the rendering failures.
     */
    private void warnIfOldWebView() {
        if (oldWebViewWarningShown || webViewChromiumMajor <= 0
                || webViewChromiumMajor >= MIN_WEBVIEW_CHROMIUM) {
            return;
        }
        oldWebViewWarningShown = true;
        String version = webViewVersionName == null
                ? "未知" : webViewVersionName;
        String message = "当前系统 WebView：" + version
                + "（Chromium " + webViewChromiumMajor + "）。\n\n"
                + "官方 DSH 界面依赖 CSS @scope、anchor positioning、"
                + "light-dark()、dvh、:has() 等现代浏览器特性。旧版 WebView "
                + "会出现菜单错位、弹窗高度异常、目录列表显示不全等问题，"
                + "JS 兼容脚本无法完全替代这些 CSS 能力。\n\n"
                + "建议把“Android System WebView”更新到 Chromium "
                + MIN_WEBVIEW_CHROMIUM + " 或更高版本，然后重新打开本应用。";
        try {
            oldWebViewWarningVisible = true;
            AlertDialog warningDialog = new AlertDialog.Builder(this)
                    .setTitle("系统 WebView 版本过低")
                    .setMessage(message)
                    .setPositiveButton("知道了", (dialog, which) -> { })
                    .setNeutralButton("WebView 应用信息",
                            (dialog, which) -> openWebViewAppInfo())
                    .create();
            warningDialog.setOnDismissListener(d -> {
                oldWebViewWarningVisible = false;
            });
            warningDialog.show();
        } catch (Throwable t) {
            oldWebViewWarningVisible = false;
            Log.w(TAG, "WebView warning dialog failed", t);
        }
    }

    private void openWebViewAppInfo() {
        if (webViewPackageName == null || webViewPackageName.isEmpty()) {
            Toast.makeText(this,
                    "请在系统设置中查找 Android System WebView",
                    Toast.LENGTH_LONG).show();
            return;
        }
        try {
            suppressPipForExternalLaunch();
            Intent intent = new Intent(
                    Settings.ACTION_APPLICATION_DETAILS_SETTINGS,
                    Uri.parse("package:" + webViewPackageName));
            startActivity(intent);
        } catch (Throwable t) {
            Toast.makeText(this,
                    "无法打开 WebView 应用信息，请手动在系统设置中查找 Android System WebView",
                    Toast.LENGTH_LONG).show();
        }
    }

    private void closePopup() {
        WebView popup = popupView;
        popupView = null;
        if (popup != null) {
            if (root != null) {
                root.removeView(popup);
            }
            try {
                popup.stopLoading();
                popup.destroy();
            } catch (Throwable ignored) {
            }
            if (webView != null) {
                webView.requestFocus();
            }
            updatePipParams();
            Log.i(TAG, "popup closed");
        }
    }

    private static String describeUrl(String url) {
        if (url == null) {
            return "null";
        }
        Uri uri = Uri.parse(url);
        String scheme = uri.getScheme() == null ? "" : uri.getScheme();
        String host = uri.getHost() == null ? "" : uri.getHost();
        String path = uri.getPath() == null ? "" : uri.getPath();
        return scheme + "://" + host + path;
    }

    private boolean handleUri(Uri uri) {
        if (uri == null) {
            return false;
        }
        String scheme = uri.getScheme();
        String host = uri.getHost();
        if ("http".equals(scheme) || "https".equals(scheme)) {
            if ("127.0.0.1".equals(host) || "localhost".equals(host)
                    || "::1".equals(host)) {
                return false;
            }
            try {
                suppressPipForExternalLaunch();
                startActivity(new Intent(Intent.ACTION_VIEW, uri));
                return true;
            } catch (ActivityNotFoundException ignored) {
                return false;
            }
        }
        if ("about".equals(scheme) || "javascript".equals(scheme)
                || "blob".equals(scheme) || "data".equals(scheme)) {
            return false;
        }
        try {
            suppressPipForExternalLaunch();
            startActivity(new Intent(Intent.ACTION_VIEW, uri));
        } catch (Exception ignored) {
        }
        return true;
    }

    private void suppressPipForExternalLaunch() {
        suppressPip = true;
        updatePipParams();
    }

    private static int gcd(int a, int b) {
        while (b != 0) {
            int t = a % b;
            a = b;
            b = t;
        }
        return a <= 0 ? 1 : a;
    }

    private PictureInPictureParams buildPipParams(boolean autoEnter) {
        // Pure system PiP: original page, system controls, no custom actions.
        // Match the PiP window to the fullscreen page aspect ratio (e.g.
        // 720x1232 -> 45:77) so the fullscreen thumbnail fills the window
        // without letterbox black bars.
        PictureInPictureParams.Builder builder =
                new PictureInPictureParams.Builder();
        int fullW = pipFullW > 0 ? pipFullW : 720;
        int fullH = pipFullH > 0 ? pipFullH : 1232;
        int g = gcd(fullW, fullH);
        builder.setAspectRatio(new Rational(fullW / g, fullH / g));
        Log.i(TAG, "PiP aspect " + (fullW / g) + ":" + (fullH / g));
        if (Build.VERSION.SDK_INT >= 31) {
            builder.setAutoEnterEnabled(autoEnter);
            builder.setSeamlessResizeEnabled(true);
        }
        return builder.build();
    }

    private void captureFullscreenSize() {
        if (isInPictureInPictureMode() || pendingEnterPip || webView == null) {
            return;
        }
        if (System.currentTimeMillis() - lastPipExitAt < 700L) {
            return;
        }
        int w = webView.getWidth();
        int h = webView.getHeight();
        if (w <= 0 || h <= 0) {
            return;
        }
        // Ignore transient layouts right after leaving PiP (e.g. 720x682 before
        // the activity has been re-laid out to fullscreen 720x1232).
        if (root != null && root.getHeight() > 0
                && h < root.getHeight() * 0.85f) {
            return;
        }
        if (pipFullW != w || pipFullH != h) {
            Log.i(TAG, "fullscreen size captured: " + w + "x" + h);
        }
        pipFullW = w;
        pipFullH = h;
    }

    private void applyPipThumbnail(Configuration config) {
        if (webView == null) {
            return;
        }
        if (pipFullW <= 0 || pipFullH <= 0) {
            captureFullscreenSize();
        }
        if (pipFullW <= 0 || pipFullH <= 0) {
            android.util.DisplayMetrics metrics = getResources().getDisplayMetrics();
            pipFullW = Math.max(1, metrics.widthPixels);
            pipFullH = Math.max(1, metrics.heightPixels);
        }
        int pipW = root != null ? root.getWidth() : 0;
        int pipH = root != null ? root.getHeight() : 0;
        if (pipW <= 0 || pipH <= 0
                || (pipW >= pipFullW * 0.9f && pipH >= pipFullH * 0.9f)) {
            pipThumbAttempts++;
            if (pipThumbAttempts <= 25) {
                Log.i(TAG, "PiP thumbnail waiting for PiP bounds w=" + pipW
                        + " h=" + pipH + " attempt=" + pipThumbAttempts);
                handler.removeCallbacks(pipThumbRetry);
                handler.postDelayed(pipThumbRetry, 80L);
            } else {
                Log.w(TAG, "PiP thumbnail bounds unavailable; keeping original size");
            }
            return;
        }
        float scale = Math.min(pipW / (float) pipFullW, pipH / (float) pipFullH);
        try {
            ViewGroup.LayoutParams raw = webView.getLayoutParams();
            if (raw instanceof FrameLayout.LayoutParams) {
                FrameLayout.LayoutParams lp = (FrameLayout.LayoutParams) raw;
                lp.width = pipFullW;
                lp.height = pipFullH;
                lp.gravity = Gravity.TOP | Gravity.START;
                lp.setMargins(0, 0, 0, 0);
                webView.setLayoutParams(lp);
            }
            webView.setPivotX(0f);
            webView.setPivotY(0f);
            webView.setScaleX(scale);
            webView.setScaleY(scale);
            webView.setTranslationX((pipW - pipFullW * scale) / 2f);
            webView.setTranslationY((pipH - pipFullH * scale) / 2f);
            if (root != null) {
                root.setBackgroundColor(pageVisible ? pageBarColor : STARTUP_BG);
            }
            Log.i(TAG, "PiP thumbnail full=" + pipFullW + "x" + pipFullH
                    + " pip=" + pipW + "x" + pipH + " scale=" + scale);
        } catch (Throwable t) {
            Log.w(TAG, "apply PiP thumbnail failed", t);
        }
    }

    private void resetPipThumbnail() {
        if (webView == null) {
            return;
        }
        try {
            webView.setScaleX(1f);
            webView.setScaleY(1f);
            webView.setTranslationX(0f);
            webView.setTranslationY(0f);
            webView.setPivotX(webView.getWidth() / 2f);
            webView.setPivotY(webView.getHeight() / 2f);
            ViewGroup.LayoutParams raw = webView.getLayoutParams();
            if (raw instanceof FrameLayout.LayoutParams) {
                FrameLayout.LayoutParams lp = (FrameLayout.LayoutParams) raw;
                lp.width = ViewGroup.LayoutParams.MATCH_PARENT;
                lp.height = ViewGroup.LayoutParams.MATCH_PARENT;
                lp.gravity = Gravity.TOP | Gravity.START;
                lp.setMargins(0, 0, 0, 0);
                webView.setLayoutParams(lp);
            }
            if (root != null) {
                root.setBackgroundColor(pageVisible ? pageBarColor : STARTUP_BG);
            }
        } catch (Throwable t) {
            Log.w(TAG, "reset PiP thumbnail failed", t);
        }
    }

    private void updatePipParams() {
        if (Build.VERSION.SDK_INT < 31 || webView == null) {
            return;
        }
        try {
            setPictureInPictureParams(buildPipParams(
                    pageVisible && !suppressPip && popupView == null
                            && !DshOverlayService.isActive()));
        } catch (Throwable t) {
            Log.w(TAG, "set PiP params failed", t);
        }
    }

    private void handleLaunchIntent(Intent intent) {
        if (intent == null) {
            return;
        }
        if (ACTION_ENTER_PIP.equals(intent.getAction())) {
            requestSystemPip();
            return;
        }
        if (ACTION_OPEN_OVERLAY.equals(intent.getAction())
                || intent.getBooleanExtra(EXTRA_OPEN_OVERLAY, false)) {
            requestOverlayMode();
            return;
        }
        if (ACTION_OPEN_TOOLS.equals(intent.getAction())) {
            showToolsDialog();
        }
    }

    private void registerShizukuListeners() {
        try {
            Shizuku.addBinderReceivedListenerSticky(
                    () -> Log.i(TAG, "Shizuku binder received"));
            Shizuku.addBinderDeadListener(
                    () -> Log.i(TAG, "Shizuku binder dead"));
            Shizuku.addRequestPermissionResultListener((requestCode, grantResult) -> {
                if (requestCode != REQUEST_SHIZUKU) {
                    return;
                }
                Log.i(TAG, "Shizuku permission result: " + grantResult);
                Toast.makeText(this,
                        grantResult == PackageManager.PERMISSION_GRANTED
                                ? "Shizuku 已授权" : "Shizuku 授权被拒绝",
                        Toast.LENGTH_SHORT).show();
            });
        } catch (Throwable t) {
            Log.w(TAG, "Shizuku listener registration failed", t);
        }
    }

    private void showToolsDialog() {
        boolean root = ShellBridge.probeRoot();
        boolean binder = ShellBridge.isShizukuBinderAlive();
        boolean granted = ShellBridge.isShizukuGranted();
        String shizukuPackage = shizukuPackage();
        boolean shizukuInstalled = shizukuPackage != null;
        String shizukuText;
        if (granted) {
            shizukuText = "已连接且已授权";
        } else if (binder) {
            shizukuText = "已连接但未授权";
        } else if (shizukuInstalled) {
            shizukuText = "已安装，但 Shizuku 服务未运行";
        } else {
            shizukuText = "未安装";
        }
        boolean accessibility = isAccessibilityServiceEnabled();
        boolean overlay = Settings.canDrawOverlays(this);
        int dotOk = 0xFF34D399;
        int dotWarn = 0xFFFBBF24;
        int dotBad = 0xFFF87171;
        try {
            Dialog dialog = new Dialog(this);
            dialog.requestWindowFeature(Window.FEATURE_NO_TITLE);
            LinearLayout card = new LinearLayout(this);
            card.setOrientation(LinearLayout.VERTICAL);
            card.setBackground(roundBackground(0xFF101C30, 24, 0xFF243653));
            card.setPadding(dp(20), dp(18), dp(20), dp(14));

            LinearLayout header = new LinearLayout(this);
            header.setOrientation(LinearLayout.HORIZONTAL);
            header.setGravity(Gravity.CENTER_VERTICAL);
            LinearLayout headerText = new LinearLayout(this);
            headerText.setOrientation(LinearLayout.VERTICAL);
            TextView title = new TextView(this);
            title.setText("工具与权限");
            title.setTextColor(0xFFF2F6FC);
            title.setTextSize(21);
            title.setTypeface(Typeface.create("sans-serif-medium", Typeface.NORMAL));
            headerText.addView(title);
            TextView subtitle = new TextView(this);
            subtitle.setText("AI 操控手机 · 悬浮窗、画中画与虚拟屏");
            subtitle.setTextColor(0xFF93A5C0);
            subtitle.setTextSize(12);
            subtitle.setPadding(0, dp(3), 0, 0);
            headerText.addView(subtitle);
            header.addView(headerText, new LinearLayout.LayoutParams(0,
                    ViewGroup.LayoutParams.WRAP_CONTENT, 1f));
            TextView closeX = new TextView(this);
            closeX.setText("×");
            closeX.setTextColor(0xFFB6C4DB);
            closeX.setTextSize(22);
            closeX.setGravity(Gravity.CENTER);
            closeX.setBackground(roundBackground(0xFF17263F, 14, 0xFF2A3B57));
            closeX.setOnClickListener(v -> dialog.dismiss());
            header.addView(closeX, new LinearLayout.LayoutParams(dp(38), dp(38)));
            card.addView(header);

            LinearLayout statusCard = new LinearLayout(this);
            statusCard.setOrientation(LinearLayout.VERTICAL);
            statusCard.setBackground(roundBackground(0xFF0D1829, 18, 0xFF1D2E48));
            statusCard.setPadding(dp(14), dp(6), dp(14), dp(6));
            LinearLayout.LayoutParams statusParams = new LinearLayout.LayoutParams(
                    ViewGroup.LayoutParams.MATCH_PARENT,
                    ViewGroup.LayoutParams.WRAP_CONTENT);
            statusParams.setMargins(0, dp(14), 0, 0);
            card.addView(statusCard, statusParams);
            statusCard.addView(statusRow("root", root ? "可用" : "不可用",
                    root ? dotOk : dotBad));
            statusCard.addView(statusRow("Shizuku", shizukuText,
                    granted ? dotOk : (binder || shizukuInstalled ? dotWarn : dotBad)));
            statusCard.addView(statusRow("无障碍屏幕助手",
                    accessibility ? "已开启" : "未开启",
                    accessibility ? dotOk : dotWarn));
            statusCard.addView(statusRow("悬浮窗权限",
                    overlay ? "已授权" : "未授权", overlay ? dotOk : dotWarn));

            TextView note = new TextView(this);
            note.setText("悬浮窗可交互；拖到屏幕最左/最右侧松手自动收成悬浮球，点悬浮球回到悬浮窗。"
                    + "画中画使用系统默认窗口；悬浮窗权限同时用于虚拟屏预览。");
            note.setTextColor(0xFF7E92B2);
            note.setTextSize(11);
            note.setLineSpacing(dp(2), 1f);
            LinearLayout.LayoutParams noteParams = new LinearLayout.LayoutParams(
                    ViewGroup.LayoutParams.MATCH_PARENT,
                    ViewGroup.LayoutParams.WRAP_CONTENT);
            noteParams.setMargins(dp(2), dp(12), dp(2), dp(4));
            card.addView(note, noteParams);

            card.addView(dialogAction(dialog, "悬浮球设置",
                    "颜色、大小、透明度与贴边方式",
                    0xFF1B3A70, 0xFF3B6FD8, 0xFFE6F0FF, 0xFFA9C2E8,
                    () -> openOverlaySettings()));
            card.addView(dialogAction(dialog, "授权 Shizuku",
                    "无线调试启动后，返回本应用完成授权",
                    0xFF17263F, 0xFF2A3D5C, 0xFFF2F6FC, 0xFF93A5C0,
                    this::requestShizukuPermission));
            card.addView(dialogAction(dialog, "开启无障碍",
                    "在系统无障碍设置中启用 DSQ 屏幕助手",
                    0xFF17263F, 0xFF2A3D5C, 0xFFF2F6FC, 0xFF93A5C0,
                    this::openAccessibilitySettings));
            card.addView(dialogAction(dialog, "打开悬浮窗",
                    "可交互；拖到屏幕最侧边自动收成悬浮球",
                    0xFF1B3A70, 0xFF3B6FD8, 0xFFE6F0FF, 0xFFA9C2E8,
                    this::requestOverlayMode));
            card.addView(dialogAction(dialog, "进入画中画（系统默认）",
                    "用系统画中画窗口悬浮显示 DSH 全屏缩略",
                    0xFF17263F, 0xFF2A3D5C, 0xFFF2F6FC, 0xFF93A5C0,
                    this::requestSystemPip));

            TextView close = new TextView(this);
            close.setText("关闭");
            close.setTextColor(0xFF93A5C0);
            close.setTextSize(13);
            close.setGravity(Gravity.CENTER);
            close.setPadding(0, dp(8), 0, dp(2));
            close.setOnClickListener(v -> dialog.dismiss());
            card.addView(close, new LinearLayout.LayoutParams(
                    ViewGroup.LayoutParams.MATCH_PARENT,
                    ViewGroup.LayoutParams.WRAP_CONTENT));

            ScrollView scroll = new ScrollView(this);
            scroll.setFillViewport(true);
            scroll.setVerticalScrollBarEnabled(false);
            scroll.addView(card, new ScrollView.LayoutParams(
                    ViewGroup.LayoutParams.MATCH_PARENT,
                    ViewGroup.LayoutParams.WRAP_CONTENT));
            dialog.setContentView(scroll);
            dialog.show();
            Window dialogWindow = dialog.getWindow();
            if (dialogWindow != null) {
                dialogWindow.setBackgroundDrawable(new ColorDrawable(Color.TRANSPARENT));
                int width = Math.min(dp(380),
                        getResources().getDisplayMetrics().widthPixels - dp(28));
                int maxHeight = Math.max(dp(260),
                        getResources().getDisplayMetrics().heightPixels - dp(32));
                scroll.measure(
                        View.MeasureSpec.makeMeasureSpec(width, View.MeasureSpec.AT_MOST),
                        View.MeasureSpec.makeMeasureSpec(maxHeight, View.MeasureSpec.AT_MOST));
                int height = Math.min(maxHeight, scroll.getMeasuredHeight());
                dialogWindow.setLayout(width, height);
                dialogWindow.setGravity(Gravity.CENTER);
            }
        } catch (Throwable t) {
            Log.w(TAG, "tools dialog failed", t);
        }
    }

    private GradientDrawable roundBackground(int fill, float radiusDp, int strokeColor) {
        GradientDrawable drawable = new GradientDrawable();
        drawable.setColor(fill);
        drawable.setCornerRadius(dp(Math.round(radiusDp)));
        if (strokeColor != 0) {
            drawable.setStroke(dp(1), strokeColor);
        }
        return drawable;
    }

    private View statusRow(String label, String value, int dotColor) {
        LinearLayout row = new LinearLayout(this);
        row.setOrientation(LinearLayout.HORIZONTAL);
        row.setGravity(Gravity.CENTER_VERTICAL);
        row.setPadding(0, dp(7), 0, dp(7));
        View dot = new View(this);
        GradientDrawable dotBg = new GradientDrawable();
        dotBg.setShape(GradientDrawable.OVAL);
        dotBg.setColor(dotColor);
        dot.setBackground(dotBg);
        row.addView(dot, new LinearLayout.LayoutParams(dp(8), dp(8)));
        TextView labelView = new TextView(this);
        labelView.setText(label);
        labelView.setTextColor(0xFFB6C4DB);
        labelView.setTextSize(13);
        LinearLayout.LayoutParams labelParams = new LinearLayout.LayoutParams(0,
                ViewGroup.LayoutParams.WRAP_CONTENT, 1f);
        labelParams.setMargins(dp(9), 0, dp(8), 0);
        row.addView(labelView, labelParams);
        TextView valueView = new TextView(this);
        valueView.setText(value);
        valueView.setTextColor(0xFFE6EDF7);
        valueView.setTextSize(12);
        valueView.setGravity(Gravity.END);
        row.addView(valueView);
        return row;
    }

    private View dialogAction(Dialog dialog, String title, String subtitle,
            int fill, int stroke,
            int titleColor, int subtitleColor, Runnable action) {
        LinearLayout row = new LinearLayout(this);
        row.setOrientation(LinearLayout.VERTICAL);
        row.setBackground(roundBackground(fill, 16, stroke));
        row.setPadding(dp(16), dp(7), dp(16), dp(7));
        row.setClickable(true);
        TextView titleView = new TextView(this);
        titleView.setText(title);
        titleView.setTextColor(titleColor);
        titleView.setTextSize(14);
        titleView.setTypeface(Typeface.create("sans-serif-medium", Typeface.NORMAL));
        row.addView(titleView);
        TextView subtitleView = new TextView(this);
        subtitleView.setText(subtitle);
        subtitleView.setTextColor(subtitleColor);
        subtitleView.setTextSize(11);
        subtitleView.setPadding(0, dp(2), 0, 0);
        row.addView(subtitleView);
        row.setOnClickListener(v -> {
            dialog.dismiss();
            action.run();
        });
        LinearLayout.LayoutParams params = new LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT);
        params.setMargins(0, dp(10), 0, 0);
        row.setLayoutParams(params);
        return row;
    }

    private void requestShizukuPermission() {
        try {
            if (Shizuku.pingBinder()) {
                if (Shizuku.checkSelfPermission()
                        == PackageManager.PERMISSION_GRANTED) {
                    Toast.makeText(this, "Shizuku 已授权", Toast.LENGTH_SHORT).show();
                    return;
                }
                Shizuku.requestPermission(REQUEST_SHIZUKU);
                return;
            }
            String shizukuPackage = shizukuPackage();
            if (shizukuPackage != null) {
                Intent launch = getPackageManager()
                        .getLaunchIntentForPackage(shizukuPackage);
                if (launch != null) {
                    suppressPipForExternalLaunch();
                    startActivity(launch);
                    Toast.makeText(this,
                            "请先在 Shizuku 中用无线调试启动服务，再回来授权",
                            Toast.LENGTH_LONG).show();
                    return;
                }
            }
            Toast.makeText(this,
                    "请先安装 Shizuku 并用无线调试启动，再回来授权",
                    Toast.LENGTH_LONG).show();
        } catch (Throwable t) {
            Log.w(TAG, "Shizuku permission request failed", t);
            Toast.makeText(this, "请求 Shizuku 授权失败：" + t.getMessage(),
                    Toast.LENGTH_LONG).show();
        }
    }

    private void openAccessibilitySettings() {
        try {
            suppressPipForExternalLaunch();
            Intent intent = new Intent(Settings.ACTION_ACCESSIBILITY_SETTINGS);
            startActivity(intent);
            Toast.makeText(this,
                    "请在无障碍中找到并开启“DSQ 屏幕助手”", Toast.LENGTH_LONG).show();
        } catch (Throwable t) {
            Toast.makeText(this, "无法打开无障碍设置", Toast.LENGTH_SHORT).show();
        }
    }

    private boolean isPackageInstalled(String packageName) {
        try {
            getPackageManager().getPackageInfo(packageName, 0);
            return true;
        } catch (Throwable t) {
            return false;
        }
    }

    private String shizukuPackage() {
        String[] candidates = {"moe.shizuku.privileged.api", "moe.shizuku.manager"};
        for (int i = 0; i < candidates.length; i++) {
            if (isPackageInstalled(candidates[i])) {
                return candidates[i];
            }
        }
        return null;
    }

    private boolean isAccessibilityServiceEnabled() {
        try {
            String enabled = Settings.Secure.getString(getContentResolver(),
                    Settings.Secure.ENABLED_ACCESSIBILITY_SERVICES);
            if (enabled == null) {
                return false;
            }
            String expected = getPackageName() + "/" + AccessibilityService.class.getName();
            String shortExpected = getPackageName() + "/.AccessibilityService";
            String[] entries = enabled.split(":");
            for (int i = 0; i < entries.length; i++) {
                if (expected.equals(entries[i]) || shortExpected.equals(entries[i])) {
                    return true;
                }
            }
        } catch (Throwable ignored) {
        }
        return false;
    }

    private void openOverlaySettings() {
        try {
            startActivity(new Intent(this, OverlaySettingsActivity.class));
        } catch (Throwable t) {
            Toast.makeText(this, "无法打开悬浮球设置", Toast.LENGTH_SHORT).show();
        }
    }

    private void requestOverlayMode() {
        suppressPipForExternalLaunch();
        if (Settings.canDrawOverlays(this)) {
            startOverlayService(true);
            return;
        }
        pendingOverlayRequest = true;
        try {
            startActivity(new Intent(Settings.ACTION_MANAGE_OVERLAY_PERMISSION,
                    Uri.parse("package:" + getPackageName())));
        } catch (Throwable t) {
            pendingOverlayRequest = false;
            suppressPip = false;
            updatePipParams();
            Toast.makeText(this, "无法打开悬浮窗权限设置",
                    Toast.LENGTH_SHORT).show();
        }
    }

    private void startOverlayService(boolean openWindow) {
        suppressPip = true;
        updatePipParams();
        try {
            Intent intent = new Intent(this, DshOverlayService.class)
                    .setAction(DshOverlayService.ACTION_SHOW)
                    .putExtra(DshOverlayService.EXTRA_OPEN_WINDOW, openWindow);
            startForegroundService(intent);
        } catch (Throwable t) {
            Log.w(TAG, "start overlay service failed", t);
            Toast.makeText(this, "启动悬浮窗失败", Toast.LENGTH_SHORT).show();
        }
        handler.postDelayed(this::updatePipParams, 500L);
    }

    private void requestSystemPip() {
        if (DshOverlayService.isActive()) {
            try {
                stopService(new Intent(this, DshOverlayService.class));
            } catch (Throwable ignored) {
            }
        }
        captureFullscreenSize();
        updatePipParams();
        pendingEnterPip = true;
        pipEnterAttempts = 0;
        scheduleEnterPip(300L);
    }

    private void scheduleEnterPip(long delayMs) {
        handler.removeCallbacks(enterPipRunnable);
        handler.postDelayed(enterPipRunnable, delayMs);
    }

    private final Runnable enterPipRunnable = new Runnable() {
        @Override
        public void run() {
            if (!pendingEnterPip) {
                return;
            }
            if (isFinishing() || isDestroyed()) {
                pendingEnterPip = false;
                return;
            }
            if (isInPictureInPictureMode()) {
                pendingEnterPip = false;
                return;
            }
            if (!pageVisible || suppressPip || popupView != null) {
                pipEnterAttempts++;
                if (pipEnterAttempts <= 20) {
                    handler.postDelayed(this, 500L);
                } else {
                    pendingEnterPip = false;
                }
                return;
            }
            captureFullscreenSize();
            updatePipParams();
            try {
                boolean entered = enterPictureInPictureMode(buildPipParams(false));
                if (entered) {
                    pendingEnterPip = false;
                } else {
                    pipEnterAttempts++;
                    if (pipEnterAttempts <= 20) {
                        handler.postDelayed(this, 500L);
                    } else {
                        pendingEnterPip = false;
                        Toast.makeText(MainActivity.this,
                                "当前无法进入系统画中画", Toast.LENGTH_SHORT).show();
                    }
                }
            } catch (Throwable t) {
                Log.w(TAG, "enter system PiP failed", t);
                pipEnterAttempts++;
                if (pipEnterAttempts <= 20) {
                    handler.postDelayed(this, 500L);
                } else {
                    pendingEnterPip = false;
                    Toast.makeText(MainActivity.this,
                            "当前无法进入系统画中画", Toast.LENGTH_SHORT).show();
                }
            }
        }
    };

    private void openOverlayPermissionSettings() {
        try {
            startActivity(new Intent(Settings.ACTION_MANAGE_OVERLAY_PERMISSION,
                    Uri.parse("package:" + getPackageName())));
        } catch (Throwable t) {
            Toast.makeText(this, "无法打开悬浮窗权限设置",
                    Toast.LENGTH_SHORT).show();
        }
    }

    private void handleDownload(String url, String userAgent,
            String contentDisposition, String mimetype) {
        if (url == null || !(url.startsWith("http://") || url.startsWith("https://"))) {
            Toast.makeText(this, "此链接暂不支持直接下载", Toast.LENGTH_SHORT).show();
            return;
        }
        try {
            String fileName = URLUtil.guessFileName(url, contentDisposition, mimetype);
            DownloadManager.Request request = new DownloadManager.Request(Uri.parse(url));
            request.setMimeType(mimetype);
            if (userAgent != null) {
                request.addRequestHeader("User-Agent", userAgent);
            }
            String cookie = CookieManager.getInstance().getCookie(url);
            if (cookie != null) {
                request.addRequestHeader("Cookie", cookie);
            }
            request.setTitle(fileName);
            request.setNotificationVisibility(
                    DownloadManager.Request.VISIBILITY_VISIBLE_NOTIFY_COMPLETED);
            request.setDestinationInExternalPublicDir(
                    Environment.DIRECTORY_DOWNLOADS, fileName);
            DownloadManager manager =
                    (DownloadManager) getSystemService(DOWNLOAD_SERVICE);
            manager.enqueue(request);
            Toast.makeText(this, "开始下载: " + fileName, Toast.LENGTH_SHORT).show();
        } catch (Exception e) {
            Toast.makeText(this, "下载失败: " + e.getMessage(), Toast.LENGTH_LONG).show();
        }
    }

    @Override
    @SuppressWarnings("deprecation")
    protected void onActivityResult(int requestCode, int resultCode, Intent data) {
        if (requestCode != REQUEST_FILE_CHOOSER) {
            super.onActivityResult(requestCode, resultCode, data);
            return;
        }
        if (filePathCallback == null) {
            return;
        }
        Uri[] results = null;
        if (resultCode == RESULT_OK && data != null) {
            if (data.getClipData() != null) {
                int count = data.getClipData().getItemCount();
                results = new Uri[count];
                for (int i = 0; i < count; i++) {
                    results[i] = data.getClipData().getItemAt(i).getUri();
                }
            } else if (data.getData() != null) {
                results = new Uri[] {data.getData()};
            }
        }
        filePathCallback.onReceiveValue(results);
        filePathCallback = null;
    }

    private void renderState() {
        RuntimeState.Phase phase = RuntimeState.phase;
        String url = RuntimeState.url;
        if (phase == RuntimeState.Phase.READY && url != null && !url.isEmpty()) {
            if (!url.equals(loadedUrl)) {
                loadedUrl = url;
                webView.loadUrl(url);
            }
            webView.setVisibility(View.VISIBLE);
            statusOverlay.setVisibility(View.GONE);
            actionButton.setVisibility(View.GONE);
            spinner.setVisibility(View.GONE);
            if (!pageVisible) {
                pageVisible = true;
                applySystemBars(pageBarColor, pageBarDarkIcons);
                updatePipParams();
                if (pendingEnterPip) {
                    scheduleEnterPip(250L);
                }
            }
            return;
        }
        if (pageVisible) {
            pageVisible = false;
            applySystemBars(STARTUP_BG, false);
            updatePipParams();
        }
        webView.setVisibility(View.INVISIBLE);
        statusOverlay.setVisibility(View.VISIBLE);
        statusText.setText(RuntimeState.detail == null ? "" : RuntimeState.detail);
        logText.setText(RuntimeState.logTail == null ? "" : RuntimeState.logTail);
        if (phase == RuntimeState.Phase.ERROR || phase == RuntimeState.Phase.STOPPED) {
            spinner.setVisibility(View.GONE);
            actionButton.setVisibility(View.VISIBLE);
            actionButton.setText(phase == RuntimeState.Phase.STOPPED ? "启动" : "重试");
        } else {
            spinner.setVisibility(View.VISIBLE);
            actionButton.setVisibility(View.GONE);
        }
    }

    private int dp(int value) {
        return Math.round(value * getResources().getDisplayMetrics().density);
    }
}
