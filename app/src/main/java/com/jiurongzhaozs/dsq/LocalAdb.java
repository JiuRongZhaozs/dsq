package com.jiurongzhaozs.dsq;

import java.io.ByteArrayOutputStream;
import java.io.IOException;
import java.io.InputStream;
import java.io.OutputStream;
import java.net.ConnectException;
import java.net.InetSocketAddress;
import java.net.Socket;
import java.net.SocketTimeoutException;
import java.nio.charset.StandardCharsets;
import java.util.Locale;

/**
 * Minimal ADB host-protocol client.
 *
 * The DSH runtime runs inside proot; when the user starts wireless debugging
 * and runs `adb` from the guest, an adb server listens on 127.0.0.1:5037 and
 * owns a shell (uid 2000) connection to the phone. The App process shares the
 * network namespace, so it can borrow that connection as a third privileged
 * channel (after root and Shizuku) without pairing again.
 *
 * Only the pieces needed here are implemented:
 *  - host:devices + host:transport:&lt;serial&gt;
 *  - shell,v2,raw (stdout / stderr / exit code / stdin)
 *  - legacy shell,raw / shell fallback
 */
final class LocalAdb {
    static final int SERVER_PORT = 5037;
    private static final int CONNECT_TIMEOUT_MS = 700;
    private static final int HANDSHAKE_TIMEOUT_MS = 1500;
    private static final int MAX_OUT = 16000;
    private static final int MAX_ERR = 4000;
    private static final int MAX_FRAME = 1024 * 1024;
    private static final int MAX_STDIN_CHUNK = 64 * 1024;

    private LocalAdb() {
    }

    /** True when the local adb server has at least one authorized device. */
    static boolean available() {
        try {
            return resolveSerial() != null;
        } catch (Throwable t) {
            return false;
        }
    }

    /** True when a failed result only means the adb channel itself is absent. */
    static boolean channelUnavailable(ShellBridge.ShellResult result) {
        return result != null && result.error != null
                && result.error.startsWith("无线调试 ADB 不可用");
    }

    static ShellBridge.ShellResult exec(String command, int timeoutMs) {
        return exec(command, null, timeoutMs);
    }

    /**
     * Run {@code command} as uid 2000 through the local adb server. If
     * {@code stdin} is non-null it is sent to the command's stdin.
     */
    static ShellBridge.ShellResult exec(String command, byte[] stdin, int timeoutMs) {
        String cmd = command == null ? "" : command;
        if (cmd.isEmpty()) {
            return new ShellBridge.ShellResult(false, -1, "", "", "空命令");
        }
        int timeout = Math.max(1000, Math.min(120000,
                timeoutMs <= 0 ? 30000 : timeoutMs));
        String serial;
        try {
            serial = resolveSerial();
        } catch (Throwable t) {
            return new ShellBridge.ShellResult(false, -1, "", "", adbError(t));
        }
        if (serial == null) {
            return new ShellBridge.ShellResult(false, -1, "", "",
                    "无线调试 ADB 不可用：adb 服务器没有已授权设备"
                            + "（请打开无线调试，并在 DSQ 终端里 adb connect）");
        }
        String[] services = stdin == null
                ? new String[] {"shell,v2,raw:", "shell,raw:", "shell:"}
                : new String[] {"shell,v2,raw:"};
        Throwable last = null;
        for (String service : services) {
            Socket socket = null;
            try {
                socket = connect();
                socket.setSoTimeout(timeout + 2000);
                request(socket, "host:transport:" + serial);
                request(socket, service + cmd);
                if (service.startsWith("shell,v2")) {
                    return readV2(socket, stdin);
                }
                return readV1(socket);
            } catch (Throwable t) {
                last = t;
            } finally {
                closeQuietly(socket);
            }
        }
        return new ShellBridge.ShellResult(false, -1, "", "",
                "ADB 执行失败：" + (last == null ? "未知错误" : describe(last)));
    }

    /** Push a small file via shell stdin (avoids depending on the sync protocol). */
    static ShellBridge.ShellResult pushFile(String remotePath, byte[] data) {
        if (remotePath == null || remotePath.isEmpty() || data == null) {
            return new ShellBridge.ShellResult(false, -1, "", "", "无效的文件推送参数");
        }
        String quoted = quote(remotePath);
        String cmd = "cat > " + quoted + " && chmod 644 " + quoted;
        return exec(cmd, data, 30000);
    }

    private static String resolveSerial() throws IOException {
        Socket socket = null;
        try {
            socket = connect();
            request(socket, "host:devices");
            int len = readHexLength(socket.getInputStream());
            if (len < 0 || len > MAX_FRAME) {
                throw new IOException("ADB devices 响应长度异常: " + len);
            }
            byte[] payload = new byte[len];
            readFully(socket.getInputStream(), payload, 0, len);
            String text = new String(payload, StandardCharsets.UTF_8);
            String[] lines = text.split("\n");
            for (int i = 0; i < lines.length; i++) {
                String line = lines[i].trim();
                if (line.isEmpty()) {
                    continue;
                }
                String[] parts = line.split("\\s+");
                if (parts.length >= 2 && "device".equals(parts[1])) {
                    return parts[0];
                }
            }
            return null;
        } finally {
            closeQuietly(socket);
        }
    }

    private static Socket connect() throws IOException {
        Socket socket = new Socket();
        socket.connect(new InetSocketAddress("127.0.0.1", SERVER_PORT),
                CONNECT_TIMEOUT_MS);
        socket.setSoTimeout(HANDSHAKE_TIMEOUT_MS);
        socket.setTcpNoDelay(true);
        return socket;
    }

    private static void request(Socket socket, String service) throws IOException {
        byte[] payload = service.getBytes(StandardCharsets.UTF_8);
        OutputStream out = socket.getOutputStream();
        out.write(String.format(Locale.US, "%04x", payload.length)
                .getBytes(StandardCharsets.US_ASCII));
        out.write(payload);
        out.flush();
        readStatus(socket.getInputStream());
    }

    private static void readStatus(InputStream in) throws IOException {
        byte[] status = new byte[4];
        readFully(in, status, 0, 4);
        String text = new String(status, StandardCharsets.US_ASCII);
        if ("OKAY".equals(text)) {
            return;
        }
        if ("FAIL".equals(text)) {
            int len = readHexLength(in);
            byte[] msg = new byte[len];
            readFully(in, msg, 0, len);
            throw new IOException("ADB FAIL: "
                    + new String(msg, StandardCharsets.UTF_8));
        }
        throw new IOException("ADB 协议响应异常: " + text);
    }

    private static int readHexLength(InputStream in) throws IOException {
        byte[] buf = new byte[4];
        readFully(in, buf, 0, 4);
        try {
            return Integer.parseInt(new String(buf, StandardCharsets.US_ASCII), 16);
        } catch (NumberFormatException e) {
            throw new IOException("ADB 长度字段无效");
        }
    }

    private static ShellBridge.ShellResult readV2(Socket socket, byte[] stdin)
            throws IOException {
        OutputStream out = socket.getOutputStream();
        if (stdin != null && stdin.length > 0) {
            int off = 0;
            while (off < stdin.length) {
                int n = Math.min(MAX_STDIN_CHUNK, stdin.length - off);
                out.write(0);
                writeLe32(out, n);
                out.write(stdin, off, n);
                off += n;
            }
        }
        // Shell protocol v2: id 4 = close stdin. Always send it so commands
        // that read stdin do not hang waiting for more input.
        out.write(4);
        writeLe32(out, 0);
        out.flush();

        InputStream in = socket.getInputStream();
        ByteArrayOutputStream stdout = new ByteArrayOutputStream();
        ByteArrayOutputStream stderr = new ByteArrayOutputStream();
        int exitCode = -1;
        while (true) {
            int id = in.read();
            if (id < 0) {
                break;
            }
            byte[] header = new byte[4];
            readFully(in, header, 0, 4);
            int len = le32(header);
            if (len < 0 || len > MAX_FRAME) {
                throw new IOException("ADB shell 帧长度异常: " + len);
            }
            byte[] payload = new byte[len];
            readFully(in, payload, 0, len);
            if (id == 1) {
                appendCapped(stdout, payload, MAX_OUT);
            } else if (id == 2) {
                appendCapped(stderr, payload, MAX_ERR);
            } else if (id == 3) {
                exitCode = len > 0 ? (payload[0] & 0xff) : -1;
                break;
            }
            // ids 4/5 are close-stdin and window-size notifications.
        }
        boolean ok = exitCode == 0;
        String error = ok ? null
                : (exitCode < 0 ? "ADB shell 未返回退出码" : "退出码 " + exitCode);
        return new ShellBridge.ShellResult(ok, exitCode,
                new String(stdout.toByteArray(), StandardCharsets.UTF_8),
                new String(stderr.toByteArray(), StandardCharsets.UTF_8), error);
    }

    private static ShellBridge.ShellResult readV1(Socket socket) throws IOException {
        InputStream in = socket.getInputStream();
        ByteArrayOutputStream out = new ByteArrayOutputStream();
        while (true) {
            int len = readHexLength(in);
            if (len <= 0) {
                break;
            }
            byte[] payload = new byte[len];
            readFully(in, payload, 0, len);
            appendCapped(out, payload, MAX_OUT);
        }
        // Legacy protocol has no exit status. Treat EOF after a normal read as
        // success; the v2 path above is used whenever the device supports it.
        return new ShellBridge.ShellResult(true, 0,
                new String(out.toByteArray(), StandardCharsets.UTF_8), "", null);
    }

    private static void writeLe32(OutputStream out, int value) throws IOException {
        out.write(value & 0xff);
        out.write((value >>> 8) & 0xff);
        out.write((value >>> 16) & 0xff);
        out.write((value >>> 24) & 0xff);
    }

    private static int le32(byte[] b) {
        return (b[0] & 0xff) | ((b[1] & 0xff) << 8)
                | ((b[2] & 0xff) << 16) | ((b[3] & 0xff) << 24);
    }

    private static void appendCapped(ByteArrayOutputStream out, byte[] data,
            int cap) {
        int room = cap - out.size();
        if (room > 0) {
            out.write(data, 0, Math.min(room, data.length));
        }
    }

    private static void readFully(InputStream in, byte[] buf, int off, int len)
            throws IOException {
        int read = 0;
        while (read < len) {
            int n = in.read(buf, off + read, len - read);
            if (n < 0) {
                throw new IOException("ADB 连接被关闭");
            }
            read += n;
        }
    }

    private static String quote(String value) {
        return "'" + String.valueOf(value).replace("'", "'\\''") + "'";
    }

    private static String describe(Throwable t) {
        if (t == null) {
            return "未知错误";
        }
        String message = t.getMessage();
        if (message == null || message.isEmpty()) {
            message = t.getClass().getSimpleName();
        }
        return message;
    }

    private static String adbError(Throwable t) {
        String detail = describe(t);
        if (t instanceof ConnectException
                || detail.contains("Connection refused")) {
            return "无线调试 ADB 不可用：本地 adb 服务器未运行"
                    + "（在 DSQ 终端执行 adb start-server 并连接设备）";
        }
        if (t instanceof SocketTimeoutException
                || detail.contains("timed out")) {
            return "无线调试 ADB 不可用：连接本地 adb 服务器超时";
        }
        return "无线调试 ADB 不可用：" + detail;
    }

    private static void closeQuietly(Socket socket) {
        if (socket != null) {
            try {
                socket.close();
            } catch (Throwable ignored) {
            }
        }
    }
}
