package com.jiurongzhaozs.dsq;

import android.content.Context;
import android.graphics.Bitmap;
import android.graphics.BitmapFactory;
import android.graphics.Color;
import android.graphics.PixelFormat;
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
 * Small draggable overlay that shows live (JPEG) frames from the vscreen core.
 * It lives inside the already-running DshService process, so showing it does
 * not require starting another background service. Overlay permission is
 * required; without it the AI still gets full-resolution screenshots.
 */
final class VsreenPreview {
    private static final String TAG = "VsreenPreview";
    private static final Handler MAIN = new Handler(Looper.getMainLooper());
    private static final long POLL_MS = 600L;
    private static final int MAX_ERRORS = 16;

    private static volatile boolean running;
    private static Context appContext;
    private static View rootView;
    private static ImageView imageView;
    private static WindowManager windowManager;
    private static WindowManager.LayoutParams layoutParams;
    private static Thread pollThread;
    private static int windowWidth;
    private static int titleHeight;
    private static int imageHeight;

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
            windowWidth = dp(190);
            titleHeight = dp(30);
            imageHeight = dp(250);
            windowManager = (WindowManager) appContext.getSystemService(Context.WINDOW_SERVICE);
            WindowManager.LayoutParams params = new WindowManager.LayoutParams(
                    windowWidth, WindowManager.LayoutParams.WRAP_CONTENT,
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

            FrameLayout root = new FrameLayout(appContext);
            GradientDrawable background = new GradientDrawable();
            background.setColor(0xE61B1B1F);
            background.setCornerRadius(dp(10));
            root.setBackground(background);
            root.setClipToOutline(true);

            LinearLayout column = new LinearLayout(appContext);
            column.setOrientation(LinearLayout.VERTICAL);
            root.addView(column, new FrameLayout.LayoutParams(
                    ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT));

            LinearLayout titleBar = new LinearLayout(appContext);
            titleBar.setOrientation(LinearLayout.HORIZONTAL);
            titleBar.setGravity(Gravity.CENTER_VERTICAL);
            titleBar.setPadding(dp(10), 0, dp(2), 0);
            TextView title = new TextView(appContext);
            title.setText("虚拟屏预览");
            title.setTextColor(0xFFE8E8EA);
            title.setTextSize(TypedValue.COMPLEX_UNIT_SP, 11);
            title.setSingleLine(true);
            titleBar.addView(title, new LinearLayout.LayoutParams(0,
                    ViewGroup.LayoutParams.WRAP_CONTENT, 1f));
            TextView close = new TextView(appContext);
            close.setText("✕");
            close.setTextColor(0xFFE8E8EA);
            close.setTextSize(TypedValue.COMPLEX_UNIT_SP, 14);
            close.setGravity(Gravity.CENTER);
            close.setPadding(dp(10), 0, dp(10), 0);
            close.setOnClickListener(v -> stop());
            titleBar.addView(close, new LinearLayout.LayoutParams(
                    ViewGroup.LayoutParams.WRAP_CONTENT, titleHeight));
            column.addView(titleBar, new LinearLayout.LayoutParams(
                    ViewGroup.LayoutParams.MATCH_PARENT, titleHeight));

            ImageView image = new ImageView(appContext);
            image.setScaleType(ImageView.ScaleType.FIT_CENTER);
            image.setBackgroundColor(Color.BLACK);
            image.setContentDescription("虚拟屏预览画面");
            column.addView(image, new LinearLayout.LayoutParams(
                    ViewGroup.LayoutParams.MATCH_PARENT, imageHeight));
            imageView = image;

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
                            layoutParams.x = downX + Math.round(dx);
                            layoutParams.y = downY + Math.round(dy);
                            try {
                                windowManager.updateViewLayout(rootView, layoutParams);
                            } catch (Throwable ignored) {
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
            windowManager.addView(root, params);
            running = true;
            startPollThread();
            Log.i(TAG, "vscreen preview window shown");
        } catch (Throwable t) {
            Log.w(TAG, "show preview failed", t);
            cleanupOnMain();
        }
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
                            Bitmap bitmap = BitmapFactory.decodeByteArray(jpeg, 0, jpeg.length);
                            if (bitmap != null) {
                                gotFrame = true;
                                errors = 0;
                                MAIN.post(() -> {
                                    if (running && imageView != null) {
                                        imageView.setImageBitmap(bitmap);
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
        imageView = null;
        windowManager = null;
        layoutParams = null;
    }
}
