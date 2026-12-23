package com.jiurongzhaozs.dsq;

import android.content.Context;
import android.content.pm.ApplicationInfo;
import android.system.Os;
import android.util.Log;

import org.apache.commons.compress.archivers.tar.TarArchiveEntry;
import org.apache.commons.compress.archivers.tar.TarArchiveInputStream;

import java.io.BufferedInputStream;
import java.io.BufferedOutputStream;
import java.io.ByteArrayOutputStream;
import java.io.File;
import java.io.FileInputStream;
import java.io.FileOutputStream;
import java.io.FilterInputStream;
import java.io.IOException;
import java.io.InputStream;
import java.io.OutputStream;
import java.io.PushbackInputStream;
import java.net.HttpURLConnection;
import java.net.URL;
import java.nio.charset.StandardCharsets;
import java.nio.file.FileVisitResult;
import java.nio.file.Files;
import java.nio.file.LinkOption;
import java.nio.file.Path;
import java.nio.file.SimpleFileVisitor;
import java.nio.file.attribute.BasicFileAttributes;
import java.security.MessageDigest;
import java.util.ArrayList;
import java.util.List;
import java.util.zip.GZIPInputStream;
import java.util.zip.ZipEntry;
import java.util.zip.ZipFile;

/** Extracts the bundled Ubuntu arm64 rootfs (with the official DSH runtime) into app storage. */
final class RuntimeInstaller {
    interface Progress {
        void onProgress(long bytes, long totalBytes, boolean downloading);
    }

    private static final String TAG = "DshRuntime";
    private static final String ROOTFS_ASSET = "rootfs.bin";
    private static final String ROOTFS_LIB = "librootfs.so";
    private static final String VERSION_ASSET = "runtime-version.txt";
    private static final String RUNTIME_EXE =
            "opt/dsh/deepseek-harness-sdk-runtime-linux-arm64";

    private RuntimeInstaller() {
    }

    private static final class RootfsSource implements java.io.Closeable {
        final InputStream stream;
        final File cleanup;

        RootfsSource(InputStream stream, File cleanup) {
            this.stream = stream;
            this.cleanup = cleanup;
        }

        @Override
        public void close() throws IOException {
            try {
                stream.close();
            } finally {
                if (cleanup != null) {
                    //noinspection ResultOfMethodCallIgnored
                    cleanup.delete();
                }
            }
        }
    }

    static String readAssetText(Context context, String name) throws IOException {
        try (InputStream in = context.getAssets().open(name)) {
            ByteArrayOutputStream out = new ByteArrayOutputStream();
            byte[] buffer = new byte[4096];
            int read;
            while ((read = in.read(buffer)) > 0) {
                out.write(buffer, 0, read);
            }
            return out.toString("UTF-8").trim();
        }
    }

    static boolean isInstalled(File rootfs, String version) {
        try {
            File marker = new File(rootfs, ".dsq-runtime");
            if (!marker.isFile()) {
                return false;
            }
            String installed = new String(Files.readAllBytes(marker.toPath()),
                    StandardCharsets.UTF_8).trim();
            return installed.equals(version)
                    && new File(rootfs, RUNTIME_EXE).isFile()
                    && new File(rootfs, "opt/dsh/deepseek-harness-sdk-runtime-linux-arm64-rg").isFile()
                    && new File(rootfs, "usr/bin/adb").isFile()
                    && new File(rootfs, "bin/bash").exists();
        } catch (Exception e) {
            return false;
        }
    }

    static void deleteTree(File root) throws IOException {
        if (root == null || !root.exists()) {
            return;
        }
        Path path = root.toPath();
        if (Files.isSymbolicLink(path) || !Files.isDirectory(path, LinkOption.NOFOLLOW_LINKS)) {
            Files.deleteIfExists(path);
            return;
        }
        Files.walkFileTree(path, new SimpleFileVisitor<Path>() {
            @Override
            public FileVisitResult visitFile(Path file, BasicFileAttributes attrs)
                    throws IOException {
                Files.deleteIfExists(file);
                return FileVisitResult.CONTINUE;
            }

            @Override
            public FileVisitResult postVisitDirectory(Path dir, IOException exc)
                    throws IOException {
                Files.deleteIfExists(dir);
                return FileVisitResult.CONTINUE;
            }
        });
    }

    static void extract(Context context, File dest, String version, Progress progress)
            throws IOException {
        deleteTree(dest);
        if (!dest.mkdirs() && !dest.isDirectory()) {
            throw new IOException("无法创建运行环境目录: " + dest);
        }
        String destCanonical = dest.getCanonicalPath();
        String destPrefix = destCanonical.endsWith(File.separator)
                ? destCanonical : destCanonical + File.separator;
        long totalUncompressed = 0;
        long lastReported = 0;

        try (RootfsSource source = openRootfs(context, progress);
             PushbackInputStream probe = new PushbackInputStream(
                     new BufferedInputStream(source.stream, 1 << 16), 2)) {
            int first = probe.read();
            int second = probe.read();
            if (second >= 0) {
                probe.unread(second);
            }
            if (first >= 0) {
                probe.unread(first);
            }
            InputStream payload = first == 0x1f && second == 0x8b
                    ? new GZIPInputStream(probe, 1 << 16) : probe;
            try (TarArchiveInputStream tar =
                         new TarArchiveInputStream(payload, 1 << 16)) {
            TarArchiveEntry entry;
            while ((entry = tar.getNextEntry()) != null) {
                String name = entry.getName();
                while (name.startsWith("./")) {
                    name = name.substring(2);
                }
                if (name.isEmpty() || ".".equals(name)) {
                    continue;
                }
                String cleanName = sanitize(name);
                File out = new File(dest, cleanName);
                String outCanonical = out.getCanonicalPath();
                if (!outCanonical.equals(destCanonical) && !outCanonical.startsWith(destPrefix)) {
                    throw new IOException("rootfs 条目越界: " + name);
                }

                if (entry.isDirectory()) {
                    ensureDir(out, 0755);
                } else if (entry.isSymbolicLink()) {
                    ensureDir(out.getParentFile(), 0755);
                    Files.deleteIfExists(out.toPath());
                    String target = entry.getLinkName();
                    if (target != null && !target.isEmpty()) {
                        try {
                            Os.symlink(target, out.getAbsolutePath());
                        } catch (Exception e) {
                            throw new IOException("无法创建符号链接: " + out, e);
                        }
                    }
                } else if (entry.isLink()) {
                    ensureDir(out.getParentFile(), 0755);
                    File linkSource = new File(dest, sanitize(entry.getLinkName()));
                    Files.deleteIfExists(out.toPath());
                    copyFile(linkSource, out);
                    chmod(out, entry.getMode() & 0777);
                } else if (entry.isFile()) {
                    ensureDir(out.getParentFile(), 0755);
                    Files.deleteIfExists(out.toPath());
                    try (OutputStream os = new BufferedOutputStream(
                            new FileOutputStream(out), 1 << 16)) {
                        byte[] buffer = new byte[1 << 16];
                        int read;
                        while ((read = tar.read(buffer)) > 0) {
                            os.write(buffer, 0, read);
                        }
                    }
                    int mode = entry.getMode() & 0777;
                    chmod(out, mode == 0 ? 0644 : mode);
                }

                totalUncompressed += Math.max(0L, entry.getSize());
                if (progress != null && totalUncompressed - lastReported >= (2L << 20)) {
                    lastReported = totalUncompressed;
                    progress.onProgress(totalUncompressed, -1L, false);
                }
            }
            }
        }

        File marker = new File(dest, ".dsq-runtime");
        try (FileOutputStream out = new FileOutputStream(marker)) {
            out.write(version.getBytes(StandardCharsets.UTF_8));
        }
        chmod(marker, 0644);
        if (progress != null) {
            progress.onProgress(totalUncompressed, -1L, false);
        }
    }

    private static RootfsSource openRootfs(Context context, Progress progress)
            throws IOException {
        // 优先从 nativeLibraryDir 读：rootfs 打包成 librootfs.so 放进
        // lib/arm64-v8a，安装时 extractNativeLibs 已把它解压到 nativeLibraryDir，
        // 启动时无需再从 APK 的 assets 里读（省掉大文件的 APK zip 读取）。
        File libDir = new File(context.getApplicationInfo().nativeLibraryDir);
        File rootfsSo = new File(libDir, ROOTFS_LIB);
        if (rootfsSo.isFile()) {
            Log.i(TAG, "Using rootfs from nativeLibraryDir " + rootfsSo
                    + " size=" + rootfsSo.length());
            return new RootfsSource(
                    new BufferedInputStream(new FileInputStream(rootfsSo), 1 << 16), null);
        }
        try {
            return new RootfsSource(context.getAssets().open(ROOTFS_ASSET), null);
        } catch (IOException assetError) {
            // Some Android builds refuse large assets through AssetManager.
            // Read the same APK entry directly as a zip before giving up.
            Log.w(TAG, "AssetManager cannot open " + ROOTFS_ASSET, assetError);
        }
        RootfsSource fromApk = openRootfsFromApk(context);
        if (fromApk != null) {
            return fromApk;
        }
        Log.w(TAG, "APK has no " + ROOTFS_ASSET + " entry, trying download fallback");
        return downloadRootfs(context, progress);
    }

    private static RootfsSource openRootfsFromApk(Context context) {
        ApplicationInfo info = context.getApplicationInfo();
        List<String> paths = new ArrayList<>();
        if (info.sourceDir != null) {
            paths.add(info.sourceDir);
        }
        if (info.splitSourceDirs != null) {
            for (String path : info.splitSourceDirs) {
                if (path != null) {
                    paths.add(path);
                }
            }
        }
        String[] entryNames = new String[] {
                "assets/" + ROOTFS_ASSET,
                "assets/rootfs.tar.gz",
                "assets/rootfs.tar"
        };
        for (String path : paths) {
            ZipFile zip = null;
            try {
                zip = new ZipFile(path);
                ZipEntry entry = null;
                for (String entryName : entryNames) {
                    entry = zip.getEntry(entryName);
                    if (entry != null) {
                        break;
                    }
                }
                if (entry == null) {
                    zip.close();
                    continue;
                }
                final ZipFile openZip = zip;
                InputStream wrapper = new FilterInputStream(zip.getInputStream(entry)) {
                    @Override
                    public void close() throws IOException {
                        try {
                            super.close();
                        } finally {
                            openZip.close();
                        }
                    }
                };
                Log.i(TAG, "Using rootfs from APK zip " + path
                        + " size=" + entry.getSize());
                return new RootfsSource(wrapper, null);
            } catch (Exception e) {
                Log.w(TAG, "Unable to read rootfs from APK zip " + path, e);
                if (zip != null) {
                    try {
                        zip.close();
                    } catch (IOException ignored) {
                    }
                }
            }
        }
        return null;
    }

    private static RootfsSource downloadRootfs(Context context, Progress progress)
            throws IOException {
        File target = new File(context.getFilesDir(), "rootfs-download.bin");
        String expected = RuntimeBuildInfo.ROOTFS_SHA256;
        String fileName = expected != null && expected.length() == 64
                ? "rootfs-" + expected + ".bin" : ROOTFS_ASSET;
        String base = "https://github.com/JiuRongZhaozs/dsq/releases/download/apk-latest/";
        String[] urls = new String[] {
                base + fileName,
                "https://gh-proxy.org/" + base + fileName,
                "https://gh-proxy.com/" + base + fileName
        };
        IOException lastError = null;
        for (String url : urls) {
            File part = new File(target.getAbsolutePath() + ".part");
            try {
                downloadTo(url, part, progress);
                if (expected != null && !expected.isEmpty()) {
                    String actual = sha256(part);
                    if (!expected.equalsIgnoreCase(actual)) {
                        throw new IOException("rootfs SHA-256 校验失败");
                    }
                }
                if (target.exists() && !target.delete()) {
                    throw new IOException("无法替换旧的 rootfs 下载文件");
                }
                if (!part.renameTo(target)) {
                    throw new IOException("无法保存 rootfs 下载文件");
                }
                Log.i(TAG, "Downloaded rootfs from " + url);
                return new RootfsSource(new FileInputStream(target), target);
            } catch (Exception e) {
                lastError = e instanceof IOException
                        ? (IOException) e : new IOException(e);
                Log.w(TAG, "rootfs download failed: " + url, e);
                //noinspection ResultOfMethodCallIgnored
                part.delete();
            }
        }
        throw new IOException(
                "APK 内缺少运行环境资源 rootfs.bin，在线下载也失败；请重新下载完整 APK（约 130 MB）",
                lastError);
    }

    private static void downloadTo(String url, File part, Progress progress)
            throws IOException {
        HttpURLConnection connection = null;
        try {
            connection = (HttpURLConnection) new URL(url).openConnection();
            connection.setInstanceFollowRedirects(true);
            connection.setConnectTimeout(20000);
            connection.setReadTimeout(60000);
            connection.setRequestProperty("User-Agent", "DSH-Android");
            int code = connection.getResponseCode();
            if (code != HttpURLConnection.HTTP_OK) {
                throw new IOException("HTTP " + code);
            }
            long total = connection.getContentLengthLong();
            long downloaded = 0;
            long lastReport = 0;
            try (InputStream in = connection.getInputStream();
                 FileOutputStream out = new FileOutputStream(part)) {
                byte[] buffer = new byte[1 << 16];
                int read;
                while ((read = in.read(buffer)) > 0) {
                    out.write(buffer, 0, read);
                    downloaded += read;
                    if (progress != null && downloaded - lastReport >= (512L << 10)) {
                        lastReport = downloaded;
                        progress.onProgress(downloaded, total, true);
                    }
                }
            }
            if (progress != null) {
                progress.onProgress(downloaded, total, true);
            }
        } finally {
            if (connection != null) {
                connection.disconnect();
            }
        }
    }

    private static String sha256(File file) throws Exception {
        MessageDigest digest = MessageDigest.getInstance("SHA-256");
        try (InputStream in = new FileInputStream(file)) {
            byte[] buffer = new byte[1 << 16];
            int read;
            while ((read = in.read(buffer)) > 0) {
                digest.update(buffer, 0, read);
            }
        }
        StringBuilder result = new StringBuilder();
        for (byte value : digest.digest()) {
            result.append(String.format("%02x", value));
        }
        return result.toString();
    }

    private static String sanitize(String name) throws IOException {
        if (name.startsWith("/")) {
            throw new IOException("非法绝对路径: " + name);
        }
        StringBuilder result = new StringBuilder();
        for (String part : name.split("/")) {
            if (part.isEmpty() || ".".equals(part)) {
                continue;
            }
            if ("..".equals(part)) {
                throw new IOException("非法路径: " + name);
            }
            if (result.length() > 0) {
                result.append('/');
            }
            result.append(part);
        }
        return result.toString();
    }

    private static void ensureDir(File dir, int mode) throws IOException {
        if (dir == null) {
            return;
        }
        // Follow symlinks here: Ubuntu's /bin, /lib, /sbin are symlinks to
        // usr/* and later tar entries legitimately traverse them.
        if (dir.isDirectory()) {
            return;
        }
        Path path = dir.toPath();
        Files.deleteIfExists(path);
        if (!dir.mkdirs() && !dir.isDirectory()) {
            throw new IOException("无法创建目录: " + dir);
        }
        chmod(dir, mode);
    }

    private static void copyFile(File source, File target) throws IOException {
        try (InputStream in = new FileInputStream(source);
             OutputStream out = new BufferedOutputStream(new FileOutputStream(target), 1 << 16)) {
            byte[] buffer = new byte[1 << 16];
            int read;
            while ((read = in.read(buffer)) > 0) {
                out.write(buffer, 0, read);
            }
        }
    }

    private static void chmod(File file, int mode) throws IOException {
        try {
            Os.chmod(file.getAbsolutePath(), mode);
        } catch (Exception e) {
            throw new IOException("无法设置权限: " + file, e);
        }
    }
}
