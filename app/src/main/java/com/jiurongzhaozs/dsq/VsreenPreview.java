package com.jiurongzhaozs.dsq;

import android.content.Context;
import android.graphics.Bitmap;
import android.graphics.BitmapFactory;
import android.graphics.Color;
import android.graphics.PixelFormat;
import android.graphics.Typeface;
import android.graphics.drawable.GradientDrawable;
import android.os.Handler;
import android.os.Looper;
import android.provider.Settings;
import android.util.Base64;
import android.util.Log;
import android.util.TypedValue;
import android.view.Gravity;
import android.view.MotionEvent;
import android.view.View;
import android.view.ViewGroup;
import android.view.WindowManager;
import android.widget.FrameLayout;
import android.widget.ImageView;
import android.widget.LinearLayout;
import android.widget.TextView;

import org.json.JSONObject;

import java.io.ByteArrayOutputStream;
import java.io.InputStream;
import java.net.HttpURLConnection;
import java.net.URL;
import java.nio.charset.StandardCharsets;

/**
 * Draggable live preview card for the background virtual screen. It is a small
 * glassy card with a live status indicator, rounded frame and aspect-correct
 * image area; it lives in the already-running DshService process.
 */
final class VsreenPreview {
    private static final String TAG = "VsreenPreview";
    private static final Handler MAIN = new Handler(Looper.getMainLooper());
    private static final long POLL_MS = 600L;
    private static final int MAX_ERRORS = 16;

    private static final int BG_TOP = 0xFF0D1728;
    private static final int BG_BOTTOM = 0xFF17263F;
    private static final int CARD_STROKE = 0xFF2A3F62;
    private static final int TEXT_PRIMARY = 0xFFF2F6FC;
    private static final int TEXT_MUTED = 0xFF8EA2BF;
    private static final int ACCENT = 0xFF4F8CFF;
    private static final int LIVE_GREEN = 0xFF34D399;
    private static final int WAIT_AMBER = 0xFFFBBF24;

    private static volatile boolean running;
    private static Context appContext;
    private static View rootView;
    private static FrameLayout imageFrame;
    private static ImageView imageView;
    private static TextView placeholderView;
    private static TextView statusView;
    private static View statusDot;
    private static WindowManager windowManager;
    private static WindowManager.LayoutParams layoutParams;
    private static Thread pollThread;
    private static int windowWidth;
    private static int windowHeight;
    private static int titleHeight;
    private static int imageHeight;
    private static int pad;
    private static boolean userMoved;
    private static int lastPreviewW;
    private static int lastPreviewH;
    private static boolean live;

    private VsreenPreview() {
    }

    static void start(Context context) {
        appContext = context.getApplicationContext();
        MAIN.post(VsreenPreview::startOnMain);
    }

    static void stop() {
        running = false;
        MAIN.post(VsreenPreview::stopOnMain);
    }

    static boolean isRunning() {
        return running && rootView != null;
    }

    private static int dp(int value) {
        return Math.round(TypedValue.applyDimension(TypedValue.COMPLEX_UNIT_DIP,
                value, appContext.getResources().getDisplayMetrics()));
    }

    private static GradientDrawable round(int fill, float radiusDp, int stroke) {
        GradientDrawable drawable = new GradientDrawable();
        drawable.setColor(fill);
        drawable.setCornerRadius(dp(Math.round(radiusDp)));
        if (stroke != 0) {
            drawable.setStroke(dp(1), stroke);
        }
        return drawable;
    }

    private static void startOnMain() {
        if (running && rootView != null) {
            return;
        }
        if (appContext == null) {
            return;
        }
        if (!Settings.canDrawOverlays(appContext)) {
            Log.i(TAG, "overlay permission not granted; skipping preview window");
            return;
        }
        try {
            pad = dp(8);
            titleHeight = dp(36);
            int initialImgW = dp(178);
            int initialImgH = dp(260);
            windowWidth = initialImgW + pad * 2;
            windowHeight = titleHeight + dp(6) + initialImgH + pad * 2;
            userMoved = false;
            live = false;
            lastPreviewW = 0;
            lastPreviewH = 0;

            windowManager = (WindowManager) appContext.getSystemService(Context.WINDOW_SERVICE);
            WindowManager.LayoutParams params = new WindowManager.LayoutParams(
                    windowWidth, windowHeight,
                    WindowManager.LayoutParams.TYPE_APPLICATION_OVERLAY,
                    WindowManager.LayoutParams.FLAG_NOT_FOCUSABLE
                            | WindowManager.LayoutParams.FLAG_NOT_TOUCH_MODAL
                            | WindowManager.LayoutParams.FLAG_LAYOUT_IN_SCREEN,
                    PixelFormat.TRANSLUCENT);
            params.gravity = Gravity.TOP | Gravity.START;
            params.x = Math.max(0, appContext.getResources().getDisplayMetrics().widthPixels
                    - windowWidth - dp(12));
            params.y = dp(130);
            layoutParams = params;

            LinearLayout root = new LinearLayout(appContext);
            root.setOrientation(LinearLayout.VERTICAL);
            root.setPadding(pad, pad, pad, pad);
            GradientDrawable bg = new GradientDrawable(
                    GradientDrawable.Orientation.TL_BR,
                    new int[]{BG_TOP, BG_BOTTOM});
            bg.setCornerRadius(dp(18));
            bg.setStroke(dp(1), CARD_STROKE);
            root.setBackground(bg);
            root.setClipToOutline(true);
            root.setElevation(dp(10));

            // ---- title row ----
            LinearLayout titleBar = new LinearLayout(appContext);
            titleBar.setOrientation(LinearLayout.HORIZONTAL);
            titleBar.setGravity(Gravity.CENTER_VERTICAL);
            titleBar.setPadding(dp(4), 0, 0, 0);

            statusDot = new View(appContext);
            statusDot.setBackground(round(WAIT_AMBER, 4, 0));
            titleBar.addView(statusDot, new LinearLayout.LayoutParams(dp(8), dp(8)));

            TextView title = new TextView(appContext);
            title.setText("虚拟屏预览");
            title.setTextColor(TEXT_PRIMARY);
            title.setTextSize(TypedValue.COMPLEX_UNIT_SP, 12);
            title.setTypeface(Typeface.create("sans-serif-medium", Typeface.NORMAL));
            title.setSingleLine(true);
            LinearLayout.LayoutParams titleParams = new LinearLayout.LayoutParams(
                    ViewGroup.LayoutParams.WRAP_CONTENT,
                    ViewGroup.LayoutParams.WRAP_CONTENT);
            titleParams.leftMargin = dp(7);
            titleBar.addView(title, titleParams);

            statusView = new TextView(appContext);
            statusView.setText("等待画面");
            statusView.setTextColor(TEXT_MUTED);
            statusView.setTextSize(TypedValue.COMPLEX_UNIT_SP, 10);
            statusView.setSingleLine(true);
            LinearLayout.LayoutParams statusParams = new LinearLayout.LayoutParams(
                    ViewGroup.LayoutParams.WRAP_CONTENT,
                    ViewGroup.LayoutParams.WRAP_CONTENT);
            statusParams.leftMargin = dp(7);
            titleBar.addView(statusView, statusParams);

            View spacer = new View(appContext);
            titleBar.addView(spacer, new LinearLayout.LayoutParams(0, 1, 1f));

            TextView close = new TextView(appContext);
            close.setText("×");
            close.setTextColor(0xFFDCE7FF);
            close.setTextSize(TypedValue.COMPLEX_UNIT_SP, 15);
            close.setGravity(Gravity.CENTER);
            close.setBackground(round(0xFF1D2C45, 14, 0xFF304260));
            close.setContentDescription("关闭预览");
            close.setOnClickListener(v -> stop());
            titleBar.addView(close, new LinearLayout.LayoutParams(dp(28), dp(28)));
            root.addView(titleBar, new LinearLayout.LayoutParams(
                    ViewGroup.LayoutParams.MATCH_PARENT, titleHeight));

            // ---- image card ----
            imageFrame = new FrameLayout(appContext);
            GradientDrawable frameBg = new GradientDrawable(
                    GradientDrawable.Orientation.TL_BR,
                    new int[]{0xFF0A1424, 0xFF101D32});
            frameBg.setCornerRadius(dp(12));
            frameBg.setStroke(dp(1), 0xFF22334F);
            imageFrame.setBackground(frameBg);
            imageFrame.setClipToOutline(true);
            LinearLayout.LayoutParams frameParams = new LinearLayout.LayoutParams(
                    ViewGroup.LayoutParams.MATCH_PARENT, initialImgH);
            frameParams.topMargin = dp(6);
            root.addView(imageFrame, frameParams);

            imageView = new ImageView(appContext);
            imageView.setScaleType(ImageView.ScaleType.FIT_CENTER);
            imageView.setContentDescription("虚拟屏预览画面");
            imageFrame.addView(imageView, new FrameLayout.LayoutParams(
                    ViewGroup.LayoutParams.MATCH_PARENT,
                    ViewGroup.LayoutParams.MATCH_PARENT));

            placeholderView = new TextView(appContext);
            placeholderView.setText("等待虚拟屏画面…");
            placeholderView.setTextColor(0xFF7E92B2);
            placeholderView.setTextSize(TypedValue.COMPLEX_UNIT_SP, 11);
            placeholderView.setGravity(Gravity.CENTER);
            placeholderView.setBackground(round(0xFF0A1424, 12, 0));
            imageFrame.addView(placeholderView, new FrameLayout.LayoutParams(
                    ViewGroup.LayoutParams.MATCH_PARENT,
                    ViewGroup.LayoutParams.MATCH_PARENT));

            root.setOnTouchListener(new View.OnTouchListener() {
                private float downRawX;
                private float downRawY;
                private int downX;
                private int downY;
                private boolean dragging;

                @Override
                public boolean onTouch(View v, MotionEvent event) {
                    if (layoutParams == null || rootView == null || windowManager == null) {
                        return false;
                    }
                    switch (event.getActionMasked()) {
                        case MotionEvent.ACTION_DOWN:
                            downRawX = event.getRawX();
                            downRawY = event.getRawY();
                            downX = layoutParams.x;
                            downY = layoutParams.y;
                            dragging = false;
                            return true;
                        case MotionEvent.ACTION_MOVE:
                            float dx = event.getRawX() - downRawX;
                            float dy = event.getRawY() - downRawY;
                            if (Math.abs(dx) > dp(3) || Math.abs(dy) > dp(3)) {
                                dragging = true;
                            }
                            if (dragging) {
                                userMoved = true;
                                layoutParams.x = downX + Math.round(dx);
                                layoutParams.y = downY + Math.round(dy);
                                clampAndUpdate();
                            }
                            return true;
                        case MotionEvent.ACTION_UP:
                        case MotionEvent.ACTION_CANCEL:
                            return dragging;
                        default:
                            return true;
                    }
                }
            });

            rootView = root;
            root.setAlpha(0f);
            windowManager.addView(root, params);
            root.animate().alpha(1f).setDuration(180L).start();
            running = true;
            startPollThread();
            Log.i(TAG, "vscreen preview window shown");
        } catch (Throwable t) {
            Log.w(TAG, "show preview failed", t);
            cleanupOnMain();
        }
    }

    private static void clampAndUpdate() {
        if (layoutParams == null || rootView == null || windowManager == null) {
            return;
        }
        int[] size = screenSize();
        int maxX = Math.max(0, size[0] - windowWidth);
        int maxY = Math.max(0, size[1] - windowHeight);
        layoutParams.x = Math.max(0, Math.min(layoutParams.x, maxX));
        layoutParams.y = Math.max(0, Math.min(layoutParams.y, maxY));
        try {
            windowManager.updateViewLayout(rootView, layoutParams);
        } catch (Throwable ignored) {
        }
    }

    private static int[] screenSize() {
        if (appContext == null) {
            return new int[]{1080, 1920};
        }
        android.util.DisplayMetrics metrics = appContext.getResources().getDisplayMetrics();
        return new int[]{metrics.widthPixels, metrics.heightPixels};
    }

    /** Fit the window to the preview's aspect ratio so there are no black bars. */
    private static void applyPreviewAspect(int previewW, int previewH) {
        if (previewW <= 0 || previewH <= 0 || rootView == null || imageFrame == null
                || layoutParams == null || windowManager == null) {
            return;
        }
        if (previewW == lastPreviewW && previewH == lastPreviewH) {
            return;
        }
        lastPreviewW = previewW;
        lastPreviewH = previewH;
        int maxImgW = dp(196);
        int maxImgH = dp(340);
        float scale = Math.min(maxImgW / (float) previewW, maxImgH / (float) previewH);
        int imgW = Math.max(dp(120), Math.round(previewW * scale));
        int imgH = Math.max(dp(80), Math.round(previewH * scale));
        int newWindowW = imgW + pad * 2;
        int newWindowH = titleHeight + dp(6) + imgH + pad * 2;
        ViewGroup.LayoutParams frameParams = imageFrame.getLayoutParams();
        if (frameParams != null) {
            frameParams.width = ViewGroup.LayoutParams.MATCH_PARENT;
            frameParams.height = imgH;
            imageFrame.setLayoutParams(frameParams);
        }
        windowWidth = newWindowW;
        windowHeight = newWindowH;
        layoutParams.width = newWindowW;
        layoutParams.height = newWindowH;
        int[] size = screenSize();
        if (!userMoved) {
            layoutParams.x = Math.max(0, size[0] - windowWidth - dp(12));
            layoutParams.y = Math.min(dp(130), Math.max(0, size[1] - windowHeight));
        } else {
            layoutParams.x = Math.max(0, Math.min(layoutParams.x, size[0] - windowWidth));
            layoutParams.y = Math.max(0, Math.min(layoutParams.y, size[1] - windowHeight));
        }
        try {
            windowManager.updateViewLayout(rootView, layoutParams);
        } catch (Throwable ignored) {
        }
    }

    private static void setLive(boolean value) {
        if (live == value && statusView != null) {
            return;
        }
        live = value;
        if (statusView == null || statusDot == null) {
            return;
        }
        statusView.setText(value ? "实时" : "等待画面");
        statusView.setTextColor(value ? LIVE_GREEN : TEXT_MUTED);
        statusDot.setBackground(round(value ? LIVE_GREEN : WAIT_AMBER, 4, 0));
    }

    private static void startPollThread() {
        if (pollThread != null && pollThread.isAlive()) {
            return;
        }
        pollThread = new Thread(() -> {
            int errors = 0;
            while (running) {
                String body = fetchPreview();
                if (!running) {
                    break;
                }
                boolean gotFrame = false;
                if (body != null) {
                    try {
                        JSONObject json = new JSONObject(body);
                        if (json.optBoolean("ok", false) && json.has("previewB64")) {
                            byte[] jpeg = Base64.decode(json.optString("previewB64"), Base64.DEFAULT);
                            final Bitmap bitmap = BitmapFactory.decodeByteArray(jpeg, 0, jpeg.length);
                            if (bitmap != null) {
                                gotFrame = true;
                                errors = 0;
                                final int previewW = json.optInt("width", 0);
                                final int previewH = json.optInt("height", 0);
                                MAIN.post(() -> {
                                    if (running && imageView != null) {
                                        imageView.setImageBitmap(bitmap);
                                        if (placeholderView != null) {
                                            placeholderView.setVisibility(View.GONE);
                                        }
                                        setLive(true);
                                        applyPreviewAspect(previewW, previewH);
                                    }
                                });
                            }
                        }
                    } catch (Throwable ignored) {
                    }
                }
                if (!gotFrame) {
                    errors++;
                    if (errors >= MAX_ERRORS) {
                        Log.i(TAG, "preview unavailable repeatedly; hiding");
                        stop();
                        break;
                    }
                }
                try {
                    Thread.sleep(POLL_MS);
                } catch (InterruptedException e) {
                    Thread.currentThread().interrupt();
                    break;
                }
            }
        }, "dsq-vscreen-preview");
        pollThread.start();
    }

    private static String fetchPreview() {
        HttpURLConnection connection = null;
        try {
            URL url = new URL("http://127.0.0.1:" + VsreenBridge.CORE_PORT + "/vscreen/preview");
            connection = (HttpURLConnection) url.openConnection();
            connection.setConnectTimeout(1200);
            connection.setReadTimeout(1500);
            connection.setRequestProperty("X-DSH-Token", LocalAuth.token(appContext));
            int code = connection.getResponseCode();
            InputStream stream = code >= 400
                    ? connection.getErrorStream() : connection.getInputStream();
            if (stream == null) {
                return null;
            }
            try (InputStream in = stream) {
                ByteArrayOutputStream out = new ByteArrayOutputStream();
                byte[] buffer = new byte[8192];
                int read;
                while ((read = in.read(buffer)) > 0) {
                    out.write(buffer, 0, read);
                }
                return new String(out.toByteArray(), StandardCharsets.UTF_8);
            }
        } catch (Throwable t) {
            return null;
        } finally {
            if (connection != null) {
                connection.disconnect();
            }
        }
    }

    private static void stopOnMain() {
        running = false;
        cleanupOnMain();
    }

    private static void cleanupOnMain() {
        Thread thread = pollThread;
        pollThread = null;
        if (thread != null) {
            thread.interrupt();
        }
        if (rootView != null && windowManager != null) {
            try {
                windowManager.removeView(rootView);
            } catch (Throwable ignored) {
            }
        }
        rootView = null;
        imageFrame = null;
        imageView = null;
        placeholderView = null;
        statusView = null;
        statusDot = null;
        windowManager = null;
        layoutParams = null;
        live = false;
        userMoved = false;
        lastPreviewW = 0;
        lastPreviewH = 0;
    }
}
