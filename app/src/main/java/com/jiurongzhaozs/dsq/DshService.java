package com.jiurongzhaozs.dsq;

import android.annotation.SuppressLint;
import android.app.Notification;
import android.app.NotificationChannel;
import android.app.NotificationManager;
import android.app.PendingIntent;
import android.app.Service;
import android.content.Intent;
import android.net.ConnectivityManager;
import android.net.LinkProperties;
import android.net.Network;
import android.os.IBinder;
import android.os.PowerManager;
import android.system.Os;
import android.util.Log;

import java.io.BufferedReader;
import java.io.File;
import java.io.FileOutputStream;
import java.io.IOException;
import java.io.InputStream;
import java.io.InputStreamReader;
import java.net.InetAddress;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.util.ArrayList;
import java.util.LinkedHashSet;
import java.util.List;
import java.util.Map;
import java.util.Set;
import java.util.regex.Matcher;
import java.util.regex.Pattern;

/**
 * Keeps the official DeepSeek Harness web server running inside an unprivileged
 * proot Linux rootfs. No official source or UI is modified; the rootfs contains
 * the official Linux arm64 runtime executable unchanged.
 */
public final class DshService extends Service {
    public static final String ACTION_START = "com.jiurongzhaozs.dsq.action.START";
    public static final String ACTION_STOP = "com.jiurongzhaozs.dsq.action.STOP";

    private static final String TAG = "DshService";
    private static final String CHANNEL_ID = "dsh_runtime";
    private static final int NOTIFICATION_ID = 1001;
    private static final String RUNTIME_EXE =
            "deepseek-harness-sdk-runtime-linux-arm64";
    private static final int LOG_LIMIT = 12000;
    private static final Pattern WEB_URL =
            Pattern.compile("dsh web:\\s+(https?://\\S+)");
    private static final Pattern TOKEN_PATTERN =
            Pattern.compile("token=[A-Za-z0-9._~%-]+");
    private static final Pattern ANSI_PATTERN =
            Pattern.compile("\\x1b\\[[0-9;?]*[ -/]*[@-~]");

    private final Object logLock = new Object();
    private final StringBuilder log = new StringBuilder();
    private volatile Process process;
    private volatile boolean stopping;
    private volatile Thread worker;
    private volatile boolean journalClosed;
    private NotificationManager notificationManager;
    private PowerManager.WakeLock wakeLock;

    @Override
    public void onCreate() {
        super.onCreate();
        notificationManager = (NotificationManager) getSystemService(NOTIFICATION_SERVICE);
        NotificationChannel channel = new NotificationChannel(
                CHANNEL_ID, "DSH Runtime",
                NotificationManager.IMPORTANCE_LOW);
        channel.setDescription("DeepSeek Harness local runtime status");
        channel.setShowBadge(false);
        notificationManager.createNotificationChannel(channel);

        PowerManager powerManager = (PowerManager) getSystemService(POWER_SERVICE);
        wakeLock = powerManager.newWakeLock(
                PowerManager.PARTIAL_WAKE_LOCK, "dsq:dsh-runtime");
        wakeLock.setReferenceCounted(false);
    }

    @Override
    public int onStartCommand(Intent intent, int flags, int startId) {
        String action = intent == null ? null : intent.getAction();
        if (ACTION_STOP.equals(action)) {
            stopping = true;
            // Stop the vscreen core while the runtime's adb server is still
            // alive, so the ADB channel can kill it instead of waiting for its
            // 60s heartbeat timeout.
            ShellBridge.stopLongRunning();
            stopRuntimeProcess();
            ShellBridge.stop();
            VsreenBridge.stop();
            VsreenPreview.stop();
            if (!journalClosed) {
                journalClosed = true;
                EngineJournal.onRuntimeExit(this, "user stop");
            }
            RuntimeState.set(RuntimeState.Phase.STOPPED, "已停止", null, logTail());
            try {
                stopForeground(STOP_FOREGROUND_REMOVE);
            } catch (Throwable ignored) {
            }
            stopSelf();
            return START_NOT_STICKY;
        }

        String notificationText = RuntimeState.phase == RuntimeState.Phase.READY
                ? "正在运行" : "正在启动…";
        startForeground(NOTIFICATION_ID, buildNotification(notificationText));
        try {
            AccessibilityService.notifyIfDisabled(this);
        } catch (Throwable ignored) {
        }

        synchronized (this) {
            if (worker == null || !worker.isAlive()) {
                stopping = false;
                worker = new Thread(this::runRuntime, "dsh-runtime");
                worker.start();
            }
        }
        // Process-kill recovery: if Android kills the app process (for example
        // while a system WebView update runs), let the system restart the
        // foreground service and bring the runtime back without user action.
        // The explicit STOP action above still returns START_NOT_STICKY.
        return START_STICKY;
    }

    @Override
    public IBinder onBind(Intent intent) {
        return null;
    }

    @Override
    public void onDestroy() {
        stopping = true;
        ShellBridge.stopLongRunning();
        stopRuntimeProcess();
        ShellBridge.stop();
        VsreenBridge.stop();
        VsreenPreview.stop();
        if (wakeLock != null && wakeLock.isHeld()) {
            try {
                wakeLock.release();
            } catch (Throwable ignored) {
            }
        }
        super.onDestroy();
    }

    @SuppressLint("WakelockTimeout")
    private void runRuntime() {
        try {
            wakeLock.acquire();
            journalClosed = false;
            EngineJournal.onRuntimeStart(this);
            RuntimeState.set(RuntimeState.Phase.INSTALLING,
                    "正在准备运行环境…", null, "");
            updateNotification("正在准备运行环境…");

            File filesDir = getFilesDir();

            // 内置模型（可选）：APK 带了就释放到 filesDir/home/models（proot 内 /root/models）。
            // 失败不阻断启动——没有本地模型只是失去"离线/隐私"路径，网关仍可走云端。
            try {
                ModelInstaller.ensureInstalled(this, (bytes, total) -> {
                    if (total > 0 && bytes % (64L * 1024L * 1024L) < (1L << 20)) {
                        updateNotification("正在释放内置模型… "
                                + (bytes / (1024L * 1024L)) + " / "
                                + (total / (1024L * 1024L)) + " MB");
                    }
                });
            } catch (Throwable t) {
                Log.w(TAG, "内置模型安装失败（忽略）", t);
            }

            File rootfs = new File(filesDir, "rootfs");
            String version;
            try {
                version = RuntimeInstaller.readAssetText(this, "runtime-version.txt");
            } catch (IOException e) {
                version = RuntimeBuildInfo.RUNTIME_VERSION;
                Log.w(TAG, "runtime-version.txt asset unavailable", e);
            }
            if (!RuntimeInstaller.isInstalled(rootfs, version)) {
                updateNotification("正在解压运行环境…");
                final long[] lastUi = new long[] {0L};
                RuntimeInstaller.extract(this, rootfs, version,
                        (bytes, total, downloading) -> {
                    long now = System.currentTimeMillis();
                    if (now - lastUi[0] > 250L) {
                        lastUi[0] = now;
                        String detail;
                        if (downloading) {
                            detail = "正在下载运行环境（已下载 "
                                    + (bytes / (1024L * 1024L)) + " MB"
                                    + (total > 0 ? " / "
                                    + (total / (1024L * 1024L)) + " MB" : "")
                                    + "）";
                        } else {
                            detail = "正在解压运行环境（已解压 "
                                    + (bytes / (1024L * 1024L)) + " MB）";
                        }
                        RuntimeState.set(RuntimeState.Phase.INSTALLING,
                                detail, null, logTail());
                        updateNotification(downloading
                                ? "正在下载运行环境…" : "正在解压运行环境…");
                    }
                });
            }
            if (stopping) {
                return;
            }

            File home = new File(filesDir, "home");
            requireDir(home);
            SessionRepair.repair(filesDir);
            File tmp = new File(filesDir, "tmp");
            requireDir(tmp);
            File internalWorkspace = new File(filesDir, "workspace");
            requireDir(internalWorkspace);
            File external = getExternalFilesDir(null);
            File workspace = external != null
                    ? new File(external, "workspace") : internalWorkspace;
            requireDir(workspace);
            if (external != null) {
                requireDir(new File(external, "screenshots"));
            }
            File l2s = new File(rootfs, ".l2s");
            requireDir(l2s);
            File resolv = new File(filesDir, "resolv.conf");
            writeResolvConf(resolv);
            File shm = new File(filesDir, "shm");
            requireDir(shm);

            File nativeDir = new File(getApplicationInfo().nativeLibraryDir);
            File proot = new File(nativeDir, "libproot.so");
            if (!proot.isFile()) {
                throw new IOException("缺少 proot 原生组件: " + proot);
            }
            File runtime = new File(rootfs, "opt/dsh/" + RUNTIME_EXE);
            if (!runtime.isFile()) {
                throw new IOException("运行环境不完整，缺少官方 DSH 运行时");
            }

            RuntimeState.set(RuntimeState.Phase.STARTING,
                    "正在启动 DeepSeek Harness…", null, logTail());
            updateNotification("正在启动 DeepSeek Harness…");

            String canonicalRootfs = rootfs.getCanonicalPath();
            String canonicalL2s = l2s.getCanonicalPath();
            // Diagnostic override for devices where the native hardlink probe
            // disagrees with the guest filesystem: touch this file to force
            // proot's link2symlink fallback.
            boolean forceLink2Symlink = new File(filesDir,
                    "force-link2symlink").exists();
            boolean hardlinks = !forceLink2Symlink
                    && supportsHardlinks(filesDir);
            Log.i(TAG, "proot hardlinks supported=" + hardlinks
                    + ", l2s=" + canonicalL2s);

            List<String> command = new ArrayList<>();
            command.add(proot.getAbsolutePath());
            if (!hardlinks) {
                // Only emulate hard links when the filesystem cannot create
                // them; link2symlink breaks DSH write operations.
                command.add("--link2symlink");
            }
            command.add("--kill-on-exit");
            command.add("--root-id");
            command.add("-r");
            command.add(canonicalRootfs);
            command.add("-w");
            command.add("/workspace");
            command.add("-b");
            command.add("/dev");
            command.add("-b");
            command.add("/dev/urandom:/dev/random");
            command.add("-b");
            command.add("/proc");
            command.add("-b");
            command.add("/proc/self/fd:/dev/fd");
            command.add("-b");
            command.add("/sys");
            // Node reads /proc/self/maps, which contains canonical host paths.
            // Mirror the rootfs at its own canonical host path so the guest can
            // read those files back.
            command.add("-b");
            command.add(canonicalRootfs + ":" + canonicalRootfs);
            command.add("-b");
            command.add(shm.getAbsolutePath() + ":/dev/shm");
            command.add("-b");
            command.add(home.getAbsolutePath() + ":/root");
            command.add("-b");
            command.add(workspace.getAbsolutePath() + ":/workspace");
            if (external != null) {
                // Accessibility screenshots and vscreen captures use the
                // Android external files path; expose the same path inside the
                // Ubuntu guest so DSH plugins can read the returned file paths.
                command.add("-b");
                command.add(external.getAbsolutePath() + ":" + external.getAbsolutePath());
            }
            command.add("-b");
            command.add(resolv.getAbsolutePath() + ":/etc/resolv.conf");
            // Session logs written through proot's link2symlink are symlinks
            // into .l2s. Older builds used the non-canonical /data/user/0
            // target; newer builds use /data/data. Bind every historical
            // target spelling to the canonical store so old session logs stay
            // openable inside the guest.
            Set<String> l2sTargets = new LinkedHashSet<>();
            l2sTargets.add(canonicalL2s);
            l2sTargets.add(l2s.getAbsolutePath());
            String packageName = getPackageName();
            l2sTargets.add("/data/user/0/" + packageName
                    + "/files/rootfs/.l2s");
            l2sTargets.add("/data/data/" + packageName
                    + "/files/rootfs/.l2s");
            for (String l2sTarget : l2sTargets) {
                if (l2sTarget == null || l2sTarget.isEmpty()) {
                    continue;
                }
                command.add("-b");
                command.add(canonicalL2s + ":" + l2sTarget);
            }
            command.add("/opt/dsh/" + RUNTIME_EXE);
            command.add("web");
            command.add("--host");
            command.add("127.0.0.1");
            command.add("--port");
            command.add("0");
            command.add("--no-open");

            ShellBridge.start(this);
            VsreenBridge.start(this);
            boolean rootAvailable = ShellBridge.probeRoot();
            boolean shizukuAvailable = ShellBridge.isShizukuBinderAlive()
                    || ShellBridge.isShizukuGranted();
            if (!shizukuAvailable) {
                try {
                    getPackageManager().getPackageInfo(
                            "moe.shizuku.privileged.api", 0);
                    shizukuAvailable = true;
                } catch (Throwable ignored) {
                }
            }
            try {
                PluginInstaller.install(this);
            } catch (Throwable pluginError) {
                Log.w(TAG, "DSH plugin install failed", pluginError);
            }
            String localToken = LocalAuth.token(this);
            Log.i(TAG, "tool bridges: root=" + rootAvailable
                    + " shizuku=" + shizukuAvailable);

            ProcessBuilder builder = new ProcessBuilder(command);
            builder.directory(filesDir);
            Map<String, String> env = builder.environment();
            env.clear();
            env.put("HOME", "/root");
            env.put("DSH_HOME", "/root/.dsh");
            env.put("PATH",
                    "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin");
            env.put("LANG", "C.UTF-8");
            env.put("TERM", "xterm-256color");
            env.put("USER", "root");
            env.put("TMPDIR", "/tmp");
            env.put("PROOT_TMP_DIR", tmp.getAbsolutePath());
            env.put("PROOT_L2S_DIR", canonicalL2s);
            env.put("PROOT_LOADER",
                    new File(nativeDir, "libprootloader.so").getAbsolutePath());
            env.put("PROOT_LOADER_32",
                    new File(nativeDir, "libprootloader32.so").getAbsolutePath());
            env.put("LD_LIBRARY_PATH", nativeDir.getAbsolutePath());
            // 内置模型：APK 里的 GGUF 由 ModelInstaller 解到 filesDir/home/models，
            // 在 proot 里就是 /root/models。helix 的 engine 会优先读这个变量。
            env.put("HELIX_MODEL_DIR", "/root/models");
            env.put("APP_LOCAL_TOKEN", localToken);
            env.put("APP_NOTIFY_PORT", String.valueOf(ShellBridge.PORT));
            env.put("APP_SHELL_PORT", String.valueOf(ShellBridge.PORT));
            env.put("APP_A11Y_PORT", "3181");
            env.put("ROOT_AVAILABLE", rootAvailable ? "1" : "0");
            env.put("SHIZUKU_AVAILABLE", shizukuAvailable ? "1" : "0");
            env.put("SHIZUKU_APP_ID", getPackageName());

            Process started = builder.start();
            process = started;
            Thread outThread = new Thread(
                    () -> pump(started.getInputStream(), true), "dsh-stdout");
            Thread errThread = new Thread(
                    () -> pump(started.getErrorStream(), false), "dsh-stderr");
            outThread.start();
            errThread.start();

            int exitCode = started.waitFor();
            process = null;
            if (stopping) {
                RuntimeState.set(RuntimeState.Phase.STOPPED,
                        "已停止", null, logTail());
                if (!journalClosed) {
                    journalClosed = true;
                    EngineJournal.onRuntimeExit(this, "clean stop");
                }
            } else {
                if (!journalClosed) {
                    journalClosed = true;
                    EngineJournal.onRuntimeExit(this,
                            "engine exited with code " + exitCode);
                }
                RuntimeState.set(RuntimeState.Phase.ERROR,
                        "DeepSeek Harness 已退出（退出码 " + exitCode + "）",
                        null, logTail());
                updateNotification("DSH 已退出（" + exitCode + "）");
                stopForeground(STOP_FOREGROUND_REMOVE);
                stopSelf();
            }
        } catch (Throwable error) {
            Log.e(TAG, "runtime failed", error);
            if (!stopping) {
                if (!journalClosed) {
                    journalClosed = true;
                    EngineJournal.onRuntimeExit(this,
                            "start failed: " + error.getMessage());
                }
                RuntimeState.set(RuntimeState.Phase.ERROR,
                        "启动失败：" + error.getMessage(), null,
                        logTail() + "\n" + error);
                try {
                    updateNotification("DSH 启动失败");
                    stopForeground(STOP_FOREGROUND_REMOVE);
                } catch (Throwable ignored) {
                }
                stopSelf();
            }
        } finally {
            if (wakeLock != null && wakeLock.isHeld()) {
                try {
                    wakeLock.release();
                } catch (Throwable ignored) {
                }
            }
        }
    }

    private void pump(InputStream stream, boolean stdout) {
        try (BufferedReader reader = new BufferedReader(
                new InputStreamReader(stream, StandardCharsets.UTF_8))) {
            String line;
            while ((line = reader.readLine()) != null) {
                String clean = ANSI_PATTERN.matcher(line).replaceAll("");
                appendLog(clean);
                if (stdout) {
                    Matcher matcher = WEB_URL.matcher(clean);
                    if (matcher.find()) {
                        String url = matcher.group(1);
                        boolean firstReady =
                                RuntimeState.phase != RuntimeState.Phase.READY;
                        RuntimeState.set(RuntimeState.Phase.READY,
                                "运行中", url, logTail());
                        if (firstReady) {
                            EngineJournal.onReady(this, url);
                            try {
                                AccessibilityService.notifyIfNotRunning(this);
                            } catch (Throwable ignored) {
                            }
                        }
                        updateNotification("正在运行");
                    }
                }
            }
        } catch (IOException ignored) {
        }
    }

    private void appendLog(String line) {
        String safe = TOKEN_PATTERN.matcher(line).replaceAll("token=[redacted]");
        synchronized (logLock) {
            log.append(safe).append('\n');
            if (log.length() > LOG_LIMIT) {
                log.delete(0, log.length() - LOG_LIMIT);
            }
        }
    }

    private String logTail() {
        synchronized (logLock) {
            return log.toString();
        }
    }

    private Notification buildNotification(String text) {
        Intent open = new Intent(this, MainActivity.class);
        open.setFlags(Intent.FLAG_ACTIVITY_SINGLE_TOP
                | Intent.FLAG_ACTIVITY_CLEAR_TOP);
        PendingIntent contentIntent = PendingIntent.getActivity(
                this, 0, open,
                PendingIntent.FLAG_UPDATE_CURRENT | PendingIntent.FLAG_IMMUTABLE);
        Intent stop = new Intent(this, DshService.class).setAction(ACTION_STOP);
        PendingIntent stopIntent = PendingIntent.getService(
                this, 1, stop,
                PendingIntent.FLAG_UPDATE_CURRENT | PendingIntent.FLAG_IMMUTABLE);
        Intent tools = new Intent(this, MainActivity.class)
                .setAction(MainActivity.ACTION_OPEN_TOOLS);
        tools.setFlags(Intent.FLAG_ACTIVITY_SINGLE_TOP
                | Intent.FLAG_ACTIVITY_CLEAR_TOP);
        PendingIntent toolsIntent = PendingIntent.getActivity(
                this, 3, tools,
                PendingIntent.FLAG_UPDATE_CURRENT | PendingIntent.FLAG_IMMUTABLE);
        Notification.Builder builder = new Notification.Builder(this, CHANNEL_ID)
                .setSmallIcon(android.R.drawable.stat_notify_sync)
                .setContentTitle("DeepSeek Harness")
                .setContentText(text)
                .setContentIntent(contentIntent)
                .setOngoing(true)
                .setOnlyAlertOnce(true)
                .addAction(0, "工具", toolsIntent)
                .addAction(0, "停止", stopIntent);
        return builder.build();
    }

    private void updateNotification(String text) {
        try {
            notificationManager.notify(NOTIFICATION_ID, buildNotification(text));
        } catch (Throwable ignored) {
        }
    }

    private void stopRuntimeProcess() {
        Process running = process;
        if (running == null) {
            return;
        }
        try {
            running.destroy();
        } catch (Throwable ignored) {
        }
        long deadline = System.currentTimeMillis() + 2500L;
        while (running.isAlive() && System.currentTimeMillis() < deadline) {
            try {
                Thread.sleep(100L);
            } catch (InterruptedException e) {
                Thread.currentThread().interrupt();
                break;
            }
        }
        if (running.isAlive()) {
            try {
                running.destroyForcibly();
            } catch (Throwable ignored) {
            }
        }
        process = null;
    }

    private void writeResolvConf(File target) {
        Set<String> servers = new LinkedHashSet<>();
        try {
            ConnectivityManager manager =
                    (ConnectivityManager) getSystemService(CONNECTIVITY_SERVICE);
            Network network = manager == null ? null : manager.getActiveNetwork();
            LinkProperties properties =
                    network == null ? null : manager.getLinkProperties(network);
            if (properties != null) {
                for (InetAddress address : properties.getDnsServers()) {
                    String host = address.getHostAddress();
                    if (host == null) {
                        continue;
                    }
                    int scope = host.indexOf('%');
                    if (scope >= 0) {
                        host = host.substring(0, scope);
                    }
                    if (!host.isEmpty()) {
                        servers.add(host);
                    }
                }
            }
        } catch (Throwable ignored) {
        }
        if (servers.isEmpty()) {
            servers.add("223.5.5.5");
            servers.add("1.1.1.1");
        }
        StringBuilder text = new StringBuilder();
        int count = 0;
        for (String server : servers) {
            if (count++ >= 4) {
                break;
            }
            text.append("nameserver ").append(server).append('\n');
        }
        text.append("options timeout:2 attempts:2\n");
        try (FileOutputStream out = new FileOutputStream(target)) {
            out.write(text.toString().getBytes(StandardCharsets.US_ASCII));
        } catch (IOException e) {
            Log.w(TAG, "unable to write resolv.conf", e);
        }
    }

    private static void requireDir(File dir) throws IOException {
        if (!dir.mkdirs() && !dir.isDirectory()) {
            throw new IOException("无法创建目录: " + dir);
        }
    }

    private static boolean supportsHardlinks(File dir) {
        File source = new File(dir, ".dsq-link-source");
        File target = new File(dir, ".dsq-link-target");
        try {
            Files.write(source.toPath(), new byte[] {1});
            Files.deleteIfExists(target.toPath());
            Os.link(source.getAbsolutePath(), target.getAbsolutePath());
            return true;
        } catch (Throwable ignored) {
            return false;
        } finally {
            try {
                source.delete();
                target.delete();
            } catch (Throwable ignored) {
            }
        }
    }
}
