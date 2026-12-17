package com.jiurongzhaozs.dsq;

import android.Manifest;
import android.app.Activity;
import android.app.AlertDialog;
import android.app.Dialog;
import android.app.DownloadManager;
import android.app.PendingIntent;
import android.app.PictureInPictureParams;
import android.app.RemoteAction;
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
import android.graphics.drawable.Icon;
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
import android.util.TypedValue;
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

import org.json.JSONObject;

import rikka.shizuku.Shizuku;

import java.io.ByteArrayInputStream;
import java.io.ByteArrayOutputStream;
import java.io.File;
import java.io.InputStream;
import java.net.HttpURLConnection;
import java.net.URL;
import java.nio.charset.StandardCharsets;
import java.util.ArrayList;
import java.util.Collections;
import java.util.List;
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
    public static final String ACTION_EXIT_PIP =
            "com.jiurongzhaozs.dsq.action.EXIT_PIP";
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
    private boolean overlayPromptShowing;
    private View pipOverlay;
    private TextView pipStatusView;
    private TextView pipSessionView;
    private View pipStatusDot;
    private TextView pipUserLabel;
    private TextView pipUserView;
    private View pipDivider;
    private TextView pipAssistantLabel;
    private TextView pipAssistantView;
    private boolean pipConversationLoaded;
    private boolean pipReplyPending;
    private boolean pipExtractInFlight;
    private long lastPipExtractAt;
    private String pipUserText = "";
    private String pipAssistantText = "";

    private final Runnable poll = new Runnable() {
        @Override
        public void run() {
            renderState();
            if (isInPictureInPictureMode()) {
                maybeRefreshPipConversation();
                updatePipOverlay();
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
    protected void onResume() {
        super.onResume();
        suppressPip = false;
        if (webView != null) {
            applySystemBars(pageVisible ? pageBarColor : STARTUP_BG,
                    pageVisible && pageBarDarkIcons);
        }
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
        if (inPip) {
            ensurePipOverlay();
            if (webView != null) {
                webView.setVisibility(View.INVISIBLE);
            }
            if (statusOverlay != null) {
                statusOverlay.setVisibility(View.GONE);
            }
            if (pipOverlay != null) {
                pipOverlay.setVisibility(View.VISIBLE);
            }
            if (root != null) {
                root.setBackgroundColor(Color.parseColor("#0B1220"));
            }
            pipConversationLoaded = false;
            pipReplyPending = false;
            pipExtractInFlight = false;
            pipUserText = "";
            pipAssistantText = "";
            lastPipExtractAt = 0L;
            updatePipOverlay();
            refreshPipConversation();
        } else {
            if (pipOverlay != null) {
                pipOverlay.setVisibility(View.GONE);
            }
            if (webView != null) {
                webView.setVisibility(View.VISIBLE);
            }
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
                if (url != null && isLoopbackHost(Uri.parse(url).getHost())) {
                    handler.postDelayed(MainActivity.this::maybeShowOverlayPrompt,
                            1600L);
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
                maybeShowOverlayPrompt();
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

    private PictureInPictureParams buildPipParams(boolean autoEnter) {
        PictureInPictureParams.Builder builder =
                new PictureInPictureParams.Builder();
        builder.setAspectRatio(new Rational(9, 16));
        try {
            List<RemoteAction> actions = new ArrayList<>();
            Intent expandIntent = new Intent(this, MainActivity.class);
            expandIntent.setAction(ACTION_EXIT_PIP);
            expandIntent.setFlags(Intent.FLAG_ACTIVITY_NEW_TASK
                    | Intent.FLAG_ACTIVITY_CLEAR_TOP
                    | Intent.FLAG_ACTIVITY_SINGLE_TOP);
            PendingIntent expandPending = PendingIntent.getActivity(
                    this, 610, expandIntent,
                    PendingIntent.FLAG_UPDATE_CURRENT | PendingIntent.FLAG_IMMUTABLE);
            actions.add(new RemoteAction(
                    Icon.createWithResource(this, R.drawable.ic_pip_expand),
                    "全屏", "返回 DSH 全屏", expandPending));
            Intent overlayIntent = new Intent(this, DshOverlayService.class)
                    .setAction(DshOverlayService.ACTION_SHOW)
                    .putExtra(DshOverlayService.EXTRA_OPEN_WINDOW, true);
            PendingIntent overlayPending = PendingIntent.getService(
                    this, 611, overlayIntent,
                    PendingIntent.FLAG_UPDATE_CURRENT | PendingIntent.FLAG_IMMUTABLE);
            actions.add(new RemoteAction(
                    Icon.createWithResource(this, R.drawable.ic_pip_overlay),
                    "悬浮窗", "在悬浮窗中打开 DSH", overlayPending));
            builder.setActions(actions);
        } catch (Throwable t) {
            Log.w(TAG, "PiP actions failed", t);
        }
        if (Build.VERSION.SDK_INT >= 31) {
            builder.setAutoEnterEnabled(autoEnter);
            builder.setSeamlessResizeEnabled(true);
            try {
                builder.setTitle("DSH");
                String session = pipSessionTitle();
                builder.setSubtitle(session.isEmpty() ? "DeepSeek Harness" : session);
            } catch (Throwable ignored) {
            }
        }
        return builder.build();
    }

    private String pipSessionTitle() {
        try {
            if (webView == null) {
                return "";
            }
            String title = webView.getTitle();
            if (title == null) {
                return "";
            }
            title = title.trim();
            if (title.isEmpty() || title.startsWith("http://")
                    || title.startsWith("https://")) {
                return "";
            }
            int cut = title.lastIndexOf(" — ");
            if (cut > 0) {
                title = title.substring(0, cut).trim();
            }
            cut = title.lastIndexOf(" - ");
            if (cut > 0 && title.length() - cut < 32) {
                title = title.substring(0, cut).trim();
            }
            String lower = title.toLowerCase(Locale.US);
            if (lower.equals("deepseek harness") || lower.equals("dsh")
                    || lower.equals("deepseek")) {
                return "";
            }
            if (title.length() > 26) {
                title = title.substring(0, 25) + "…";
            }
            return title;
        } catch (Throwable t) {
            return "";
        }
    }

    private static final String PIP_CONVERSATION_JS =
            "(function(){try{"
            + "var out={messages:[]};"
            + "var nodes=document.querySelectorAll('[data-chat-flow-kind]');"
            + "var list=[];"
            + "for(var i=0;i<nodes.length;i++){"
            + "var el=nodes[i];"
            + "if(el.hidden||el.closest('[hidden]'))continue;"
            + "var kind=el.getAttribute('data-chat-flow-kind');"
            + "if(kind!=='user'&&kind!=='steering'&&kind!=='question-reply'&&kind!=='assistant-step')continue;"
            + "var part=el.getAttribute('data-chat-group-part')||'';"
            + "if(kind==='assistant-step'&&part==='reasoning')continue;"
            + "if(el.getAttribute('data-turn-process-hidden'))continue;"
            + "var r=el.getBoundingClientRect();"
            + "if(r.width<2||r.height<2)continue;"
            + "var t=(el.innerText||'').replace(/\\u00a0/g,' ').replace(/[ \\t]+/g,' ').replace(/\\n{2,}/g,'\\n').trim();"
            + "if(!t)continue;"
            + "if(kind!=='assistant-step'){"
            + "t=t.replace(/\\s*\\d{1,2}:\\d{2}(?::\\d{2})?\\s*$/,'').trim();"
            + "t=t.replace(/\\s*(复制|编辑|删除|重新发送|重试|引用)\\s*$/,'').trim();"
            + "}"
            + "if(!t)continue;"
            + "list.push({k:kind==='assistant-step'?'assistant':'user',t:t});"
            + "}"
            + "out.messages=list.slice(-8);"
            + "return JSON.stringify(out);"
            + "}catch(e){return JSON.stringify({messages:[],error:String(e)});}})()";

    private void maybeRefreshPipConversation() {
        long now = System.currentTimeMillis();
        if (!pipExtractInFlight && now - lastPipExtractAt > 900L) {
            refreshPipConversation();
        }
    }

    private void refreshPipConversation() {
        if (webView == null || pipExtractInFlight) {
            return;
        }
        pipExtractInFlight = true;
        lastPipExtractAt = System.currentTimeMillis();
        webView.evaluateJavascript(PIP_CONVERSATION_JS, value -> {
            pipExtractInFlight = false;
            try {
                String raw = new JSONObject("{\"s\":" + value + "}").getString("s");
                JSONObject obj = new JSONObject(raw);
                org.json.JSONArray arr = obj.optJSONArray("messages");
                String lastUser = "";
                String lastAssistant = "";
                int lastUserIndex = -1;
                int lastAssistantIndex = -1;
                if (arr != null) {
                    for (int i = 0; i < arr.length(); i++) {
                        JSONObject item = arr.optJSONObject(i);
                        if (item == null) {
                            continue;
                        }
                        String kind = item.optString("k", "");
                        String text = item.optString("t", "").trim();
                        if (text.isEmpty()) {
                            continue;
                        }
                        if ("assistant".equals(kind)) {
                            lastAssistant = text;
                            lastAssistantIndex = i;
                        } else {
                            lastUser = text;
                            lastUserIndex = i;
                        }
                    }
                }
                pipReplyPending = lastUserIndex >= 0 && lastAssistantIndex < lastUserIndex;
                if (pipReplyPending) {
                    lastAssistant = "";
                }
                pipUserText = lastUser;
                pipAssistantText = lastAssistant;
                pipConversationLoaded = true;
                updatePipOverlay();
            } catch (Throwable t) {
                Log.w(TAG, "PiP conversation extract failed", t);
                if (!pipConversationLoaded) {
                    pipConversationLoaded = true;
                    updatePipOverlay();
                }
            }
        });
    }

    private void applyPipConversation() {
        if (pipOverlay == null || pipUserView == null) {
            return;
        }
        boolean hasUser = pipUserText != null && !pipUserText.isEmpty();
        boolean hasAssistant = pipAssistantText != null && !pipAssistantText.isEmpty();
        if (!pipConversationLoaded) {
            setConversationPlaceholder("正在读取对话…");
            return;
        }
        if (!hasUser && !hasAssistant && !pipReplyPending) {
            setConversationPlaceholder("暂无对话");
            return;
        }
        if (hasUser) {
            pipUserLabel.setVisibility(View.VISIBLE);
            pipUserView.setVisibility(View.VISIBLE);
            pipUserView.setText(pipUserText);
        } else {
            pipUserLabel.setVisibility(View.GONE);
            pipUserView.setVisibility(View.GONE);
        }
        if (pipReplyPending) {
            pipDivider.setVisibility(View.VISIBLE);
            pipAssistantLabel.setVisibility(View.VISIBLE);
            pipAssistantView.setVisibility(View.VISIBLE);
            pipAssistantView.setText("正在回复…");
            pipAssistantView.setTextColor(0xFF8EA2BF);
            pipAssistantView.setTypeface(Typeface.create("sans-serif",
                    Typeface.ITALIC));
            pipAssistantView.setMaxLines(2);
            return;
        }
        if (hasAssistant) {
            pipDivider.setVisibility(hasUser ? View.VISIBLE : View.GONE);
            pipAssistantLabel.setVisibility(View.VISIBLE);
            pipAssistantView.setVisibility(View.VISIBLE);
            pipAssistantView.setText(pipAssistantText);
            pipAssistantView.setTextColor(0xFFD5E0F0);
            pipAssistantView.setTypeface(Typeface.create("sans-serif", Typeface.NORMAL));
            pipAssistantView.setMaxLines(hasUser ? 4 : 6);
        } else {
            pipDivider.setVisibility(View.GONE);
            pipAssistantLabel.setVisibility(View.GONE);
            pipAssistantView.setVisibility(View.GONE);
        }
    }

    private void setConversationPlaceholder(String text) {
        if (pipUserLabel == null) {
            return;
        }
        pipUserLabel.setVisibility(View.GONE);
        pipUserView.setVisibility(View.GONE);
        pipDivider.setVisibility(View.GONE);
        pipAssistantLabel.setVisibility(View.GONE);
        pipAssistantView.setVisibility(View.VISIBLE);
        pipAssistantView.setText(text);
        pipAssistantView.setTextColor(0xFF8EA2BF);
        pipAssistantView.setTypeface(Typeface.create("sans-serif", Typeface.NORMAL));
        pipAssistantView.setMaxLines(3);
    }

    private void ensurePipOverlay() {
        if (pipOverlay != null || root == null) {
            return;
        }
        FrameLayout overlay = new FrameLayout(this);
        GradientDrawable bg = new GradientDrawable(
                GradientDrawable.Orientation.TL_BR,
                new int[]{0xFF0B1220, 0xFF15233A, 0xFF0E192B});
        overlay.setBackground(bg);
        overlay.setClipToOutline(true);

        View glow1 = new View(this);
        GradientDrawable glowBg1 = new GradientDrawable();
        glowBg1.setShape(GradientDrawable.OVAL);
        glowBg1.setGradientType(GradientDrawable.RADIAL_GRADIENT);
        glowBg1.setColors(new int[]{0x3D4F8CFF, 0x004F8CFF});
        glowBg1.setGradientRadius(dp(95));
        glow1.setBackground(glowBg1);
        FrameLayout.LayoutParams glow1Params = new FrameLayout.LayoutParams(
                dp(160), dp(160));
        glow1Params.gravity = Gravity.TOP | Gravity.END;
        glow1Params.topMargin = -dp(48);
        glow1Params.rightMargin = -dp(52);
        overlay.addView(glow1, glow1Params);

        View glow2 = new View(this);
        GradientDrawable glowBg2 = new GradientDrawable();
        glowBg2.setShape(GradientDrawable.OVAL);
        glowBg2.setGradientType(GradientDrawable.RADIAL_GRADIENT);
        glowBg2.setColors(new int[]{0x2E8B5CF6, 0x008B5CF6});
        glowBg2.setGradientRadius(dp(85));
        glow2.setBackground(glowBg2);
        FrameLayout.LayoutParams glow2Params = new FrameLayout.LayoutParams(
                dp(150), dp(150));
        glow2Params.gravity = Gravity.BOTTOM | Gravity.START;
        glow2Params.bottomMargin = -dp(55);
        glow2Params.leftMargin = -dp(48);
        overlay.addView(glow2, glow2Params);

        LinearLayout column = new LinearLayout(this);
        column.setOrientation(LinearLayout.VERTICAL);
        column.setPadding(dp(8), dp(7), dp(8), dp(8));

        // compact header: logo + DSH + live status
        LinearLayout header = new LinearLayout(this);
        header.setOrientation(LinearLayout.HORIZONTAL);
        header.setGravity(Gravity.CENTER_VERTICAL);
        OverlayBubbleView logo = new OverlayBubbleView(this);
        logo.setStyle(0xFF4F8CFF, "D", 1f);
        header.addView(logo, new LinearLayout.LayoutParams(dp(24), dp(24)));
        TextView title = new TextView(this);
        title.setText("DSH");
        title.setTextColor(0xFFF2F6FC);
        title.setTextSize(TypedValue.COMPLEX_UNIT_SP, 12);
        title.setTypeface(Typeface.create("sans-serif-medium", Typeface.NORMAL));
        LinearLayout.LayoutParams titleParams = new LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.WRAP_CONTENT,
                ViewGroup.LayoutParams.WRAP_CONTENT);
        titleParams.leftMargin = dp(5);
        header.addView(title, titleParams);
        View spacer = new View(this);
        header.addView(spacer, new LinearLayout.LayoutParams(0, 1, 1f));
        pipStatusDot = new View(this);
        pipStatusDot.setBackground(roundBackground(0xFF34D399, 3, 0));
        header.addView(pipStatusDot, new LinearLayout.LayoutParams(dp(5), dp(5)));
        pipStatusView = new TextView(this);
        pipStatusView.setText("运行中");
        pipStatusView.setTextColor(0xFF34D399);
        pipStatusView.setTextSize(TypedValue.COMPLEX_UNIT_SP, 8);
        LinearLayout.LayoutParams statusParams = new LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.WRAP_CONTENT,
                ViewGroup.LayoutParams.WRAP_CONTENT);
        statusParams.leftMargin = dp(3);
        header.addView(pipStatusView, statusParams);
        column.addView(header, new LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, dp(24)));

        pipSessionView = new TextView(this);
        pipSessionView.setText("DeepSeek Harness");
        pipSessionView.setTextColor(0xFF8EA2BF);
        pipSessionView.setTextSize(TypedValue.COMPLEX_UNIT_SP, 8.5f);
        pipSessionView.setSingleLine(true);
        pipSessionView.setEllipsize(android.text.TextUtils.TruncateAt.END);
        LinearLayout.LayoutParams sessionParams = new LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT);
        sessionParams.topMargin = dp(2);
        column.addView(pipSessionView, sessionParams);

        // compact conversation card: last user message + latest assistant reply
        LinearLayout conversation = new LinearLayout(this);
        conversation.setOrientation(LinearLayout.VERTICAL);
        conversation.setBackground(roundBackground(0xB3101C30, 12, 0xFF22334F));
        conversation.setPadding(dp(7), dp(6), dp(7), dp(6));
        LinearLayout.LayoutParams conversationParams = new LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, 0, 1f);
        conversationParams.topMargin = dp(5);
        column.addView(conversation, conversationParams);

        pipUserLabel = new TextView(this);
        pipUserLabel.setText("你");
        pipUserLabel.setTextColor(0xFF7FB0FF);
        pipUserLabel.setTextSize(TypedValue.COMPLEX_UNIT_SP, 8);
        pipUserLabel.setTypeface(Typeface.create("sans-serif-medium", Typeface.NORMAL));
        conversation.addView(pipUserLabel);

        pipUserView = new TextView(this);
        pipUserView.setTextColor(0xFFEAF1FB);
        pipUserView.setTextSize(TypedValue.COMPLEX_UNIT_SP, 10);
        pipUserView.setMaxLines(2);
        pipUserView.setEllipsize(android.text.TextUtils.TruncateAt.END);
        pipUserView.setLineSpacing(dp(1), 1f);
        LinearLayout.LayoutParams userParams = new LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT);
        userParams.topMargin = dp(1);
        conversation.addView(pipUserView, userParams);

        pipDivider = new View(this);
        pipDivider.setBackgroundColor(0xFF243653);
        LinearLayout.LayoutParams dividerParams = new LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, dp(1));
        dividerParams.topMargin = dp(5);
        dividerParams.bottomMargin = dp(5);
        conversation.addView(pipDivider, dividerParams);

        pipAssistantLabel = new TextView(this);
        pipAssistantLabel.setText("DSH");
        pipAssistantLabel.setTextColor(0xFF34D399);
        pipAssistantLabel.setTextSize(TypedValue.COMPLEX_UNIT_SP, 8);
        pipAssistantLabel.setTypeface(Typeface.create("sans-serif-medium", Typeface.NORMAL));
        conversation.addView(pipAssistantLabel);

        pipAssistantView = new TextView(this);
        pipAssistantView.setTextColor(0xFFD5E0F0);
        pipAssistantView.setTextSize(TypedValue.COMPLEX_UNIT_SP, 9.5f);
        pipAssistantView.setMaxLines(4);
        pipAssistantView.setEllipsize(android.text.TextUtils.TruncateAt.END);
        pipAssistantView.setLineSpacing(dp(1), 1f);
        LinearLayout.LayoutParams assistantParams = new LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT);
        assistantParams.topMargin = dp(1);
        conversation.addView(pipAssistantView, assistantParams);

        overlay.addView(column, new FrameLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.MATCH_PARENT));
        overlay.setVisibility(View.GONE);
        root.addView(overlay, new FrameLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.MATCH_PARENT));
        pipOverlay = overlay;
    }

    private void updatePipOverlay() {
        if (pipOverlay == null) {
            return;
        }
        boolean ready = RuntimeState.phase == RuntimeState.Phase.READY;
        if (pipStatusView != null) {
            pipStatusView.setText(ready ? "运行中" : "启动中");
            pipStatusView.setTextColor(ready ? 0xFF34D399 : 0xFFFBBF24);
        }
        if (pipStatusDot != null) {
            pipStatusDot.setBackground(roundBackground(
                    ready ? 0xFF34D399 : 0xFFFBBF24, 3, 0));
        }
        if (pipSessionView != null) {
            String session = pipSessionTitle();
            pipSessionView.setText(session.isEmpty() ? "DeepSeek Harness" : session);
        }
        applyPipConversation();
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
        if (ACTION_EXIT_PIP.equals(intent.getAction())) {
            // Bringing MainActivity to the foreground makes the system expand
            // the PiP window back to full screen.
            return;
        }
        if (ACTION_OPEN_OVERLAY.equals(intent.getAction())
                || intent.getBooleanExtra(EXTRA_OPEN_OVERLAY, false)) {
            requestOverlayMode();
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
            subtitle.setText("AI 操控手机 · 悬浮球与虚拟屏");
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
            note.setText("悬浮球长按可打开设置；Shizuku 通过无线调试启动一次并授权；"
                    + "虚拟屏需要 root 或 Shizuku。使用统计、修改系统设置、通知等可选权限，"
                    + "可在系统设置 → 应用 → 特殊权限/通知管理中按需授予。");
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
                    "显示悬浮球或 DSH 悬浮窗",
                    0xFF17263F, 0xFF2A3D5C, 0xFFF2F6FC, 0xFF93A5C0,
                    this::requestOverlayMode));

            TextView close = new TextView(this);
            close.setText("关闭");
            close.setTextColor(0xFF93A5C0);
            close.setTextSize(13);
            close.setGravity(Gravity.CENTER);
            close.setPadding(0, dp(12), 0, dp(2));
            close.setOnClickListener(v -> dialog.dismiss());
            card.addView(close, new LinearLayout.LayoutParams(
                    ViewGroup.LayoutParams.MATCH_PARENT,
                    ViewGroup.LayoutParams.WRAP_CONTENT));

            dialog.setContentView(card);
            dialog.show();
            Window dialogWindow = dialog.getWindow();
            if (dialogWindow != null) {
                dialogWindow.setBackgroundDrawable(new ColorDrawable(Color.TRANSPARENT));
                int width = Math.min(dp(380),
                        getResources().getDisplayMetrics().widthPixels - dp(28));
                dialogWindow.setLayout(width, ViewGroup.LayoutParams.WRAP_CONTENT);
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
        row.setPadding(dp(16), dp(11), dp(16), dp(11));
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

    private void openOverlaySettings() {
        try {
            startActivity(new Intent(this, OverlaySettingsActivity.class));
        } catch (Throwable t) {
            Toast.makeText(this, "无法打开悬浮球设置", Toast.LENGTH_SHORT).show();
        }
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

    private void maybeShowOverlayPrompt() {
        if (overlayPromptShowing || oldWebViewWarningVisible || isFinishing()
                || !pageVisible || webView == null
                || isInPictureInPictureMode()) {
            return;
        }
        SharedPreferences prefs = getSharedPreferences("dsq_ui", MODE_PRIVATE);
        if (prefs.getBoolean("overlay_prompt_shown_v1", false)) {
            return;
        }
        overlayPromptShowing = true;
        prefs.edit().putBoolean("overlay_prompt_shown_v1", true).apply();
        try {
            new AlertDialog.Builder(this)
                    .setTitle("悬浮窗")
                    .setMessage("开启后可在其他应用上方使用 DSH 悬浮窗。\n\n"
                            + "首次使用需要授予“显示在其他应用上层”权限；"
                            + "也可以随时从通知栏的“悬浮窗”按钮重新打开。\n\n"
                            + "AI 操作手机/虚拟屏所需的 Shizuku 和无障碍授权，"
                            + "可从通知栏的“工具”按钮进入。")
                    .setPositiveButton("开启悬浮窗",
                            (dialog, which) -> requestOverlayMode())
                    .setNegativeButton("以后再说", (dialog, which) -> { })
                    .setOnDismissListener(dialog -> overlayPromptShowing = false)
                    .show();
        } catch (Throwable t) {
            overlayPromptShowing = false;
            Log.w(TAG, "overlay prompt failed", t);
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
