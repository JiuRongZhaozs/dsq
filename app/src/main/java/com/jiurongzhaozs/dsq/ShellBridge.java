package com.jiurongzhaozs.dsq;

import android.app.AppOpsManager;
import android.app.Notification;
import android.app.NotificationChannel;
import android.app.NotificationManager;
import android.app.usage.UsageStats;
import android.app.usage.UsageStatsManager;
import android.content.ClipData;
import android.content.ClipboardManager;
import android.content.Context;
import android.content.Intent;
import android.content.pm.PackageManager;
import android.media.AudioManager;
import android.os.IBinder;
import android.os.ParcelFileDescriptor;
import android.provider.Settings;
import android.util.Log;

import org.json.JSONObject;

import java.io.ByteArrayOutputStream;
import java.io.File;
import java.io.FileOutputStream;
import java.io.InputStream;
import java.io.OutputStream;
import java.net.InetAddress;
import java.net.InetSocketAddress;
import java.net.ServerSocket;
import java.net.Socket;
import java.nio.charset.StandardCharsets;
import java.util.ArrayList;
import java.util.Collections;
import java.util.Comparator;
import java.util.HashMap;
import java.util.List;
import java.util.Locale;
import java.util.Map;
import java.util.concurrent.TimeUnit;

import moe.shizuku.server.IRemoteProcess;
import moe.shizuku.server.IShizukuService;
import rikka.shizuku.Shizuku;

/**
 * App-side privileged shell bridge for the DSH tools that run inside proot.
 * The plugins cannot see Android's su/app_process inside the Ubuntu rootfs, so
 * they POST here instead. Runs the command with root when available, otherwise
 * through Shizuku's shell identity. Authenticated with the per-install local
 * token (X-DSH-Token or JSON body token).
 */
final class ShellBridge {
    static final int PORT = 3081;
    private static final String TAG = "ShellBridge";
    private static final int MAX_BODY = 1024 * 1024;
    private static final int MAX_OUT = 16000;
    private static final int MAX_ERR = 4000;

    private static volatile boolean running;
    private static volatile ServerSocket serverSocket;
    private static volatile Thread acceptThread;
    private static volatile Context appContext;
    private static volatile boolean rootAvailable;
    private static volatile boolean rootProbed;
    private static volatile int rootStyle;
    private static Process longRunningRoot;
    private static IRemoteProcess longRunningShizuku;
    private static volatile boolean longRunningAdb;

    private ShellBridge() {
    }

    static synchronized void start(Context context) {
        appContext = context.getApplicationContext();
        if (running) {
            return;
        }
        try {
            ServerSocket socket = new ServerSocket();
            socket.setReuseAddress(true);
            socket.bind(new InetSocketAddress("127.0.0.1", PORT));
            serverSocket = socket;
            running = true;
            acceptThread = new Thread(() -> acceptLoop(socket), "dsq-shell-bridge");
            acceptThread.start();
            Log.i(TAG, "privileged shell bridge listening on 127.0.0.1:" + PORT);
        } catch (Throwable t) {
            running = false;
            Log.w(TAG, "shell bridge bind failed", t);
        }
    }

    static synchronized void stop() {
        running = false;
        ServerSocket socket = serverSocket;
        serverSocket = null;
        if (socket != null) {
            try {
                socket.close();
            } catch (Throwable ignored) {
            }
        }
    }

    /** Probe root once. Runs a quick su command; safe to call before runtime start. */
    static boolean probeRoot() {
        if (rootProbed) {
            return rootAvailable;
        }
        boolean found = false;
        String su = findSu();
        Log.i(TAG, "root probe su=" + su);
        if (su != null) {
            ShellResult result = runRootWithStyle(su, 0, "id", 1800);
            Log.i(TAG, "root probe style0 ok=" + result.ok + " exit="
                    + result.exitCode + " out=" + result.stdout + " err="
                    + result.stderr + " error=" + result.error);
            if (isRootId(result)) {
                rootStyle = 0;
                found = true;
            } else {
                result = runRootWithStyle(su, 1, "id", 1800);
                Log.i(TAG, "root probe style1 ok=" + result.ok + " exit="
                        + result.exitCode + " out=" + result.stdout + " err="
                        + result.stderr + " error=" + result.error);
                if (isRootId(result)) {
                    rootStyle = 1;
                    found = true;
                }
            }
        }
        rootAvailable = found;
        rootProbed = true;
        Log.i(TAG, "root available=" + found);
        return found;
    }

    static boolean isRootAvailable() {
        return rootAvailable;
    }

    static boolean isShizukuBinderAlive() {
        try {
            return Shizuku.pingBinder();
        } catch (Throwable t) {
            return false;
        }
    }

    static boolean isShizukuGranted() {
        try {
            return Shizuku.pingBinder()
                    && Shizuku.checkSelfPermission() == PackageManager.PERMISSION_GRANTED;
        } catch (Throwable t) {
            return false;
        }
    }

    static boolean canRunPrivileged() {
        return rootAvailable || isShizukuGranted();
    }

    static ShellResult runCommand(String command, int timeoutMs) {
        String cmd = command == null ? "" : command;
        int timeout = Math.max(1000, Math.min(120000, timeoutMs <= 0 ? 30000 : timeoutMs));
        if (cmd.isEmpty()) {
            return new ShellResult(false, -1, "", "", "空命令");
        }
        if (rootAvailable) {
            String su = findSu();
            if (su != null) {
                return runRootWithStyle(su, rootStyle, cmd, timeout);
            }
        }
        if (isShizukuGranted()) {
            return runShizuku(cmd, timeout);
        }
        // Third channel: adb server already running inside the DSH rootfs
        // (wireless debugging). It executes as uid 2000, just like Shizuku.
        ShellResult adb = LocalAdb.exec(cmd, timeout);
        if (!LocalAdb.channelUnavailable(adb)) {
            return adb;
        }
        if (isShizukuBinderAlive()) {
            return new ShellResult(false, -1, "", "",
                    "需要 root、Shizuku 或无线调试 ADB（当前都不可用："
                            + "Shizuku 已连接但尚未授权；" + adb.error + "）"
                            + "：请在通知栏“工具”中授权 Shizuku，或在 DSQ 终端里连接无线调试 adb");
        }
        return new ShellResult(false, -1, "", "",
                "需要 root、Shizuku 或无线调试 ADB（当前都不可用："
                        + adb.error + "）"
                        + "：请在工具页授权 Shizuku，或在 DSQ 终端执行 adb start-server / adb connect");
    }

    /**
     * Write a file on the device as root/Shizuku (used to install the vscreen
     * helper jar into /data/local/tmp without relying on shared storage
     * permissions). Returns the same result shape as runCommand.
     */
    static ShellResult pushFile(String remotePath, byte[] data) {
        if (remotePath == null || remotePath.isEmpty() || data == null) {
            return new ShellResult(false, -1, "", "", "无效的文件推送参数");
        }
        String target = shellQuote(remotePath);
        String script = "cat > " + target + " && chmod 644 " + target;
        // 虚拟屏按需启动：不根据缓存标记预判/拦截，直接尝试可用通道；
        // 只有真正执行失败时才返回错误。
        ShellResult rootResult = null;
        String su = findSu();
        if (rootAvailable && su != null) {
            rootResult = pushRoot(su, rootStyle, script, data);
            if (rootResult.ok) {
                return rootResult;
            }
        }
        ShellResult shizukuResult = null;
        if (isShizukuBinderAlive() || isShizukuGranted()) {
            shizukuResult = pushShizuku(script, data);
            if (shizukuResult.ok) {
                return shizukuResult;
            }
        }
        // Third channel: push through the adb server's shell stdin. The jar is
        // small, and this avoids depending on the binary sync protocol.
        ShellResult adbResult = LocalAdb.pushFile(remotePath, data);
        if (adbResult.ok) {
            return adbResult;
        }
        if (!LocalAdb.channelUnavailable(adbResult)) {
            return adbResult;
        }
        StringBuilder detail = new StringBuilder();
        if (rootResult != null && rootResult.error != null) {
            detail.append(rootResult.error);
        }
        if (shizukuResult != null && shizukuResult.error != null) {
            if (detail.length() > 0) detail.append("；");
            detail.append(shizukuResult.error);
        }
        if (detail.length() > 0) detail.append("；");
        detail.append(adbResult.error);
        return new ShellResult(false, -1, "", "",
                "推送失败：未找到可用的 root / Shizuku / 无线调试 ADB 通道（"
                        + detail + "）");
    }

    private static ShellResult pushRoot(String su, int style, String script,
            byte[] data) {
        Process process = null;
        try {
            ProcessBuilder builder;
            if (style == 1) {
                builder = new ProcessBuilder(su, "0", "sh", "-c", script);
            } else {
                builder = new ProcessBuilder(su, "-c", script);
            }
            process = builder.start();
            final InputStream stdout = process.getInputStream();
            final InputStream stderr = process.getErrorStream();
            final String[] out = new String[1];
            final String[] err = new String[1];
            Thread outThread = new Thread(() -> out[0] = readStream(stdout, 65536));
            Thread errThread = new Thread(() -> err[0] = readStream(stderr, 65536));
            outThread.start();
            errThread.start();
            try (OutputStream stdin = process.getOutputStream()) {
                stdin.write(data);
                stdin.flush();
            }
            boolean finished = process.waitFor(15000, TimeUnit.MILLISECONDS);
            if (!finished) {
                destroyProcess(process);
            }
            joinQuietly(outThread, 800);
            joinQuietly(errThread, 800);
            if (!finished) {
                return new ShellResult(false, -1, truncate(out[0], MAX_OUT),
                        truncate(err[0], MAX_ERR), "推送文件超时");
            }
            int code = process.exitValue();
            return new ShellResult(code == 0, code, truncate(out[0], MAX_OUT),
                    truncate(err[0], MAX_ERR), code == 0 ? null : "推送文件失败");
        } catch (Throwable t) {
            if (process != null) {
                destroyProcess(process);
            }
            return new ShellResult(false, -1, "", "", "推送失败：" + t.getMessage());
        }
    }

    private static ShellResult pushShizuku(String script, byte[] data) {
        IRemoteProcess remote = null;
        try {
            IBinder binder = Shizuku.getBinder();
            if (binder == null) {
                return new ShellResult(false, -1, "", "", "Shizuku 服务未连接");
            }
            IShizukuService service = IShizukuService.Stub.asInterface(binder);
            if (service == null) {
                return new ShellResult(false, -1, "", "", "Shizuku 服务不可用");
            }
            remote = service.newProcess(
                    new String[]{"/system/bin/sh", "-c", script}, null, null);
            if (remote == null) {
                return new ShellResult(false, -1, "", "", "Shizuku newProcess 返回空");
            }
            final IRemoteProcess process = remote;
            final InputStream stdout = new ParcelFileDescriptor.AutoCloseInputStream(
                    process.getInputStream());
            final InputStream stderr = new ParcelFileDescriptor.AutoCloseInputStream(
                    process.getErrorStream());
            final String[] out = new String[1];
            final String[] err = new String[1];
            Thread outThread = new Thread(() -> out[0] = readStream(stdout, 65536));
            Thread errThread = new Thread(() -> err[0] = readStream(stderr, 65536));
            outThread.start();
            errThread.start();
            ParcelFileDescriptor outPfd = process.getOutputStream();
            try (OutputStream stdin = new ParcelFileDescriptor.AutoCloseOutputStream(outPfd)) {
                stdin.write(data);
                stdin.flush();
            }
            long deadline = System.currentTimeMillis() + 15000L;
            boolean finished = false;
            while (System.currentTimeMillis() < deadline) {
                if (!process.alive()) {
                    finished = true;
                    break;
                }
                Thread.sleep(50L);
            }
            if (!finished) {
                try {
                    process.destroy();
                } catch (Throwable ignored) {
                }
            }
            joinQuietly(outThread, 800);
            joinQuietly(errThread, 800);
            if (!finished) {
                return new ShellResult(false, -1, truncate(out[0], MAX_OUT),
                        truncate(err[0], MAX_ERR), "推送文件超时");
            }
            int code = -1;
            try {
                code = process.exitValue();
            } catch (Throwable ignored) {
            }
            return new ShellResult(code == 0, code, truncate(out[0], MAX_OUT),
                    truncate(err[0], MAX_ERR), code == 0 ? null : "推送文件失败");
        } catch (Throwable t) {
            if (remote != null) {
                try {
                    remote.destroy();
                } catch (Throwable ignored) {
                }
            }
            return new ShellResult(false, -1, "", "", "Shizuku 推送失败：" + t.getMessage());
        }
    }

    private static String shellQuote(String value) {
        return "'" + String.valueOf(value).replace("'", "'\\''") + "'";
    }

    static String suPath() {
        return findSu();
    }

    private static String findSu() {
        String[] candidates = {
                "/system/xbin/su", "/system/bin/su", "/su/bin/su", "/sbin/su",
                "/debug_ramdisk/su"
        };
        for (int i = 0; i < candidates.length; i++) {
            File file = new File(candidates[i]);
            // Do not depend on File.canExecute(): some root managers/SELinux
            // policies let the process exec su while hiding execute permission
            // from the app's stat view. Try the actual exec and use the result.
            if (file.exists()) {
                return candidates[i];
            }
        }
        return "su";
    }

    /**
     * Start a long-running command as the shell user (uid 2000) — the vscreen
     * app_process core. createVirtualDisplay requires packageName
     * "com.android.shell" to match the calling uid, so even the root path drops
     * to uid 2000 before starting the core.
     *
     * Channels: root (su 2000), Shizuku (already shell unless Shizuku runs as
     * root), then a detached process launched through the local adb server.
     * Returns immediately once the wrapper was created; the caller polls the
     * core's HTTP port for readiness.
     */
    static synchronized ShellResult startLongRunning(String command) {
        if (command == null || command.isEmpty()) {
            return new ShellResult(false, -1, "", "", "空命令");
        }
        stopLongRunning();
        Throwable lastError = null;
        String quoted = shellQuote(command);
        if (rootAvailable) {
            String su = findSu();
            try {
                String rootScript = "su 2000 sh -c " + quoted;
                ProcessBuilder builder;
                if (rootStyle == 1) {
                    builder = new ProcessBuilder(su, "0", "sh", "-c", rootScript);
                } else {
                    builder = new ProcessBuilder(su, "-c", rootScript);
                }
                Process process = builder.start();
                longRunningRoot = process;
                drainInBackground(process.getInputStream(), "dsq-long-out");
                drainInBackground(process.getErrorStream(), "dsq-long-err");
                Log.i(TAG, "long-running root process started");
                return new ShellResult(true, 0, "", "", null);
            } catch (Throwable t) {
                lastError = t;
                Log.w(TAG, "long-running root start failed, trying Shizuku", t);
            }
        }
        try {
            if (isShizukuBinderAlive() || isShizukuGranted()) {
                IBinder binder = Shizuku.getBinder();
                if (binder == null) {
                    lastError = new IllegalStateException("Shizuku 服务未连接");
                } else {
                    IShizukuService service = IShizukuService.Stub.asInterface(binder);
                    if (service == null) {
                        lastError = new IllegalStateException("Shizuku 服务不可用");
                    } else {
                        // Shizuku started through wireless debugging already runs
                        // as shell; if it was started as root, drop to uid 2000.
                        String shScript = "if [ \"$(id -u)\" = \"0\" ]; then "
                                + "exec su 2000 sh -c " + quoted
                                + "; else exec sh -c " + quoted + "; fi";
                        IRemoteProcess remote = service.newProcess(
                                new String[]{"/system/bin/sh", "-c", shScript},
                                null, null);
                        if (remote == null) {
                            lastError = new IllegalStateException(
                                    "Shizuku newProcess 返回空");
                        } else {
                            longRunningShizuku = remote;
                            drainInBackground(new ParcelFileDescriptor.AutoCloseInputStream(
                                    remote.getInputStream()), "dsq-long-out");
                            drainInBackground(new ParcelFileDescriptor.AutoCloseInputStream(
                                    remote.getErrorStream()), "dsq-long-err");
                            Log.i(TAG, "long-running Shizuku process started");
                            return new ShellResult(true, 0, "", "", null);
                        }
                    }
                }
            }
        } catch (Throwable t) {
            lastError = t;
            Log.w(TAG, "startLongRunning via Shizuku failed", t);
        }
        // Third channel: adb. The core must survive the adb shell session, so
        // detach it (nohup/setsid if available) and redirect its stdio.
        ShellResult adb = startLongRunningThroughAdb(command, quoted);
        if (adb.ok) {
            return adb;
        }
        if (!LocalAdb.channelUnavailable(adb)) {
            Log.w(TAG, "startLongRunning via adb failed: " + adb.error);
            return adb;
        }
        String detail = adb.error;
        if (lastError != null && lastError.getMessage() != null) {
            detail = lastError.getMessage() + "；" + detail;
        }
        return new ShellResult(false, -1, "", "",
                "启动常驻进程失败：" + detail);
    }

    private static ShellResult startLongRunningThroughAdb(String command,
            String quoted) {
        // Prefer a launcher that ignores SIGHUP so the core survives the adb
        // shell session ending.
        ShellResult probe = LocalAdb.exec(
                "command -v nohup >/dev/null 2>&1 && echo nohup"
                        + " || (command -v setsid >/dev/null 2>&1 && echo setsid"
                        + " || echo none)", 5000);
        if (LocalAdb.channelUnavailable(probe)) {
            return probe;
        }
        String launcher = probe.ok ? probe.stdout.trim() : "";
        String cmd;
        if ("nohup".equals(launcher)) {
            cmd = "nohup sh -c " + quoted + " >/dev/null 2>&1 &";
        } else if ("setsid".equals(launcher)) {
            cmd = "setsid sh -c " + quoted + " >/dev/null 2>&1 &";
        } else {
            cmd = "sh -c " + quoted + " >/dev/null 2>&1 &";
        }
        ShellResult result = LocalAdb.exec(cmd, 8000);
        if (result.ok) {
            longRunningAdb = true;
            Log.i(TAG, "long-running ADB process started");
        }
        return result;
    }

    static synchronized void stopLongRunning() {
        if (longRunningRoot != null) {
            destroyProcess(longRunningRoot);
            longRunningRoot = null;
        }
        if (longRunningShizuku != null) {
            try {
                longRunningShizuku.destroy();
            } catch (Throwable ignored) {
            }
            longRunningShizuku = null;
        }
        if (longRunningAdb) {
            longRunningAdb = false;
            try {
                // startLongRunning is currently only used for the vscreen core.
                LocalAdb.exec("pkill -f "
                        + shellQuote("com.jiurongzhaozs.dsq.vscreen.Mai[n]"),
                        3000);
            } catch (Throwable ignored) {
            }
        }
    }

    private static void drainInBackground(final InputStream input, final String name) {
        Thread thread = new Thread(() -> {
            try (InputStream in = input) {
                byte[] buffer = new byte[4096];
                while (in.read(buffer) >= 0) {
                    // Drain so the child never blocks on a full pipe. The vscreen
                    // core writes its real log to /data/local/tmp/vscreen.log.
                }
            } catch (Throwable ignored) {
            }
        }, name);
        thread.setDaemon(true);
        thread.start();
    }

    private static boolean isRootId(ShellResult result) {
        return result != null && result.ok && result.stdout != null
                && result.stdout.contains("uid=0");
    }

    private static ShellResult runRootWithStyle(String su, int style,
            String command, int timeoutMs) {
        Process process = null;
        try {
            ProcessBuilder builder;
            if (style == 1) {
                builder = new ProcessBuilder(su, "0", "sh", "-c", command);
            } else {
                builder = new ProcessBuilder(su, "-c", command);
            }
            process = builder.start();
            final InputStream stdout = process.getInputStream();
            final InputStream stderr = process.getErrorStream();
            final String[] out = new String[1];
            final String[] err = new String[1];
            Thread outThread = new Thread(() -> out[0] = readStream(stdout, 512 * 1024));
            Thread errThread = new Thread(() -> err[0] = readStream(stderr, 128 * 1024));
            outThread.start();
            errThread.start();
            boolean finished = process.waitFor(timeoutMs, TimeUnit.MILLISECONDS);
            if (!finished) {
                destroyProcess(process);
            }
            joinQuietly(outThread, 800);
            joinQuietly(errThread, 800);
            String stdoutText = truncate(out[0], MAX_OUT);
            String stderrText = truncate(err[0], MAX_ERR);
            if (!finished) {
                return new ShellResult(false, -1, stdoutText, stderrText,
                        "命令超时（" + timeoutMs + "ms）被终止");
            }
            int code = process.exitValue();
            return new ShellResult(code == 0, code, stdoutText, stderrText, null);
        } catch (Throwable t) {
            if (process != null) {
                destroyProcess(process);
            }
            return new ShellResult(false, -1, "", "", "执行失败：" + t.getMessage());
        }
    }

    private static ShellResult runShizuku(String command, int timeoutMs) {
        IRemoteProcess remote = null;
        try {
            IBinder binder = Shizuku.getBinder();
            if (binder == null) {
                return new ShellResult(false, -1, "", "", "Shizuku 服务未连接");
            }
            IShizukuService service = IShizukuService.Stub.asInterface(binder);
            if (service == null) {
                return new ShellResult(false, -1, "", "", "Shizuku 服务不可用");
            }
            remote = service.newProcess(
                    new String[]{"/system/bin/sh", "-c", command}, null, null);
            if (remote == null) {
                return new ShellResult(false, -1, "", "", "Shizuku newProcess 返回空");
            }
            final IRemoteProcess process = remote;
            final String[] out = new String[1];
            final String[] err = new String[1];
            final InputStream stdout = new ParcelFileDescriptor.AutoCloseInputStream(
                    process.getInputStream());
            final InputStream stderr = new ParcelFileDescriptor.AutoCloseInputStream(
                    process.getErrorStream());
            Thread outThread = new Thread(() -> out[0] = readStream(stdout, 512 * 1024));
            Thread errThread = new Thread(() -> err[0] = readStream(stderr, 128 * 1024));
            outThread.start();
            errThread.start();
            long deadline = System.currentTimeMillis() + timeoutMs;
            boolean finished = false;
            while (System.currentTimeMillis() < deadline) {
                if (!process.alive()) {
                    finished = true;
                    break;
                }
                Thread.sleep(50L);
            }
            if (!finished) {
                try {
                    process.destroy();
                } catch (Throwable ignored) {
                }
            }
            joinQuietly(outThread, 800);
            joinQuietly(errThread, 800);
            String stdoutText = truncate(out[0], MAX_OUT);
            String stderrText = truncate(err[0], MAX_ERR);
            if (!finished) {
                return new ShellResult(false, -1, stdoutText, stderrText,
                        "命令超时（" + timeoutMs + "ms）被终止");
            }
            int code = -1;
            try {
                code = process.exitValue();
            } catch (Throwable ignored) {
            }
            return new ShellResult(code == 0, code, stdoutText, stderrText, null);
        } catch (Throwable t) {
            if (remote != null) {
                try {
                    remote.destroy();
                } catch (Throwable ignored) {
                }
            }
            return new ShellResult(false, -1, "", "", "Shizuku 执行失败：" + t.getMessage());
        }
    }

    private static String readStream(InputStream input, int cap) {
        if (input == null) {
            return "";
        }
        ByteArrayOutputStream buffer = new ByteArrayOutputStream();
        byte[] chunk = new byte[8192];
        try {
            int read;
            while ((read = input.read(chunk)) > 0) {
                if (buffer.size() < cap) {
                    int keep = Math.min(read, cap - buffer.size());
                    buffer.write(chunk, 0, keep);
                }
            }
        } catch (Throwable ignored) {
        } finally {
            try {
                input.close();
            } catch (Throwable ignored) {
            }
        }
        // ByteArrayOutputStream.toString(Charset) is Java 10+ and throws
        // NoSuchMethodError on Android 10 (API 29) — use the byte[] constructor.
        return new String(buffer.toByteArray(), StandardCharsets.UTF_8);
    }

    private static String truncate(String text, int max) {
        if (text == null) {
            return "";
        }
        String trimmed = text.trim();
        return trimmed.length() <= max ? trimmed : trimmed.substring(0, max) + "\n…(已截断)";
    }

    private static void destroyProcess(Process process) {
        try {
            process.destroy();
            if (process.isAlive()) {
                process.destroyForcibly();
            }
        } catch (Throwable ignored) {
        }
    }

    private static void joinQuietly(Thread thread, long millis) {
        if (thread == null) {
            return;
        }
        try {
            thread.join(millis);
        } catch (InterruptedException e) {
            Thread.currentThread().interrupt();
        }
    }

    private static void acceptLoop(ServerSocket socket) {
        while (running) {
            try {
                final Socket client = socket.accept();
                Thread worker = new Thread(() -> handle(client), "dsq-shell-conn");
                worker.start();
            } catch (Throwable t) {
                if (running) {
                    Log.w(TAG, "shell bridge accept failed", t);
                }
            }
        }
    }

    private static void handle(Socket socket) {
        try (Socket client = socket) {
            client.setSoTimeout(15000);
            InputStream input = client.getInputStream();
            OutputStream output = client.getOutputStream();
            String head = readHead(input);
            if (head == null || head.isEmpty()) {
                return;
            }
            String[] lines = head.split("\r\n");
            String[] requestLine = lines[0].split(" ");
            if (requestLine.length < 2) {
                sendJson(output, 400, "{\"ok\":false,\"error\":\"bad request\"}");
                return;
            }
            String method = requestLine[0];
            String rawPath = requestLine[1];
            String path = rawPath;
            int query = rawPath.indexOf('?');
            if (query >= 0) {
                path = rawPath.substring(0, query);
            }
            Map<String, String> headers = new HashMap<>();
            for (int i = 1; i < lines.length; i++) {
                int colon = lines[i].indexOf(':');
                if (colon > 0) {
                    headers.put(lines[i].substring(0, colon).trim().toLowerCase(Locale.US),
                            lines[i].substring(colon + 1).trim());
                }
            }
            int contentLength = 0;
            try {
                contentLength = Integer.parseInt(headers.getOrDefault("content-length", "0"));
            } catch (Throwable ignored) {
            }
            if (contentLength < 0 || contentLength > MAX_BODY) {
                sendJson(output, 413, "{\"ok\":false,\"error\":\"body too large\"}");
                return;
            }
            byte[] bodyBytes = readFully(input, contentLength);
            String body = new String(bodyBytes, StandardCharsets.UTF_8);
            String expected = appContext == null ? "" : LocalAuth.token(appContext);
            String headerToken = headers.get("x-dsh-token");
            String rawHead = "X-DSH-Token: " + (headerToken == null ? "" : headerToken) + "\r\n";
            JSONObject bodyJson = null;
            try {
                if (!body.trim().isEmpty()) {
                    bodyJson = new JSONObject(body);
                }
            } catch (Throwable ignored) {
            }
            String bodyToken = bodyJson == null ? "" : bodyJson.optString("token", "");
            boolean authed = LocalAuth.ok(expected, rawHead, rawPath)
                    || (expected.length() >= 16 && expected.equals(bodyToken));
            if (!authed) {
                sendJson(output, 200, LocalAuth.denied());
                return;
            }
            if ("/shell".equals(path)) {
                handleShell(method, bodyJson, output);
                return;
            }
            if ("/overlay".equals(path)) {
                sendJson(output, 200, handleOverlay(rawPath, bodyJson).toString());
                return;
            }
            if ("/clipboard".equals(path)) {
                sendJson(output, 200, handleClipboard(bodyJson).toString());
                return;
            }
            if ("/usage".equals(path)) {
                sendJson(output, 200, handleUsage(rawPath).toString());
                return;
            }
            if ("/notify".equals(path)) {
                sendJson(output, 200, handleNotify(bodyJson).toString());
                return;
            }
            if ("/setting".equals(path)) {
                sendJson(output, 200, handleSetting(bodyJson).toString());
                return;
            }
            sendJson(output, 200,
                    "{\"ok\":false,\"error\":\"App 本地服务暂未实现该接口: " + escape(path) + "\"}");
        } catch (Throwable t) {
            Log.w(TAG, "shell bridge request failed", t);
        }
    }

    private static void handleShell(String method, JSONObject bodyJson, OutputStream output)
            throws Exception {
        if (!"POST".equalsIgnoreCase(method) || bodyJson == null) {
            sendJson(output, 400, "{\"ok\":false,\"error\":\"POST JSON /shell required\"}");
            return;
        }
        String command = bodyJson.optString("command", "");
        int timeout = bodyJson.optInt("timeout_ms",
                bodyJson.optInt("timeoutMs", 30000));
        // The AI is driving the phone: keep DSQ out of PiP and out of the way.
        MainActivity.noteAutomation();
        ShellResult result = runCommand(command, timeout);
        JSONObject response = new JSONObject();
        response.put("ok", result.ok);
        response.put("exit_code", result.exitCode);
        response.put("stdout", result.stdout);
        response.put("stderr", result.stderr);
        if (result.error != null) {
            response.put("error", result.error);
        }
        Log.i(TAG, "shell cmd len=" + command.length()
                + " ok=" + result.ok + " exit=" + result.exitCode);
        sendJson(output, 200, response.toString());
    }

    private static JSONObject handleOverlay(String rawPath, JSONObject bodyJson) {
        // Custom floating window has been removed; PiP is system-managed.
        return errorJson("自定义悬浮窗已移除；画中画由系统默认自动管理");
    }

    private static JSONObject handleClipboard(JSONObject bodyJson) {
        JSONObject response = new JSONObject();
        Context context = appContext;
        if (context == null) {
            return errorJson("App 上下文不可用");
        }
        try {
            String action = bodyJson == null ? "read" : bodyJson.optString("action", "read");
            ClipboardManager manager = (ClipboardManager) context.getSystemService(
                    Context.CLIPBOARD_SERVICE);
            if (manager == null) {
                return errorJson("剪贴板服务不可用");
            }
            if ("write".equalsIgnoreCase(action)) {
                String content = bodyJson == null ? "" : bodyJson.optString("content", "");
                manager.setPrimaryClip(ClipData.newPlainText("DSQ", content));
                response.put("ok", true);
                response.put("action", "write");
                return response;
            }
            ClipData clip = manager.getPrimaryClip();
            String content = "";
            if (clip != null && clip.getItemCount() > 0) {
                CharSequence text = clip.getItemAt(0).coerceToText(context);
                content = text == null ? "" : text.toString();
            }
            response.put("ok", true);
            response.put("action", "read");
            response.put("content", content);
            response.put("text", content);
            return response;
        } catch (Throwable t) {
            return errorJson("剪贴板操作失败: " + t.getMessage());
        }
    }

    private static JSONObject handleUsage(String rawPath) {
        JSONObject response = new JSONObject();
        Context context = appContext;
        if (context == null) {
            return errorJson("App 上下文不可用");
        }
        try {
            int days = parseQueryInt(rawPath, "days", 1);
            days = Math.max(1, Math.min(30, days));
            AppOpsManager ops = (AppOpsManager) context.getSystemService(Context.APP_OPS_SERVICE);
            if (ops != null) {
                int mode = ops.checkOpNoThrow(AppOpsManager.OPSTR_GET_USAGE_STATS,
                        android.os.Process.myUid(), context.getPackageName());
                if (mode != AppOpsManager.MODE_ALLOWED) {
                    return errorJson("未授予“使用情况访问”权限：系统设置 → 应用 → 特殊权限 → 使用情况访问 → 允许 DSQ");
                }
            }
            UsageStatsManager manager = (UsageStatsManager) context.getSystemService(
                    Context.USAGE_STATS_SERVICE);
            if (manager == null) {
                return errorJson("UsageStatsManager 不可用");
            }
            long end = System.currentTimeMillis();
            long start = end - days * 24L * 3600L * 1000L;
            List<UsageStats> stats = manager.queryUsageStats(
                    UsageStatsManager.INTERVAL_DAILY, start, end);
            Map<String, Long> totals = new HashMap<>();
            if (stats != null) {
                for (int i = 0; i < stats.size(); i++) {
                    UsageStats stat = stats.get(i);
                    if (stat == null || stat.getPackageName() == null) {
                        continue;
                    }
                    long ms = stat.getTotalTimeInForeground();
                    if (ms > 0) {
                        totals.put(stat.getPackageName(),
                                totals.getOrDefault(stat.getPackageName(), 0L) + ms);
                    }
                }
            }
            PackageManager packageManager = context.getPackageManager();
            List<Map.Entry<String, Long>> entries = new ArrayList<>(totals.entrySet());
            Collections.sort(entries, new Comparator<Map.Entry<String, Long>>() {
                @Override
                public int compare(Map.Entry<String, Long> a, Map.Entry<String, Long> b) {
                    return Long.compare(b.getValue(), a.getValue());
                }
            });
            org.json.JSONArray apps = new org.json.JSONArray();
            for (int i = 0; i < entries.size() && i < 80; i++) {
                String pkg = entries.get(i).getKey();
                long ms = entries.get(i).getValue();
                String label = pkg;
                try {
                    label = String.valueOf(packageManager.getApplicationLabel(
                            packageManager.getApplicationInfo(pkg, 0)));
                } catch (Throwable ignored) {
                }
                JSONObject item = new JSONObject();
                item.put("pkg", pkg);
                item.put("name", label);
                item.put("ms", ms);
                item.put("min", Math.round(ms / 60000.0));
                apps.put(item);
            }
            response.put("ok", true);
            response.put("days", days);
            response.put("count", apps.length());
            response.put("apps", apps);
            return response;
        } catch (Throwable t) {
            return errorJson("读取使用统计失败: " + t.getMessage());
        }
    }

    private static JSONObject handleNotify(JSONObject bodyJson) {
        JSONObject response = new JSONObject();
        Context context = appContext;
        if (context == null) {
            return errorJson("App 上下文不可用");
        }
        try {
            String title = bodyJson == null ? "" : bodyJson.optString("title", "");
            String text = bodyJson == null ? "" : bodyJson.optString("text", "");
            if (title.isEmpty() && text.isEmpty()) {
                return errorJson("title 和 text 不能同时为空");
            }
            NotificationManager manager = (NotificationManager) context.getSystemService(
                    Context.NOTIFICATION_SERVICE);
            if (manager == null) {
                return errorJson("通知服务不可用");
            }
            if (!manager.areNotificationsEnabled()) {
                return errorJson("通知权限未开启，请允许 DSQ 发送通知");
            }
            String channelId = "dsq_tools";
            if (android.os.Build.VERSION.SDK_INT >= 26) {
                NotificationChannel channel = new NotificationChannel(
                        channelId, "DSQ 工具通知", NotificationManager.IMPORTANCE_DEFAULT);
                channel.setDescription("AI 通过工具发送的通知");
                manager.createNotificationChannel(channel);
            }
            Notification.Builder builder = new Notification.Builder(context, channelId)
                    .setSmallIcon(android.R.drawable.stat_notify_chat)
                    .setContentTitle(title)
                    .setContentText(text)
                    .setAutoCancel(true);
            manager.notify(9101, builder.build());
            response.put("ok", true);
            response.put("posted", true);
            return response;
        } catch (Throwable t) {
            return errorJson("发送通知失败: " + t.getMessage());
        }
    }

    private static JSONObject handleSetting(JSONObject bodyJson) {
        JSONObject response = new JSONObject();
        Context context = appContext;
        if (context == null) {
            return errorJson("App 上下文不可用");
        }
        try {
            String key = bodyJson == null ? "" : bodyJson.optString("key", "");
            String value = bodyJson == null ? "" : bodyJson.optString("value", "");
            if (key.isEmpty()) {
                return errorJson("缺少 key");
            }
            if (key.startsWith("volume_")) {
                AudioManager audio = (AudioManager) context.getSystemService(Context.AUDIO_SERVICE);
                if (audio == null) {
                    return errorJson("AudioManager 不可用");
                }
                int stream;
                String streamName;
                switch (key) {
                    case "volume_music":
                        stream = AudioManager.STREAM_MUSIC;
                        streamName = "music";
                        break;
                    case "volume_ring":
                        stream = AudioManager.STREAM_RING;
                        streamName = "ring";
                        break;
                    case "volume_alarm":
                        stream = AudioManager.STREAM_ALARM;
                        streamName = "alarm";
                        break;
                    case "volume_notification":
                        stream = AudioManager.STREAM_NOTIFICATION;
                        streamName = "notification";
                        break;
                    case "volume_call":
                        stream = AudioManager.STREAM_VOICE_CALL;
                        streamName = "call";
                        break;
                    default:
                        return errorJson("不支持的音量 key: " + key);
                }
                int level;
                try {
                    level = Integer.parseInt(value.trim());
                } catch (Throwable t) {
                    return errorJson("音量需要 0-15 的数字");
                }
                int max = audio.getStreamMaxVolume(stream);
                level = Math.max(0, Math.min(max, level));
                audio.setStreamVolume(stream, level, 0);
                response.put("ok", true);
                response.put("stream", streamName);
                response.put("level", level);
                response.put("max", max);
                return response;
            }
            if (!Settings.System.canWrite(context)) {
                return errorJson("未授予“修改系统设置”权限：系统设置 → 应用 → 特殊权限 → 修改系统设置 → 允许 DSQ");
            }
            boolean written = Settings.System.putString(context.getContentResolver(), key, value);
            response.put("ok", written);
            if (!written) {
                response.put("error", "写入 System 设置失败");
            }
            return response;
        } catch (Throwable t) {
            return errorJson("写入设置失败: " + t.getMessage());
        }
    }

    private static JSONObject errorJson(String message) {
        JSONObject response = new JSONObject();
        try {
            response.put("ok", false);
            response.put("error", message == null ? "" : message);
        } catch (Throwable ignored) {
        }
        return response;
    }

    private static String queryParam(String rawPath, String key) {
        int query = rawPath == null ? -1 : rawPath.indexOf('?');
        if (query < 0) {
            return "";
        }
        String[] pairs = rawPath.substring(query + 1).split("&");
        for (int i = 0; i < pairs.length; i++) {
            int eq = pairs[i].indexOf('=');
            if (eq > 0 && pairs[i].substring(0, eq).equals(key)) {
                return pairs[i].substring(eq + 1);
            }
        }
        return "";
    }

    private static int parseQueryInt(String rawPath, String key, int defaultValue) {
        try {
            return Integer.parseInt(queryParam(rawPath, key));
        } catch (Throwable t) {
            return defaultValue;
        }
    }

    private static String readHead(InputStream input) throws Exception {
        ByteArrayOutputStream buffer = new ByteArrayOutputStream();
        int matched = 0;
        byte[] marker = {'\r', '\n', '\r', '\n'};
        while (buffer.size() < 32768) {
            int value = input.read();
            if (value < 0) {
                break;
            }
            buffer.write(value);
            if (value == marker[matched]) {
                matched++;
                if (matched == marker.length) {
                    break;
                }
            } else {
                matched = value == '\r' ? 1 : 0;
            }
            if (value == -1) {
                break;
            }
        }
        return new String(buffer.toByteArray(), StandardCharsets.ISO_8859_1);
    }

    private static byte[] readFully(InputStream input, int length) throws Exception {
        byte[] data = new byte[length];
        int offset = 0;
        while (offset < length) {
            int read = input.read(data, offset, length - offset);
            if (read < 0) {
                break;
            }
            offset += read;
        }
        if (offset == length) {
            return data;
        }
        byte[] shorter = new byte[offset];
        System.arraycopy(data, 0, shorter, 0, offset);
        return shorter;
    }

    private static void sendJson(OutputStream output, int status, String body) {
        try {
            byte[] bytes = body.getBytes(StandardCharsets.UTF_8);
            String head = "HTTP/1.1 " + status + " "
                    + (status == 200 ? "OK" : "Error") + "\r\n"
                    + "Content-Type: application/json; charset=utf-8\r\n"
                    + "Content-Length: " + bytes.length + "\r\n"
                    + "Connection: close\r\n\r\n";
            output.write(head.getBytes(StandardCharsets.ISO_8859_1));
            output.write(bytes);
            output.flush();
        } catch (Throwable ignored) {
        }
    }

    private static String escape(String value) {
        return value == null ? "" : value.replace("\\", "\\\\").replace("\"", "\\\"");
    }

    static final class ShellResult {
        final boolean ok;
        final int exitCode;
        final String stdout;
        final String stderr;
        final String error;

        ShellResult(boolean ok, int exitCode, String stdout, String stderr, String error) {
            this.ok = ok;
            this.exitCode = exitCode;
            this.stdout = stdout == null ? "" : stdout;
            this.stderr = stderr == null ? "" : stderr;
            this.error = error;
        }
    }
}
