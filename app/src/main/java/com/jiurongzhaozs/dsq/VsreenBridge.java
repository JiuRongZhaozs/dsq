package com.jiurongzhaozs.dsq;

import android.content.Context;
import android.content.res.AssetManager;
import android.util.Base64;
import android.util.Log;

import org.json.JSONObject;

import java.io.ByteArrayOutputStream;
import java.io.File;
import java.io.FileOutputStream;
import java.io.InputStream;
import java.io.OutputStream;
import java.net.HttpURLConnection;
import java.net.InetAddress;
import java.net.InetSocketAddress;
import java.net.ServerSocket;
import java.net.Socket;
import java.net.URL;
import java.nio.charset.StandardCharsets;
import java.util.HashMap;
import java.util.Locale;
import java.util.Map;

/**
 * App-side HTTP bridge for the privileged vscreen helper. Plugins talk to
 * 127.0.0.1:8999; this bridge validates the local token, starts the shell-side
 * app_process helper when needed (root, Shizuku, or an already-connected
 * wireless-debugging adb server), and proxies to its 8998 HTTP server.
 * Screenshots are fetched as base64 and rewritten into the app's external files
 * directory, which is bind-mounted into the Ubuntu guest at the same path so
 * plugins can read the returned path.
 */
final class VsreenBridge {
    static final int PORT = 8999;
    static final int CORE_PORT = 8998;
    private static final String TAG = "VsreenBridge";
    private static final String CORE_BUILD = "vs120-dsq1";
    private static final String JAR_PATH = "/data/local/tmp/vscreen_shizuku.jar";
    private static final String CORE_DIR = "/data/local/tmp/vscreen-captures";
    private static final String LOG_PATH = "/data/local/tmp/vscreen.log";

    private static volatile boolean running;
    private static volatile ServerSocket serverSocket;
    private static volatile Context appContext;
    private static volatile Thread heartbeatThread;
    /** Whether a virtual display currently exists (closed cores may exit). */
    private static volatile boolean coreHasDisplay;
    /** Keep the core alive: it exits itself after 60s without requests. */
    private static final long CORE_HEARTBEAT_MS = 20000L;

    private VsreenBridge() {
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
            coreHasDisplay = false;
            Thread thread = new Thread(() -> acceptLoop(socket), "dsq-vscreen-bridge");
            thread.start();
            startHeartbeat();
            Log.i(TAG, "vscreen bridge listening on 127.0.0.1:" + PORT);
        } catch (Throwable t) {
            running = false;
            Log.w(TAG, "vscreen bridge bind failed", t);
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
        Thread heartbeat = heartbeatThread;
        heartbeatThread = null;
        if (heartbeat != null) {
            heartbeat.interrupt();
        }
    }

    private static void startHeartbeat() {
        if (heartbeatThread != null) {
            return;
        }
        Thread thread = new Thread(() -> {
            while (running) {
                try {
                    // Only keep the core alive while a virtual display exists.
                    // After close (or a bare status probe) it should be allowed
                    // to hit its own 60s idle timeout instead of living forever.
                    if (coreHasDisplay) {
                        coreAlive();
                    }
                    Thread.sleep(CORE_HEARTBEAT_MS);
                } catch (InterruptedException e) {
                    Thread.currentThread().interrupt();
                    break;
                } catch (Throwable t) {
                    try {
                        Thread.sleep(CORE_HEARTBEAT_MS);
                    } catch (InterruptedException e) {
                        Thread.currentThread().interrupt();
                        break;
                    }
                }
            }
        }, "dsq-vscreen-heartbeat");
        thread.setDaemon(true);
        heartbeatThread = thread;
        thread.start();
    }

    private static String token() {
        return appContext == null ? "" : LocalAuth.token(appContext);
    }

    private static void acceptLoop(ServerSocket socket) {
        while (running) {
            try {
                Socket client = socket.accept();
                Thread worker = new Thread(() -> handle(client), "dsq-vscreen-conn");
                worker.start();
            } catch (Throwable t) {
                if (running) {
                    Log.w(TAG, "accept failed", t);
                }
            }
        }
    }

    private static void handle(Socket socket) {
        try (Socket client = socket) {
            client.setSoTimeout(20000);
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
            if (contentLength > 0 && contentLength < 65536) {
                byte[] ignored = new byte[contentLength];
                int offset = 0;
                while (offset < contentLength) {
                    int read = input.read(ignored, offset, contentLength - offset);
                    if (read < 0) break;
                    offset += read;
                }
            }
            String expected = token();
            String headerToken = headers.get("x-dsh-token");
            String rawHead = "X-DSH-Token: " + (headerToken == null ? "" : headerToken) + "\r\n";
            String queryToken = query >= 0 ? queryParam(rawPath.substring(query + 1), "token") : "";
            boolean authed = expected.length() >= 16
                    && (expected.equals(headerToken) || expected.equals(queryToken)
                    || LocalAuth.ok(expected, rawHead, rawPath));
            if (!authed) {
                sendJson(output, 200, LocalAuth.denied());
                return;
            }
            if (!path.startsWith("/vscreen/")) {
                sendJson(output, 404, "{\"ok\":false,\"error\":\"unknown endpoint\"}");
                return;
            }
            if (!coreAlive()) {
                String error = ensureCore();
                if (error != null) {
                    JSONObject response = new JSONObject();
                    response.put("ok", false);
                    response.put("error", error);
                    sendJson(output, 200, response.toString());
                    return;
                }
            }
            String body;
            try {
                body = proxy(rawPath);
            } catch (Throwable t) {
                body = "{\"ok\":false,\"error\":\"虚拟屏桥转发失败: "
                        + escape(t.getMessage()) + "\"}";
            }
            if ("/vscreen/create".equals(path) || "/vscreen/close".equals(path)
                    || "/vscreen/status".equals(path)) {
                try {
                    JSONObject result = new JSONObject(body);
                    if (result.optBoolean("ok", false)) {
                        if ("/vscreen/create".equals(path)) {
                            coreHasDisplay = true;
                            VsreenPreview.start(appContext);
                        } else if ("/vscreen/close".equals(path)) {
                            coreHasDisplay = false;
                            VsreenPreview.stop();
                        } else {
                            coreHasDisplay = result.optInt("displayId", -1) >= 0;
                        }
                    }
                } catch (Throwable ignored) {
                }
            }
            sendJson(output, 200, body);
        } catch (Throwable t) {
            Log.w(TAG, "vscreen request failed", t);
        }
    }

    private static String proxy(String rawPath) throws Exception {
        String target = rawPath;
        boolean see = target.startsWith("/vscreen/see");
        if (see) {
            target += (target.contains("?") ? "&" : "?") + "b64=1";
        }
        URL url = new URL("http://127.0.0.1:" + CORE_PORT + target);
        HttpURLConnection connection = (HttpURLConnection) url.openConnection();
        connection.setConnectTimeout(3000);
        connection.setReadTimeout(15000);
        connection.setRequestMethod("GET");
        connection.setRequestProperty("X-DSH-Token", token());
        int code = connection.getResponseCode();
        InputStream stream = code >= 400
                ? connection.getErrorStream() : connection.getInputStream();
        String body = readAll(stream);
        connection.disconnect();
        if (see && code == 200 && body.contains("imageB64")) {
            return saveSeeImage(body);
        }
        return body;
    }

    private static String saveSeeImage(String body) {
        try {
            JSONObject json = new JSONObject(body);
            String encoded = json.optString("imageB64", "");
            if (encoded.isEmpty()) {
                return body;
            }
            byte[] image = Base64.decode(encoded, Base64.DEFAULT);
            File dir = new File(appContext.getExternalFilesDir(null), "vscreen");
            if (!dir.exists() && !dir.mkdirs()) {
                return "{\"ok\":false,\"error\":\"无法创建虚拟屏截图目录\"}";
            }
            File out = new File(dir, "see-" + System.currentTimeMillis() + ".png");
            try (FileOutputStream fos = new FileOutputStream(out)) {
                fos.write(image);
                fos.flush();
            }
            json.put("path", out.getAbsolutePath());
            json.remove("imageB64");
            return json.toString();
        } catch (Throwable t) {
            Log.w(TAG, "save vscreen screenshot failed", t);
            return "{\"ok\":false,\"error\":\"保存虚拟屏截图失败: "
                    + escape(t.getMessage()) + "\"}";
        }
    }

    private static boolean coreAlive() {
        try {
            URL url = new URL("http://127.0.0.1:" + CORE_PORT + "/vscreen/ping");
            HttpURLConnection connection = (HttpURLConnection) url.openConnection();
            connection.setConnectTimeout(1200);
            connection.setReadTimeout(1500);
            connection.setRequestProperty("X-DSH-Token", token());
            int code = connection.getResponseCode();
            InputStream stream = code >= 400
                    ? connection.getErrorStream() : connection.getInputStream();
            String body = readAll(stream);
            connection.disconnect();
            if (code != 200) {
                return false;
            }
            JSONObject ping = new JSONObject(body);
            return ping.optBoolean("ok", false)
                    && CORE_BUILD.equals(ping.optString("build", ""));
        } catch (Throwable t) {
            return false;
        }
    }

    private static synchronized String ensureCore() {
        if (coreAlive()) {
            return null;
        }
        // 虚拟屏核心只在真正调用 /vscreen/* 时按需启动；这里不做 root/Shizuku 预检查，
        // 直接走 pushFile/startLongRunning 尝试（无特权通道时由启动命令返回具体错误）。
        try {
            byte[] jar = readAsset("vscreen_shizuku.jar");
            if (jar == null || jar.length == 0) {
                return "APK 内缺少 vscreen_shizuku.jar";
            }
            ShellBridge.ShellResult pushed = ShellBridge.pushFile(JAR_PATH, jar);
            if (!pushed.ok) {
                return "安装虚拟屏核心失败: "
                        + (pushed.error == null ? pushed.stderr : pushed.error);
            }
            // Run the core as shell (uid 2000), not root: createVirtualDisplay
            // checks that packageName ("com.android.shell" in FakeContext) matches
            // the calling uid; as uid 0 it throws "packageName must match the
            // calling uid". Shizuku also runs as shell, so both paths match.
            String core = "CLASSPATH=" + JAR_PATH
                    + " /system/bin/app_process /system/bin "
                    + "com.jiurongzhaozs.dsq.vscreen.Main --port " + CORE_PORT
                    + " --dir " + CORE_DIR + " --token " + token();
            // ShellBridge.startLongRunning runs this script as uid 2000 on every
            // channel, which createVirtualDisplay requires (FakeContext reports
            // package com.android.shell).
            String cmd = "echo \"--- core start $(date)\" >> " + LOG_PATH + " 2>&1; "
                    + "PID=$(ps -A -o PID,ARGS | grep 'com.jiurongzhaozs.dsq.vscreen.Mai[n]' "
                    + "| grep -v grep | awk '{print $1}'); "
                    + "if [ -n \"$PID\" ]; then kill -9 $PID 2>/dev/null; sleep 1; fi; "
                    + "mkdir -p " + CORE_DIR + "; chmod 777 " + CORE_DIR + " 2>/dev/null; "
                    + core + " >> " + LOG_PATH + " 2>&1";
            ShellBridge.ShellResult started = ShellBridge.startLongRunning(cmd);
            if (!started.ok) {
                Log.w(TAG, "core launch command failed: " + started.error
                        + " stderr=" + started.stderr);
            }
            for (int i = 0; i < 40; i++) {
                try {
                    Thread.sleep(250L);
                } catch (InterruptedException e) {
                    Thread.currentThread().interrupt();
                    break;
                }
                if (coreAlive()) {
                    Log.i(TAG, "vscreen core ready");
                    return null;
                }
            }
            String tail = "";
            try {
                ShellBridge.ShellResult log = ShellBridge.runCommand(
                        "tail -c 1500 " + LOG_PATH + " 2>/dev/null", 5000);
                tail = log.stdout;
            } catch (Throwable ignored) {
            }
            Log.w(TAG, "vscreen core start failed; log tail: " + tail);
            return "虚拟屏核心启动超时" + (tail.isEmpty() ? "" : "（日志：" + tail + "）");
        } catch (Throwable t) {
            Log.w(TAG, "ensureCore failed", t);
            return "虚拟屏核心启动失败: " + t.getMessage();
        }
    }

    private static byte[] readAsset(String name) {
        try {
            AssetManager assets = appContext.getAssets();
            try (InputStream input = assets.open(name)) {
                ByteArrayOutputStream out = new ByteArrayOutputStream();
                byte[] buffer = new byte[8192];
                int read;
                while ((read = input.read(buffer)) > 0) {
                    out.write(buffer, 0, read);
                }
                return out.toByteArray();
            }
        } catch (Throwable t) {
            Log.w(TAG, "read asset failed: " + name, t);
            return null;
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
        }
        return new String(buffer.toByteArray(), StandardCharsets.ISO_8859_1);
    }

    private static String readAll(InputStream input) {
        if (input == null) {
            return "";
        }
        ByteArrayOutputStream out = new ByteArrayOutputStream();
        byte[] buffer = new byte[8192];
        try {
            int read;
            while ((read = input.read(buffer)) > 0) {
                out.write(buffer, 0, read);
            }
        } catch (Throwable ignored) {
        } finally {
            try {
                input.close();
            } catch (Throwable ignored) {
            }
        }
        return new String(out.toByteArray(), StandardCharsets.UTF_8);
    }

    private static String queryParam(String query, String key) {
        if (query == null) {
            return "";
        }
        String[] pairs = query.split("&");
        for (int i = 0; i < pairs.length; i++) {
            int eq = pairs[i].indexOf('=');
            if (eq > 0 && pairs[i].substring(0, eq).equals(key)) {
                return pairs[i].substring(eq + 1);
            }
        }
        return "";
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
        return value == null ? "" : value.replace("\\", "\\\\").replace("\"", "\\\"")
                .replace("\n", " ").replace("\r", " ");
    }
}
