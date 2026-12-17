package com.jiurongzhaozs.dsq;

import android.content.Context;
import android.content.SharedPreferences;
import android.content.pm.PackageInfo;
import android.os.Build;
import android.util.Log;
import android.webkit.WebView;

import java.io.File;
import java.io.FileInputStream;
import java.io.FileOutputStream;
import java.io.InputStream;
import java.nio.charset.StandardCharsets;
import java.text.SimpleDateFormat;
import java.util.Date;
import java.util.Locale;

/**
 * Small persistent diary of DSH runtime starts/stops. It survives process
 * death, so the next start can tell whether the previous run was killed by the
 * system, interrupted by a device reboot, or ended by an App / WebView update.
 * The file is written to host filesDir/home (mounted as /root inside proot) so
 * the AI and the user can read it at /root/.dsq-engine.log.
 */
final class EngineJournal {
    private static final String TAG = "EngineJournal";
    private static final String PREFS = "dsq_engine_journal";
    private static final String FILE_NAME = ".dsq-engine.log";
    private static final int MAX_BYTES = 128 * 1024;
    private static final int KEEP_BYTES = 64 * 1024;

    private EngineJournal() {
    }

    static synchronized void onRuntimeStart(Context context) {
        SharedPreferences prefs = context.getSharedPreferences(PREFS,
                Context.MODE_PRIVATE);
        String boot = bootId();
        String webview = webViewVersion();
        String app = appVersion(context);
        boolean wasRunning = prefs.getBoolean("running", false);
        long lastStart = prefs.getLong("last_start", 0L);
        String prevBoot = prefs.getString("boot_id", "");
        String prevWebView = prefs.getString("webview", "");
        String prevApp = prefs.getString("app_version", "");

        StringBuilder text = new StringBuilder();
        text.append("=== runtime start ").append(now()).append(" ===\n");
        text.append("boot_id=").append(boot)
                .append(" webview=").append(webview)
                .append(" app=").append(app).append('\n');
        if (wasRunning) {
            if (!prevBoot.isEmpty() && !boot.isEmpty()
                    && !prevBoot.equals(boot)) {
                text.append("上次运行中设备重启过（boot_id 变化")
                        .append(lastStart > 0
                                ? "，上次启动于 " + ago(lastStart) : "")
                        .append("）\n");
            } else {
                text.append("上次引擎在运行中异常结束（进程被杀/系统回收")
                        .append(lastStart > 0
                                ? "，上次启动于 " + ago(lastStart) : "")
                        .append("）\n");
            }
        }
        if (!prevWebView.isEmpty() && !prevWebView.equals(webview)) {
            text.append("系统 WebView 版本变化: ")
                    .append(prevWebView).append(" -> ").append(webview)
                    .append("（更新 WebView 会杀掉使用它的进程）\n");
        }
        if (!prevApp.isEmpty() && !prevApp.equals(app)) {
            text.append("App 版本变化: ").append(prevApp)
                    .append(" -> ").append(app).append('\n');
        }
        if (Build.VERSION.SDK_INT >= 30) {
            try {
                String exitInfo = EngineExitInfo.describeLastExit(context);
                if (exitInfo != null && !exitInfo.isEmpty()) {
                    text.append(exitInfo);
                }
            } catch (Throwable ignored) {
            }
        }
        append(context, text.toString());
        prefs.edit()
                .putBoolean("running", true)
                .putLong("last_start", System.currentTimeMillis())
                .putString("boot_id", boot)
                .putString("webview", webview)
                .putString("app_version", app)
                .apply();
    }

    static synchronized void onReady(Context context, String url) {
        String safe = url == null ? ""
                : url.replaceAll("token=[^&\\s]+", "token=[redacted]");
        append(context, "--- runtime ready " + now()
                + " url=" + safe + "\n");
    }

    static synchronized void onRuntimeExit(Context context, String reason) {
        append(context, "--- runtime exit " + now()
                + " reason=" + reason + "\n");
        context.getSharedPreferences(PREFS, Context.MODE_PRIVATE)
                .edit().putBoolean("running", false).apply();
    }

    private static void append(Context context, String text) {
        Log.i(TAG, text.trim());
        File home = new File(context.getFilesDir(), "home");
        if (!home.exists()) {
            home.mkdirs();
        }
        File file = new File(home, FILE_NAME);
        try {
            if (file.length() + text.length() > MAX_BYTES
                    && file.length() > KEEP_BYTES) {
                byte[] old = readAll(file);
                int keep = Math.min(KEEP_BYTES, old.length);
                try (FileOutputStream out = new FileOutputStream(file, false)) {
                    out.write(old, old.length - keep, keep);
                }
            }
            try (FileOutputStream out = new FileOutputStream(file, true)) {
                out.write(text.getBytes(StandardCharsets.UTF_8));
            }
        } catch (Throwable t) {
            Log.w(TAG, "journal write failed", t);
        }
    }

    private static byte[] readAll(File file) throws Exception {
        try (InputStream in = new FileInputStream(file)) {
            java.io.ByteArrayOutputStream out = new java.io.ByteArrayOutputStream();
            byte[] buffer = new byte[8192];
            int read;
            while ((read = in.read(buffer)) > 0) {
                out.write(buffer, 0, read);
            }
            return out.toByteArray();
        }
    }

    private static String bootId() {
        try (InputStream in = new FileInputStream(
                "/proc/sys/kernel/random/boot_id")) {
            byte[] buffer = new byte[128];
            int read = in.read(buffer);
            if (read > 0) {
                return new String(buffer, 0, read,
                        StandardCharsets.UTF_8).trim();
            }
        } catch (Throwable ignored) {
        }
        return "";
    }

    private static String webViewVersion() {
        try {
            PackageInfo info = WebView.getCurrentWebViewPackage();
            if (info == null) {
                return "unknown";
            }
            return info.packageName + " " + info.versionName;
        } catch (Throwable t) {
            return "unknown";
        }
    }

    private static String appVersion(Context context) {
        try {
            PackageInfo info = context.getPackageManager()
                    .getPackageInfo(context.getPackageName(), 0);
            return String.valueOf(info.versionName);
        } catch (Throwable t) {
            return "unknown";
        }
    }

    private static String now() {
        return new SimpleDateFormat("yyyy-MM-dd HH:mm:ss", Locale.US)
                .format(new Date());
    }

    private static String ago(long startMs) {
        long seconds = Math.max(0L,
                (System.currentTimeMillis() - startMs) / 1000L);
        if (seconds < 60) {
            return seconds + " 秒前";
        }
        if (seconds < 3600) {
            return (seconds / 60) + " 分钟前";
        }
        return (seconds / 3600) + " 小时前";
    }
}
