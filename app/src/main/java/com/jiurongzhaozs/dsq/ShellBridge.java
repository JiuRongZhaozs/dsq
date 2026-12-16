package com.jiurongzhaozs.dsq;

import android.content.Context;
import android.content.pm.PackageManager;
import android.os.IBinder;
import android.os.ParcelFileDescriptor;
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
import java.util.HashMap;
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
        if (isShizukuBinderAlive()) {
            return new ShellResult(false, -1, "", "",
                    "Shizuku 已连接但尚未授权：请在通知栏“工具”中授权 Shizuku");
        }
        return new ShellResult(false, -1, "", "",
                "需要 root 或 Shizuku 授权（当前都不可用）");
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
        if (rootAvailable) {
            String su = findSu();
            if (su != null) {
                return pushRoot(su, rootStyle, script, data);
            }
        }
        if (isShizukuGranted()) {
            return pushShizuku(script, data);
        }
        if (isShizukuBinderAlive()) {
            return new ShellResult(false, -1, "", "",
                    "Shizuku 已连接但尚未授权：请在通知栏“工具”中授权 Shizuku");
        }
        return new ShellResult(false, -1, "", "",
                "需要 root 或 Shizuku 授权（当前都不可用）");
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

    private static String findSu() {
        String[] candidates = {
                "/system/xbin/su", "/system/bin/su", "/su/bin/su", "/sbin/su"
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
        return buffer.toString(StandardCharsets.UTF_8);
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
            if (!"/shell".equals(path)) {
                sendJson(output, 200,
                        "{\"ok\":false,\"error\":\"App 本地服务暂未实现该接口: " + escape(path) + "\"}");
                return;
            }
            if (!"POST".equalsIgnoreCase(method) || bodyJson == null) {
                sendJson(output, 400, "{\"ok\":false,\"error\":\"POST JSON /shell required\"}");
                return;
            }
            String command = bodyJson.optString("command", "");
            int timeout = bodyJson.optInt("timeout_ms",
                    bodyJson.optInt("timeoutMs", 30000));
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
        } catch (Throwable t) {
            Log.w(TAG, "shell bridge request failed", t);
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
