package com.jiurongzhaozs.dsq;

import android.app.Notification;
import android.app.NotificationChannel;
import android.app.NotificationManager;
import android.app.PendingIntent;
import android.app.Service;
import android.content.Context;
import android.content.Intent;
import android.content.res.Configuration;
import android.graphics.Color;
import android.graphics.PixelFormat;
import android.graphics.Typeface;
import android.graphics.drawable.GradientDrawable;
import android.net.Uri;
import android.os.Build;
import android.os.Handler;
import android.os.IBinder;
import android.os.Looper;
import android.provider.Settings;
import android.util.DisplayMetrics;
import android.util.Log;
import android.view.ContextThemeWrapper;
import android.view.Gravity;
import android.view.MotionEvent;
import android.view.View;
import android.view.ViewGroup;
import android.view.WindowManager;
import android.view.inputmethod.EditorInfo;
import android.view.inputmethod.InputConnection;
import android.view.inputmethod.InputMethodManager;
import android.webkit.CookieManager;
import android.webkit.ConsoleMessage;
import android.webkit.DownloadListener;
import android.webkit.PermissionRequest;
import android.webkit.WebChromeClient;
import android.webkit.WebResourceRequest;
import android.webkit.WebResourceResponse;
import android.webkit.WebSettings;
import android.webkit.WebView;
import android.webkit.WebViewClient;
import android.widget.FrameLayout;
import android.widget.LinearLayout;
import android.widget.TextView;

import androidx.webkit.WebViewCompat;
import androidx.webkit.WebViewFeature;

import java.io.ByteArrayInputStream;
import java.io.ByteArrayOutputStream;
import java.io.InputStream;
import java.net.HttpURLConnection;
import java.net.URL;
import java.nio.charset.StandardCharsets;
import java.util.Collections;
import java.util.Locale;
import java.util.Map;

/**
 * System-overlay floating DSH window. The user grants "display over other
 * apps"; a draggable bubble opens a floating WebView (same local DSH server
 * and cookies as the main app) with minimize/expand/close controls.
 */
public final class DshOverlayService extends Service {
    public static final String ACTION_SHOW = "com.jiurongzhaozs.dsq.action.OVERLAY_SHOW";
    public static final String ACTION_STOP = "com.jiurongzhaozs.dsq.action.OVERLAY_STOP";
    public static final String ACTION_REFRESH = "com.jiurongzhaozs.dsq.action.OVERLAY_REFRESH";
    public static final String ACTION_MINIMIZE = "com.jiurongzhaozs.dsq.action.OVERLAY_MINIMIZE";
    public static final String EXTRA_OPEN_WINDOW = "open_window";
    public static final String EXTRA_RESET_POSITION = "reset_position";

    private static final String TAG = "DshOverlay";
    private static final String CHANNEL_ID = "dsh_overlay";
    private static final int NOTIFICATION_ID = 1002;
    private static volatile boolean active;

    private final Handler handler = new Handler(Looper.getMainLooper());
    private WindowManager windowManager;
    private FrameLayout windowView;
    private WebView webView;
    private OverlayBubbleView bubbleView;
    private WindowManager.LayoutParams windowParams;
    private WindowManager.LayoutParams bubbleParams;
    private LinearLayout windowMenu;
    private TextView menuExpandButton;
    private boolean windowMenuVisible;
    private boolean windowExpanded;
    private Context themedContext;
    private boolean windowVisible;
    private boolean bubbleVisible;
    private String loadedOverlayUrl;
    private volatile String compatScript;
    private volatile boolean compatHtmlFallback;
    private volatile boolean compatHtmlInjected;
    private volatile boolean compatReloadTried;

    private final Runnable urlPoll = new Runnable() {
        @Override
        public void run() {
            if (webView == null) {
                return;
            }
            String url = RuntimeState.url;
            if (RuntimeState.phase == RuntimeState.Phase.READY
                    && url != null && !url.isEmpty()) {
                if (!url.equals(loadedOverlayUrl)) {
                    loadedOverlayUrl = url;
                    compatReloadTried = false;
                    Log.i(TAG, "loading overlay page: " + describeUrl(url));
                    webView.loadUrl(url);
                }
                return;
            }
            if (loadedOverlayUrl == null) {
                loadedOverlayUrl = "";
                loadPlaceholder();
            }
            handler.postDelayed(this, 500L);
        }
    };

    public static boolean isActive() {
        return active;
    }

    @Override
    public void onCreate() {
        super.onCreate();
        windowManager = (WindowManager) getSystemService(WINDOW_SERVICE);
        themedContext = new ContextThemeWrapper(this,
                android.R.style.Theme_Material_Light_NoActionBar);
        NotificationManager manager =
                (NotificationManager) getSystemService(NOTIFICATION_SERVICE);
        if (manager != null) {
            NotificationChannel channel = new NotificationChannel(
                    CHANNEL_ID, "DSH 悬浮窗", NotificationManager.IMPORTANCE_LOW);
            channel.setDescription("DeepSeek Harness floating window");
            channel.setShowBadge(false);
            manager.createNotificationChannel(channel);
        }
    }

    @Override
    public int onStartCommand(Intent intent, int flags, int startId) {
        String action = intent == null ? null : intent.getAction();
        if (action == null) {
            // System restart without an explicit user action (after crash/process
            // kill): never auto-open the window, otherwise window -> crash ->
            // restart -> window could loop forever. Stop and wait for the user.
            Log.w(TAG, "service restarted without action; stopping (no auto window)");
            try {
                startForeground(NOTIFICATION_ID, buildNotification());
            } catch (Throwable ignored) {
            }
            stopSelf();
            return START_NOT_STICKY;
        }
        if (ACTION_STOP.equals(action)) {
            stopSelf();
            return START_NOT_STICKY;
        }
        if (ACTION_REFRESH.equals(action)) {
            if (!active) {
                stopSelf();
                return START_NOT_STICKY;
            }
            if (intent.getBooleanExtra(EXTRA_RESET_POSITION, false)) {
                removeBubble();
                if (!windowVisible || !OverlayPrefs.hideWhenOpen(this)) {
                    showBubble();
                }
            } else {
                refreshBubble();
            }
            return START_NOT_STICKY;
        }
        if (ACTION_MINIMIZE.equals(action)) {
            if (!active) {
                stopSelf();
                return START_NOT_STICKY;
            }
            if (windowVisible && windowParams != null) {
                DisplayMetrics metrics = getResources().getDisplayMetrics();
                boolean left = windowParams.x < metrics.widthPixels / 2;
                collapseToBubble(left, windowParams.y);
            } else if (!bubbleVisible) {
                showBubble();
            }
            return START_NOT_STICKY;
        }
        if (!Settings.canDrawOverlays(this)) {
            Log.w(TAG, "overlay permission missing");
            stopSelf();
            return START_NOT_STICKY;
        }
        startForeground(NOTIFICATION_ID, buildNotification());
        active = true;
        boolean openWindow = intent.getBooleanExtra(EXTRA_OPEN_WINDOW, true);
        if (openWindow) {
            showWindow();
        } else if (!windowVisible) {
            showBubble();
        }
        return START_NOT_STICKY;
    }

    @Override
    public IBinder onBind(Intent intent) {
        return null;
    }

    @Override
    public void onDestroy() {
        active = false;
        handler.removeCallbacksAndMessages(null);
        removeWindow();
        removeBubble();
        try {
            stopForeground(STOP_FOREGROUND_REMOVE);
        } catch (Throwable ignored) {
        }
        super.onDestroy();
    }

    @Override
    public void onConfigurationChanged(Configuration newConfig) {
        super.onConfigurationChanged(newConfig);
        if (windowVisible && windowView != null && windowParams != null) {
            DisplayMetrics metrics = getResources().getDisplayMetrics();
            if (windowExpanded) {
                windowParams.width = Math.max(dp(240), metrics.widthPixels - dp(16));
                windowParams.height = Math.max(dp(240), metrics.heightPixels - dp(72));
            } else {
                windowParams.width = Math.max(dp(240),
                        Math.min(dp(330), metrics.widthPixels - dp(64)));
                windowParams.height = Math.max(dp(240),
                        Math.min(dp(520), metrics.heightPixels - dp(96)));
            }
            windowParams.x = Math.max(0, Math.min(windowParams.x,
                    metrics.widthPixels - windowParams.width));
            windowParams.y = Math.max(0, Math.min(windowParams.y,
                    metrics.heightPixels - windowParams.height));
            try {
                windowManager.updateViewLayout(windowView, windowParams);
            } catch (Throwable ignored) {
            }
        }
        if (bubbleVisible && bubbleView != null && bubbleParams != null) {
            DisplayMetrics metrics = getResources().getDisplayMetrics();
            bubbleParams.x = Math.max(0, Math.min(bubbleParams.x,
                    metrics.widthPixels - bubbleParams.width));
            bubbleParams.y = Math.max(0, Math.min(bubbleParams.y,
                    metrics.heightPixels - bubbleParams.height));
            try {
                windowManager.updateViewLayout(bubbleView, bubbleParams);
            } catch (Throwable ignored) {
            }
        }
    }

    private Notification buildNotification() {
        Intent open = new Intent(this, MainActivity.class);
        open.setFlags(Intent.FLAG_ACTIVITY_SINGLE_TOP
                | Intent.FLAG_ACTIVITY_CLEAR_TOP);
        PendingIntent contentIntent = PendingIntent.getActivity(
                this, 20, open,
                PendingIntent.FLAG_UPDATE_CURRENT | PendingIntent.FLAG_IMMUTABLE);
        Intent stop = new Intent(this, DshOverlayService.class)
                .setAction(ACTION_STOP);
        PendingIntent stopIntent = PendingIntent.getService(
                this, 21, stop,
                PendingIntent.FLAG_UPDATE_CURRENT | PendingIntent.FLAG_IMMUTABLE);
        Intent settings = new Intent(this, OverlaySettingsActivity.class);
        settings.setFlags(Intent.FLAG_ACTIVITY_NEW_TASK
                | Intent.FLAG_ACTIVITY_SINGLE_TOP);
        PendingIntent settingsIntent = PendingIntent.getActivity(
                this, 22, settings,
                PendingIntent.FLAG_UPDATE_CURRENT | PendingIntent.FLAG_IMMUTABLE);
        Intent minimize = new Intent(this, DshOverlayService.class)
                .setAction(ACTION_MINIMIZE);
        PendingIntent minimizeIntent = PendingIntent.getService(
                this, 23, minimize,
                PendingIntent.FLAG_UPDATE_CURRENT | PendingIntent.FLAG_IMMUTABLE);
        return new Notification.Builder(this, CHANNEL_ID)
                .setSmallIcon(android.R.drawable.stat_notify_sync)
                .setContentTitle("DeepSeek Harness 悬浮窗")
                .setContentText("顶部小蓝条：拖动/点按放大/长按出菜单；拖到最侧边收成悬浮球")
                .setContentIntent(contentIntent)
                .setOngoing(true)
                .setOnlyAlertOnce(true)
                .addAction(0, "悬浮球设置", settingsIntent)
                .addAction(0, "收起", minimizeIntent)
                .addAction(0, "关闭悬浮窗", stopIntent)
                .build();
    }

    private void showWindow() {
        if (windowView != null) {
            return;
        }
        if (OverlayPrefs.hideWhenOpen(this)) {
            removeBubble();
        }
        DisplayMetrics metrics = getResources().getDisplayMetrics();
        int width = Math.max(dp(240),
                Math.min(dp(330), metrics.widthPixels - dp(64)));
        int height = Math.max(dp(240),
                Math.min(dp(520), metrics.heightPixels - dp(96)));

        FrameLayout root = new FrameLayout(this);
        GradientDrawable rootBackground = new GradientDrawable();
        rootBackground.setColor(Color.WHITE);
        rootBackground.setCornerRadius(dp(16));
        root.setBackground(rootBackground);
        root.setClipToOutline(true);

        WebView view = createWebView();
        if (view == null) {
            Log.w(TAG, "webview unavailable");
            stopSelf();
            return;
        }
        webView = view;
        root.addView(webView, new FrameLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.MATCH_PARENT));

        // No title bar: the DSH page fills the whole rounded floating window.
        // A tiny grabber tab at the top center is the only chrome:
        //   drag = move window, release at extreme left/right edge = bubble;
        //   tap = enlarge/restore; long press = compact action menu.
        FrameLayout handle = new FrameLayout(this);
        handle.setContentDescription("悬浮窗控制");
        View pill = new View(this);
        GradientDrawable pillBg = new GradientDrawable();
        pillBg.setColor(0xCC4F8CFF);
        pillBg.setCornerRadius(dp(3));
        pill.setBackground(pillBg);
        handle.addView(pill, new FrameLayout.LayoutParams(
                dp(34), dp(5), Gravity.CENTER));
        handle.setOnTouchListener(new HandleTouchListener());
        FrameLayout.LayoutParams handleLp = new FrameLayout.LayoutParams(
                dp(72), dp(30), Gravity.TOP | Gravity.CENTER_HORIZONTAL);
        handleLp.topMargin = dp(1);
        root.addView(handle, handleLp);

        windowMenu = buildWindowMenu();
        windowMenu.setVisibility(View.GONE);
        windowMenuVisible = false;
        FrameLayout.LayoutParams menuLp = new FrameLayout.LayoutParams(
                ViewGroup.LayoutParams.WRAP_CONTENT,
                ViewGroup.LayoutParams.WRAP_CONTENT,
                Gravity.TOP | Gravity.CENTER_HORIZONTAL);
        menuLp.topMargin = dp(34);
        root.addView(windowMenu, menuLp);
        windowExpanded = false;

        WindowManager.LayoutParams params = new WindowManager.LayoutParams(
                width, height,
                WindowManager.LayoutParams.TYPE_APPLICATION_OVERLAY,
                WindowManager.LayoutParams.FLAG_NOT_TOUCH_MODAL
                        | WindowManager.LayoutParams.FLAG_LAYOUT_IN_SCREEN
                        | WindowManager.LayoutParams.FLAG_HARDWARE_ACCELERATED,
                PixelFormat.TRANSLUCENT);
        params.gravity = Gravity.TOP | Gravity.START;
        // Allow the soft keyboard to target the interactive WebView inside the
        // overlay (do NOT set FLAG_ALT_FOCUSABLE_IM, which suppresses IME).
        params.softInputMode = WindowManager.LayoutParams.SOFT_INPUT_ADJUST_RESIZE
                | WindowManager.LayoutParams.SOFT_INPUT_STATE_UNSPECIFIED;
        params.x = Math.max(0, (metrics.widthPixels - width) / 2);
        params.y = Math.min(dp(72), Math.max(0,
                metrics.heightPixels - height - dp(24)));
        try {
            windowManager.addView(root, params);
        } catch (Throwable t) {
            Log.w(TAG, "add overlay window failed", t);
            destroyWebView();
            stopSelf();
            return;
        }
        windowView = root;
        windowParams = params;
        windowVisible = true;
        webView.requestFocus();
        startUrlLoad();
        Log.i(TAG, "floating window shown");
    }

    private void toggleWindowSize() {
        if (windowView == null || windowParams == null) {
            return;
        }
        DisplayMetrics metrics = getResources().getDisplayMetrics();
        if (!windowExpanded) {
            windowParams.width = Math.max(dp(240), metrics.widthPixels - dp(16));
            windowParams.height = Math.max(dp(240), metrics.heightPixels - dp(72));
            windowParams.x = Math.max(0, Math.min(
                    (metrics.widthPixels - windowParams.width) / 2,
                    Math.max(0, metrics.widthPixels - windowParams.width)));
            windowParams.y = Math.max(0, Math.min(dp(24),
                    Math.max(0, metrics.heightPixels - windowParams.height)));
            windowExpanded = true;
            if (menuExpandButton != null) {
                menuExpandButton.setText("还原");
            }
            Log.i(TAG, "floating window enlarged: " + windowParams.width
                    + "x" + windowParams.height);
        } else {
            windowParams.width = Math.max(dp(240),
                    Math.min(dp(330), metrics.widthPixels - dp(64)));
            windowParams.height = Math.max(dp(240),
                    Math.min(dp(520), metrics.heightPixels - dp(96)));
            windowParams.x = Math.max(0, Math.min(
                    (metrics.widthPixels - windowParams.width) / 2,
                    Math.max(0, metrics.widthPixels - windowParams.width)));
            windowParams.y = Math.max(0, Math.min(dp(72),
                    Math.max(0, metrics.heightPixels - windowParams.height - dp(24))));
            windowExpanded = false;
            if (menuExpandButton != null) {
                menuExpandButton.setText("展开");
            }
            Log.i(TAG, "floating window restored: " + windowParams.width
                    + "x" + windowParams.height);
        }
        try {
            windowManager.updateViewLayout(windowView, windowParams);
        } catch (Throwable t) {
            Log.w(TAG, "resize floating window failed", t);
        }
    }

    private LinearLayout buildWindowMenu() {
        LinearLayout menu = new LinearLayout(this);
        menu.setOrientation(LinearLayout.HORIZONTAL);
        menu.setGravity(Gravity.CENTER_VERTICAL);
        GradientDrawable bg = new GradientDrawable();
        bg.setColor(0xE6101C30);
        bg.setCornerRadius(dp(14));
        bg.setStroke(dp(1), 0x33FFFFFF);
        menu.setBackground(bg);
        menu.setPadding(dp(4), dp(2), dp(4), dp(2));
        menu.setElevation(dp(8));
        menu.addView(makeMenuButton("设置", Color.parseColor("#A9C2FF"), () -> openOverlaySettings()));
        menu.addView(makeMenuButton("最小化", Color.WHITE, () -> minimize()));
        menuExpandButton = makeMenuButton("展开", Color.WHITE, () -> toggleWindowSize());
        menu.addView(menuExpandButton);
        menu.addView(makeMenuButton("全屏", Color.WHITE, () -> openMainApp()));
        menu.addView(makeMenuButton("关闭", Color.parseColor("#FF9B9B"), () -> stopSelf()));
        return menu;
    }

    private TextView makeMenuButton(String label, int color, Runnable action) {
        TextView button = new TextView(this);
        button.setText(label);
        button.setTextColor(color);
        button.setTextSize(11);
        button.setGravity(Gravity.CENTER);
        button.setPadding(dp(8), dp(7), dp(8), dp(7));
        button.setClickable(true);
        button.setOnClickListener(v -> {
            hideWindowMenu();
            action.run();
        });
        return button;
    }

    private void showWindowMenu() {
        if (windowMenu == null) {
            return;
        }
        if (menuExpandButton != null) {
            menuExpandButton.setText(windowExpanded ? "还原" : "展开");
        }
        windowMenu.setVisibility(View.VISIBLE);
        windowMenuVisible = true;
        handler.removeCallbacks(menuAutoHide);
        handler.postDelayed(menuAutoHide, 4000L);
    }

    private final Runnable menuAutoHide = new Runnable() {
        @Override
        public void run() {
            hideWindowMenu();
        }
    };

    private void hideWindowMenu() {
        handler.removeCallbacks(menuAutoHide);
        if (windowMenu != null) {
            windowMenu.setVisibility(View.GONE);
        }
        windowMenuVisible = false;
    }

    /** Touch target for the tiny grabber tab (no title bar). */
    private final class HandleTouchListener implements View.OnTouchListener {
        private float downRawX;
        private float downRawY;
        private float lastRawX;
        private int startX;
        private int startY;
        private boolean moved;
        private boolean longPressed;
        private boolean touching;
        private final Runnable longPressRunnable = new Runnable() {
            @Override
            public void run() {
                if (touching && !moved && !longPressed) {
                    longPressed = true;
                    showWindowMenu();
                }
            }
        };

        @Override
        public boolean onTouch(View view, MotionEvent event) {
            if (windowView == null || windowParams == null) {
                return false;
            }
            switch (event.getActionMasked()) {
                case MotionEvent.ACTION_DOWN:
                    downRawX = event.getRawX();
                    downRawY = event.getRawY();
                    lastRawX = downRawX;
                    startX = windowParams.x;
                    startY = windowParams.y;
                    moved = false;
                    longPressed = false;
                    touching = true;
                    handler.removeCallbacks(longPressRunnable);
                    handler.postDelayed(longPressRunnable, 480L);
                    return true;
                case MotionEvent.ACTION_MOVE:
                    lastRawX = event.getRawX();
                    float dx = event.getRawX() - downRawX;
                    float dy = event.getRawY() - downRawY;
                    if (!moved && (Math.abs(dx) > dp(5) || Math.abs(dy) > dp(5))) {
                        moved = true;
                        handler.removeCallbacks(longPressRunnable);
                        hideWindowMenu();
                    }
                    if (moved && !longPressed) {
                        DisplayMetrics metrics = getResources().getDisplayMetrics();
                        windowParams.x = Math.max(0, Math.min(startX + (int) dx,
                                metrics.widthPixels - windowParams.width));
                        windowParams.y = Math.max(0, Math.min(startY + (int) dy,
                                metrics.heightPixels - windowParams.height));
                        try {
                            windowManager.updateViewLayout(windowView, windowParams);
                        } catch (Throwable ignored) {
                        }
                    }
                    return true;
                case MotionEvent.ACTION_UP:
                case MotionEvent.ACTION_CANCEL:
                    touching = false;
                    handler.removeCallbacks(longPressRunnable);
                    if (longPressed) {
                        return true;
                    }
                    if (!moved) {
                        if (windowMenuVisible) {
                            hideWindowMenu();
                        } else {
                            toggleWindowSize();
                        }
                    } else {
                        collapseWindowToBubbleIfAtEdge(lastRawX);
                    }
                    return true;
                default:
                    return false;
            }
        }
    }

    private void openOverlaySettings() {
        try {
            Intent intent = new Intent(this, OverlaySettingsActivity.class);
            intent.setFlags(Intent.FLAG_ACTIVITY_NEW_TASK
                    | Intent.FLAG_ACTIVITY_SINGLE_TOP);
            startActivity(intent);
        } catch (Throwable t) {
            Log.w(TAG, "open overlay settings failed", t);
        }
    }

    private WebView createWebView() {
        try {
            WebView view = new WebView(themedContext) {
                @Override
                public InputConnection onCreateInputConnection(EditorInfo outAttrs) {
                    InputConnection connection = super.onCreateInputConnection(outAttrs);
                    if (connection != null) {
                        post(() -> {
                            try {
                                InputMethodManager imm = (InputMethodManager)
                                        DshOverlayService.this.getSystemService(
                                                INPUT_METHOD_SERVICE);
                                if (imm != null) {
                                    imm.showSoftInput(this, InputMethodManager.SHOW_IMPLICIT);
                                }
                            } catch (Throwable ignored) {
                            }
                        });
                    }
                    return connection;
                }
            };
            view.setFocusable(true);
            view.setFocusableInTouchMode(true);
            WebSettings settings = view.getSettings();
            settings.setJavaScriptEnabled(true);
            settings.setDomStorageEnabled(true);
            settings.setDatabaseEnabled(true);
            settings.setAllowFileAccess(false);
            settings.setAllowContentAccess(true);
            settings.setLoadWithOverviewMode(true);
            settings.setUseWideViewPort(true);
            settings.setMixedContentMode(WebSettings.MIXED_CONTENT_NEVER_ALLOW);
            settings.setMediaPlaybackRequiresUserGesture(false);
            settings.setSupportMultipleWindows(false);
            settings.setJavaScriptCanOpenWindowsAutomatically(false);
            CookieManager cookies = CookieManager.getInstance();
            cookies.setAcceptCookie(true);
            cookies.setAcceptThirdPartyCookies(view, true);
            installCompat(view);
            view.setWebViewClient(new WebViewClient() {
                @Override
                public boolean shouldOverrideUrlLoading(WebView v,
                        WebResourceRequest request) {
                    return handleOverlayUri(request.getUrl());
                }

                @Override
                @SuppressWarnings("deprecation")
                public boolean shouldOverrideUrlLoading(WebView v, String url) {
                    return handleOverlayUri(url == null ? null : Uri.parse(url));
                }

                @Override
                public void onPageStarted(WebView v, String url,
                        android.graphics.Bitmap favicon) {
                    compatHtmlInjected = false;
                }

                @Override
                public void onPageFinished(WebView v, String url) {
                    Log.i(TAG, "overlay page finished: " + describeUrl(url));
                    if (compatHtmlFallback && !compatHtmlInjected
                            && !compatReloadTried && url != null) {
                        Uri uri = Uri.parse(url);
                        if ("http".equals(uri.getScheme())
                                && isLoopbackHost(uri.getHost())) {
                            compatReloadTried = true;
                            Log.i(TAG, "reloading overlay page for compat HTML injection");
                            v.reload();
                        }
                    }
                }

                @Override
                public WebResourceResponse shouldInterceptRequest(WebView v,
                        WebResourceRequest request) {
                    WebResourceResponse injected = interceptCompatHtml(request);
                    if (injected != null) {
                        return injected;
                    }
                    return super.shouldInterceptRequest(v, request);
                }
            });
            view.setWebChromeClient(new WebChromeClient() {
                @Override
                public void onPermissionRequest(PermissionRequest request) {
                    request.deny();
                }

                @Override
                public boolean onConsoleMessage(ConsoleMessage message) {
                    if (message != null) {
                        Log.i(TAG, "console[" + message.messageLevel() + "] "
                                + message.message());
                    }
                    return true;
                }
            });
            view.setDownloadListener(new DownloadListener() {
                @Override
                public void onDownloadStart(String url, String userAgent,
                        String contentDisposition, String mimetype,
                        long contentLength) {
                    openExternal(Uri.parse(url));
                }
            });
            view.setBackgroundColor(Color.WHITE);
            return view;
        } catch (Throwable t) {
            Log.w(TAG, "create webview failed", t);
            return null;
        }
    }

    private void installCompat(WebView view) {
        try {
            if (compatScript == null) {
                compatScript = RuntimeInstaller.readAssetText(this, "dsh_compat.js");
            }
            if (compatScript == null || compatScript.isEmpty()) {
                return;
            }
            if (WebViewFeature.isFeatureSupported(
                    WebViewFeature.DOCUMENT_START_SCRIPT)) {
                compatHtmlFallback = false;
                WebViewCompat.addDocumentStartJavaScript(
                        view, compatScript, Collections.singleton("*"));
                Log.i(TAG, "overlay compat uses document-start injection");
            } else {
                // Old WebViews (e.g. Chromium 97 on ColorOS 12) do not support
                // addDocumentStartJavaScript. Without a fallback the floating
                // window misses structuredClone/Iterator polyfills and fails
                // with "Failed to load plugins". Inject a <script> right after
                // <head> on every local main-frame HTML response instead.
                compatHtmlFallback = true;
                compatHtmlInjected = false;
                compatReloadTried = false;
                Log.i(TAG, "overlay compat uses HTML injection fallback");
            }
        } catch (Throwable t) {
            Log.w(TAG, "overlay compat install failed", t);
        }
    }

    private WebResourceResponse interceptCompatHtml(WebResourceRequest request) {
        if (!compatHtmlFallback || compatScript == null || compatScript.isEmpty()
                || request == null || !request.isForMainFrame()) {
            return null;
        }
        HttpURLConnection connection = null;
        try {
            Uri uri = request.getUrl();
            if (uri == null || !"http".equals(uri.getScheme())
                    || uri.getHost() == null || !isLoopbackHost(uri.getHost())) {
                return null;
            }
            if (!"GET".equalsIgnoreCase(request.getMethod())) {
                return null;
            }
            if (uri.getQueryParameter("token") != null) {
                // The initial token URL answers with a 303 + auth cookie; let
                // WebView follow it, then inject on the redirected page (reload
                // once in onPageFinished if the redirect target is not intercepted).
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
            compatHtmlInjected = true;
            Log.i(TAG, "compat HTML injected in overlay: "
                    + describeUrl(uri.toString()) + " bytes=" + injected.length());
            return new WebResourceResponse("text/html", "utf-8",
                    new ByteArrayInputStream(injected.getBytes(StandardCharsets.UTF_8)));
        } catch (Throwable t) {
            Log.w(TAG, "overlay compat HTML injection failed", t);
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

    private boolean handleOverlayUri(Uri uri) {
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
            return openExternal(uri);
        }
        if ("about".equals(scheme) || "javascript".equals(scheme)
                || "blob".equals(scheme) || "data".equals(scheme)) {
            return false;
        }
        return openExternal(uri);
    }

    private boolean openExternal(Uri uri) {
        if (uri == null) {
            return false;
        }
        try {
            Intent intent = new Intent(Intent.ACTION_VIEW, uri);
            intent.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK);
            startActivity(intent);
            return true;
        } catch (Throwable t) {
            Log.w(TAG, "external open failed", t);
            return false;
        }
    }

    private void startUrlLoad() {
        handler.removeCallbacks(urlPoll);
        String url = RuntimeState.url;
        if (RuntimeState.phase == RuntimeState.Phase.READY
                && url != null && !url.isEmpty()) {
            loadedOverlayUrl = url;
            Log.i(TAG, "loading overlay page: " + describeUrl(url));
            webView.loadUrl(url);
        } else {
            loadedOverlayUrl = "";
            loadPlaceholder();
            handler.postDelayed(urlPoll, 300L);
        }
    }

    private void loadPlaceholder() {
        if (webView == null) {
            return;
        }
        webView.loadDataWithBaseURL(null,
                "<html><body style=\"margin:0;background:#fff;color:#333;"
                        + "font:14px sans-serif;display:flex;align-items:center;"
                        + "justify-content:center;height:100vh\">"
                        + "DSH 正在启动…</body></html>",
                "text/html", "utf-8", null);
    }

    private void minimize() {
        removeWindow();
        showBubble();
        Log.i(TAG, "floating window minimized");
    }

    private void openMainApp() {
        Intent intent = new Intent(this, MainActivity.class);
        intent.setFlags(Intent.FLAG_ACTIVITY_NEW_TASK
                | Intent.FLAG_ACTIVITY_SINGLE_TOP
                | Intent.FLAG_ACTIVITY_CLEAR_TOP);
        try {
            startActivity(intent);
        } catch (Throwable t) {
            Log.w(TAG, "open main app failed", t);
        }
        stopSelf();
    }

    private void removeWindow() {
        handler.removeCallbacks(urlPoll);
        FrameLayout view = windowView;
        windowView = null;
        windowVisible = false;
        windowParams = null;
        windowMenu = null;
        menuExpandButton = null;
        windowMenuVisible = false;
        windowExpanded = false;
        if (view != null) {
            try {
                windowManager.removeView(view);
            } catch (Throwable ignored) {
            }
        }
        destroyWebView();
    }

    private void destroyWebView() {
        WebView view = webView;
        webView = null;
        if (view != null) {
            try {
                view.stopLoading();
                view.destroy();
            } catch (Throwable ignored) {
            }
        }
    }

    private void showBubble() {
        if (bubbleView != null || !Settings.canDrawOverlays(this)) {
            return;
        }
        DisplayMetrics metrics = getResources().getDisplayMetrics();
        int size = dp(OverlayPrefs.sizeDp(this));
        OverlayBubbleView bubble = new OverlayBubbleView(this);
        bubble.setStyle(OverlayPrefs.color(this), OverlayPrefs.label(this),
                OverlayPrefs.alpha(this));
        bubble.setElevation(dp(6));

        WindowManager.LayoutParams params = new WindowManager.LayoutParams(
                size, size,
                WindowManager.LayoutParams.TYPE_APPLICATION_OVERLAY,
                WindowManager.LayoutParams.FLAG_NOT_FOCUSABLE
                        | WindowManager.LayoutParams.FLAG_LAYOUT_IN_SCREEN,
                PixelFormat.TRANSLUCENT);
        params.gravity = Gravity.TOP | Gravity.START;
        int savedX = OverlayPrefs.bubbleX(this);
        int savedY = OverlayPrefs.bubbleY(this);
        if (savedX >= 0 && savedY >= 0) {
            params.x = Math.max(0, Math.min(savedX, metrics.widthPixels - size));
            params.y = Math.max(0, Math.min(savedY, metrics.heightPixels - size));
        } else {
            params.x = Math.max(0, metrics.widthPixels - size - dp(16));
            params.y = Math.max(dp(80), metrics.heightPixels / 3);
        }
        bubble.setOnTouchListener(new BubbleTouchListener(params));
        try {
            windowManager.addView(bubble, params);
        } catch (Throwable t) {
            Log.w(TAG, "add bubble failed", t);
            return;
        }
        bubbleView = bubble;
        bubbleParams = params;
        bubbleVisible = true;
    }

    private void removeBubble() {
        OverlayBubbleView view = bubbleView;
        bubbleView = null;
        bubbleVisible = false;
        bubbleParams = null;
        if (view != null) {
            try {
                windowManager.removeView(view);
            } catch (Throwable ignored) {
            }
        }
    }

    private void applyBubbleStyle() {
        if (bubbleView == null || bubbleParams == null) {
            return;
        }
        DisplayMetrics metrics = getResources().getDisplayMetrics();
        int size = dp(OverlayPrefs.sizeDp(this));
        bubbleParams.width = size;
        bubbleParams.height = size;
        bubbleParams.x = Math.max(0, Math.min(bubbleParams.x,
                metrics.widthPixels - size));
        bubbleParams.y = Math.max(0, Math.min(bubbleParams.y,
                metrics.heightPixels - size));
        bubbleView.setStyle(OverlayPrefs.color(this), OverlayPrefs.label(this),
                OverlayPrefs.alpha(this));
        try {
            windowManager.updateViewLayout(bubbleView, bubbleParams);
        } catch (Throwable ignored) {
        }
    }

    private void refreshBubble() {
        if (windowVisible && OverlayPrefs.hideWhenOpen(this)) {
            removeBubble();
            return;
        }
        if (bubbleVisible && bubbleView != null) {
            applyBubbleStyle();
        } else if (!windowVisible || !OverlayPrefs.hideWhenOpen(this)) {
            showBubble();
        }
    }

    private final class BubbleTouchListener implements View.OnTouchListener {
        private final WindowManager.LayoutParams params;
        private final Runnable longPressRunnable = new Runnable() {
            @Override
            public void run() {
                if (touching && !moved && !longPressed) {
                    longPressed = true;
                    openOverlaySettings();
                }
            }
        };
        private float downRawX;
        private float downRawY;
        private int startX;
        private int startY;
        private boolean moved;
        private boolean touching;
        private boolean longPressed;

        BubbleTouchListener(WindowManager.LayoutParams params) {
            this.params = params;
        }

        @Override
        public boolean onTouch(View view, MotionEvent event) {
            switch (event.getActionMasked()) {
                case MotionEvent.ACTION_DOWN:
                    downRawX = event.getRawX();
                    downRawY = event.getRawY();
                    startX = params.x;
                    startY = params.y;
                    moved = false;
                    longPressed = false;
                    touching = true;
                    handler.removeCallbacks(longPressRunnable);
                    handler.postDelayed(longPressRunnable, 480L);
                    return true;
                case MotionEvent.ACTION_MOVE:
                    if (longPressed) {
                        return true;
                    }
                    float dx = event.getRawX() - downRawX;
                    float dy = event.getRawY() - downRawY;
                    if (Math.abs(dx) > dp(4) || Math.abs(dy) > dp(4)) {
                        moved = true;
                        handler.removeCallbacks(longPressRunnable);
                    }
                    if (moved) {
                        DisplayMetrics metrics = getResources().getDisplayMetrics();
                        params.x = Math.max(0, Math.min(startX + (int) dx,
                                metrics.widthPixels - params.width));
                        params.y = Math.max(0, Math.min(startY + (int) dy,
                                metrics.heightPixels - params.height));
                        try {
                            windowManager.updateViewLayout(view, params);
                        } catch (Throwable ignored) {
                        }
                    }
                    return true;
                case MotionEvent.ACTION_UP:
                case MotionEvent.ACTION_CANCEL:
                    touching = false;
                    handler.removeCallbacks(longPressRunnable);
                    if (longPressed) {
                        return true;
                    }
                    if (!moved) {
                        removeBubble();
                        showWindow();
                    } else {
                        DisplayMetrics metrics = getResources().getDisplayMetrics();
                        int maxX = Math.max(0, metrics.widthPixels - params.width);
                        if (OverlayPrefs.edgeSnap(DshOverlayService.this)) {
                            params.x = params.x <= maxX - params.x ? 0 : maxX;
                            try {
                                windowManager.updateViewLayout(view, params);
                            } catch (Throwable ignored) {
                            }
                        }
                        params.y = Math.max(0, Math.min(params.y,
                                metrics.heightPixels - params.height));
                        OverlayPrefs.saveBubblePosition(DshOverlayService.this,
                                params.x, params.y);
                    }
                    return true;
                default:
                    return false;
            }
        }
    }

    /**
     * User requirement: dragging the floating frame to the extreme side turns
     * it into the floating bubble automatically; tapping the bubble reopens
     * the floating window. We only collapse when the window is flush with the
     * left/right screen edge (or the finger is released at the very edge), so
     * ordinary moves inside the screen never auto-minimize.
     */
    private void collapseWindowToBubbleIfAtEdge(float pointerRawX) {
        if (windowView == null || windowParams == null) {
            return;
        }
        DisplayMetrics metrics = getResources().getDisplayMetrics();
        int maxX = Math.max(0, metrics.widthPixels - windowParams.width);
        int windowEdgeSlop = dp(3);
        int pointerEdgeSlop = dp(8);
        boolean atLeftEdge = windowParams.x <= windowEdgeSlop;
        boolean atRightEdge = windowParams.x >= maxX - windowEdgeSlop;
        boolean pointerAtLeft = pointerRawX <= pointerEdgeSlop;
        boolean pointerAtRight = pointerRawX >= metrics.widthPixels - pointerEdgeSlop;
        if (!atLeftEdge && !atRightEdge && !pointerAtLeft && !pointerAtRight) {
            return;
        }
        boolean snapLeft;
        if (atLeftEdge) {
            snapLeft = true;
        } else if (atRightEdge) {
            snapLeft = false;
        } else {
            snapLeft = pointerAtLeft;
        }
        Log.i(TAG, "floating window dragged to "
                + (snapLeft ? "left" : "right") + " edge -> bubble");
        collapseToBubble(snapLeft, windowParams.y);
    }

    private void collapseToBubble(boolean snapLeft, int windowY) {
        DisplayMetrics metrics = getResources().getDisplayMetrics();
        int bubbleSize = dp(OverlayPrefs.sizeDp(this));
        int bubbleX = snapLeft ? 0
                : Math.max(0, metrics.widthPixels - bubbleSize);
        int bubbleY = Math.max(0, Math.min(windowY,
                metrics.heightPixels - bubbleSize));
        OverlayPrefs.saveBubblePosition(this, bubbleX, bubbleY);
        minimize();
    }

    private static String describeUrl(String url) {
        if (url == null) {
            return "null";
        }
        Uri uri = Uri.parse(url);
        return (uri.getScheme() == null ? "" : uri.getScheme()) + "://"
                + (uri.getHost() == null ? "" : uri.getHost())
                + (uri.getPath() == null ? "" : uri.getPath());
    }

    private int dp(int value) {
        return Math.round(value * getResources().getDisplayMetrics().density);
    }
}
