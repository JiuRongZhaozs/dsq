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
import android.webkit.CookieManager;
import android.webkit.ConsoleMessage;
import android.webkit.DownloadListener;
import android.webkit.PermissionRequest;
import android.webkit.WebChromeClient;
import android.webkit.WebResourceRequest;
import android.webkit.WebSettings;
import android.webkit.WebView;
import android.webkit.WebViewClient;
import android.widget.FrameLayout;
import android.widget.LinearLayout;
import android.widget.TextView;

import androidx.webkit.WebViewCompat;
import androidx.webkit.WebViewFeature;

import java.util.Collections;

/**
 * System-overlay floating DSH window. The user grants "display over other
 * apps"; a draggable bubble opens a floating WebView (same local DSH server
 * and cookies as the main app) with minimize/expand/close controls.
 */
public final class DshOverlayService extends Service {
    public static final String ACTION_SHOW = "com.jiurongzhaozs.dsq.action.OVERLAY_SHOW";
    public static final String ACTION_STOP = "com.jiurongzhaozs.dsq.action.OVERLAY_STOP";
    public static final String EXTRA_OPEN_WINDOW = "open_window";

    private static final String TAG = "DshOverlay";
    private static final String CHANNEL_ID = "dsh_overlay";
    private static final int NOTIFICATION_ID = 1002;
    private static volatile boolean active;

    private final Handler handler = new Handler(Looper.getMainLooper());
    private WindowManager windowManager;
    private FrameLayout windowView;
    private WebView webView;
    private TextView bubbleView;
    private WindowManager.LayoutParams windowParams;
    private WindowManager.LayoutParams bubbleParams;
    private Context themedContext;
    private boolean windowVisible;
    private boolean bubbleVisible;
    private String loadedOverlayUrl;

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
        if (ACTION_STOP.equals(action)) {
            stopSelf();
            return START_NOT_STICKY;
        }
        if (!Settings.canDrawOverlays(this)) {
            Log.w(TAG, "overlay permission missing");
            stopSelf();
            return START_NOT_STICKY;
        }
        startForeground(NOTIFICATION_ID, buildNotification());
        active = true;
        boolean openWindow = intent == null
                || intent.getBooleanExtra(EXTRA_OPEN_WINDOW, true);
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
            windowParams.width = Math.min(dp(360), metrics.widthPixels - dp(24));
            windowParams.height = Math.min(dp(520), metrics.heightPixels - dp(96));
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
                    metrics.widthPixels - dp(52)));
            bubbleParams.y = Math.max(0, Math.min(bubbleParams.y,
                    metrics.heightPixels - dp(52)));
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
        return new Notification.Builder(this, CHANNEL_ID)
                .setSmallIcon(android.R.drawable.stat_notify_sync)
                .setContentTitle("DeepSeek Harness 悬浮窗")
                .setContentText("点按返回应用，或关闭悬浮窗")
                .setContentIntent(contentIntent)
                .setOngoing(true)
                .setOnlyAlertOnce(true)
                .addAction(0, "关闭悬浮窗", stopIntent)
                .build();
    }

    private void showWindow() {
        if (windowView != null) {
            return;
        }
        removeBubble();
        DisplayMetrics metrics = getResources().getDisplayMetrics();
        int width = Math.max(dp(200),
                Math.min(dp(360), metrics.widthPixels - dp(24)));
        int height = Math.max(dp(240),
                Math.min(dp(520), metrics.heightPixels - dp(96)));

        FrameLayout root = new FrameLayout(this);
        root.setBackgroundColor(Color.WHITE);
        LinearLayout column = new LinearLayout(this);
        column.setOrientation(LinearLayout.VERTICAL);
        column.setBackgroundColor(Color.WHITE);

        LinearLayout bar = new LinearLayout(this);
        bar.setOrientation(LinearLayout.HORIZONTAL);
        bar.setGravity(Gravity.CENTER_VERTICAL);
        bar.setBackgroundColor(Color.parseColor("#0B1220"));
        bar.setPadding(dp(10), 0, dp(2), 0);

        TextView title = new TextView(this);
        title.setText("DSH 悬浮窗");
        title.setTextColor(Color.WHITE);
        title.setTextSize(13);
        title.setSingleLine(true);
        title.setPadding(dp(2), 0, dp(8), 0);
        title.setLayoutParams(new LinearLayout.LayoutParams(
                0, ViewGroup.LayoutParams.MATCH_PARENT, 1f));
        title.setOnTouchListener(new DragTouchListener(true));
        bar.addView(title);

        bar.addView(makeBarButton("最小化", v -> minimize()));
        bar.addView(makeBarButton("展开", v -> openMainApp()));
        bar.addView(makeBarButton("关闭", v -> stopSelf()));
        column.addView(bar, new LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, dp(40)));

        WebView view = createWebView();
        if (view == null) {
            Log.w(TAG, "webview unavailable");
            stopSelf();
            return;
        }
        webView = view;
        column.addView(webView, new LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, 0, 1f));
        root.addView(column, new FrameLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.MATCH_PARENT));

        WindowManager.LayoutParams params = new WindowManager.LayoutParams(
                width, height,
                WindowManager.LayoutParams.TYPE_APPLICATION_OVERLAY,
                WindowManager.LayoutParams.FLAG_NOT_TOUCH_MODAL
                        | WindowManager.LayoutParams.FLAG_LAYOUT_IN_SCREEN
                        | WindowManager.LayoutParams.FLAG_HARDWARE_ACCELERATED,
                PixelFormat.TRANSLUCENT);
        params.gravity = Gravity.TOP | Gravity.START;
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

    private TextView makeBarButton(String label, View.OnClickListener listener) {
        TextView button = new TextView(this);
        button.setText(label);
        button.setTextColor(Color.WHITE);
        button.setTextSize(12);
        button.setGravity(Gravity.CENTER);
        button.setPadding(dp(8), 0, dp(8), 0);
        button.setClickable(true);
        button.setOnClickListener(listener);
        button.setLayoutParams(new LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.WRAP_CONTENT,
                ViewGroup.LayoutParams.MATCH_PARENT));
        return button;
    }

    private WebView createWebView() {
        try {
            WebView view = new WebView(themedContext);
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
                public void onPageFinished(WebView v, String url) {
                    Log.i(TAG, "overlay page finished: " + describeUrl(url));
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
            String script = RuntimeInstaller.readAssetText(this, "dsh_compat.js");
            if (script == null || script.isEmpty()) {
                return;
            }
            if (WebViewFeature.isFeatureSupported(
                    WebViewFeature.DOCUMENT_START_SCRIPT)) {
                WebViewCompat.addDocumentStartJavaScript(
                        view, script, Collections.singleton("*"));
            } else {
                Log.w(TAG, "document-start compat unsupported in overlay");
            }
        } catch (Throwable t) {
            Log.w(TAG, "overlay compat install failed", t);
        }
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
        TextView bubble = new TextView(this);
        bubble.setText("D");
        bubble.setTextColor(Color.WHITE);
        bubble.setTextSize(22);
        bubble.setTypeface(Typeface.DEFAULT_BOLD);
        bubble.setGravity(Gravity.CENTER);
        GradientDrawable shape = new GradientDrawable();
        shape.setShape(GradientDrawable.OVAL);
        shape.setColor(Color.parseColor("#4F8CFF"));
        bubble.setBackground(shape);
        bubble.setElevation(dp(6));

        WindowManager.LayoutParams params = new WindowManager.LayoutParams(
                dp(52), dp(52),
                WindowManager.LayoutParams.TYPE_APPLICATION_OVERLAY,
                WindowManager.LayoutParams.FLAG_NOT_FOCUSABLE
                        | WindowManager.LayoutParams.FLAG_LAYOUT_IN_SCREEN,
                PixelFormat.TRANSLUCENT);
        params.gravity = Gravity.TOP | Gravity.START;
        params.x = Math.max(0, metrics.widthPixels - dp(68));
        params.y = Math.max(dp(80), metrics.heightPixels / 3);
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
        TextView view = bubbleView;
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

    private final class BubbleTouchListener implements View.OnTouchListener {
        private final WindowManager.LayoutParams params;
        private float downRawX;
        private float downRawY;
        private int startX;
        private int startY;
        private boolean moved;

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
                    return true;
                case MotionEvent.ACTION_MOVE:
                    float dx = event.getRawX() - downRawX;
                    float dy = event.getRawY() - downRawY;
                    if (Math.abs(dx) > dp(4) || Math.abs(dy) > dp(4)) {
                        moved = true;
                    }
                    if (moved) {
                        DisplayMetrics metrics = getResources().getDisplayMetrics();
                        params.x = Math.max(0, Math.min(startX + (int) dx,
                                metrics.widthPixels - dp(52)));
                        params.y = Math.max(0, Math.min(startY + (int) dy,
                                metrics.heightPixels - dp(52)));
                        try {
                            windowManager.updateViewLayout(view, params);
                        } catch (Throwable ignored) {
                        }
                    }
                    return true;
                case MotionEvent.ACTION_UP:
                case MotionEvent.ACTION_CANCEL:
                    if (!moved) {
                        bubbleView = null;
                        bubbleVisible = false;
                        bubbleParams = null;
                        try {
                            windowManager.removeView(view);
                        } catch (Throwable ignored) {
                        }
                        showWindow();
                    }
                    return true;
                default:
                    return false;
            }
        }
    }

    private final class DragTouchListener implements View.OnTouchListener {
        private final boolean windowDrag;
        private float downRawX;
        private float downRawY;
        private int startX;
        private int startY;

        DragTouchListener(boolean windowDrag) {
            this.windowDrag = windowDrag;
        }

        @Override
        public boolean onTouch(View view, MotionEvent event) {
            if (!windowDrag || windowView == null || windowParams == null) {
                return false;
            }
            switch (event.getActionMasked()) {
                case MotionEvent.ACTION_DOWN:
                    downRawX = event.getRawX();
                    downRawY = event.getRawY();
                    startX = windowParams.x;
                    startY = windowParams.y;
                    return true;
                case MotionEvent.ACTION_MOVE:
                    DisplayMetrics metrics = getResources().getDisplayMetrics();
                    windowParams.x = Math.max(0, Math.min(
                            startX + (int) (event.getRawX() - downRawX),
                            metrics.widthPixels - windowParams.width));
                    windowParams.y = Math.max(0, Math.min(
                            startY + (int) (event.getRawY() - downRawY),
                            metrics.heightPixels - windowParams.height));
                    try {
                        windowManager.updateViewLayout(windowView, windowParams);
                    } catch (Throwable ignored) {
                    }
                    return true;
                case MotionEvent.ACTION_UP:
                case MotionEvent.ACTION_CANCEL:
                    return true;
                default:
                    return false;
            }
        }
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
