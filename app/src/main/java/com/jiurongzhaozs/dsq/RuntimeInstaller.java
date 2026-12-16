package com.jiurongzhaozs.dsq;

import android.content.Context;
import android.system.Os;

import org.apache.commons.compress.archivers.tar.TarArchiveEntry;
import org.apache.commons.compress.archivers.tar.TarArchiveInputStream;

import java.io.BufferedOutputStream;
import java.io.ByteArrayOutputStream;
import java.io.File;
import java.io.FileInputStream;
import java.io.FileOutputStream;
import java.io.IOException;
import java.io.InputStream;
import java.io.OutputStream;
import java.nio.charset.StandardCharsets;
import java.nio.file.FileVisitResult;
import java.nio.file.Files;
import java.nio.file.LinkOption;
import java.nio.file.Path;
import java.nio.file.SimpleFileVisitor;
import java.nio.file.attribute.BasicFileAttributes;
import java.util.zip.GZIPInputStream;

/** Extracts the bundled Ubuntu arm64 rootfs (with the official DSH runtime) into app storage. */
final class RuntimeInstaller {
    interface Progress {
        void onProgress(long uncompressedBytes);
    }

    private static final String ROOTFS_ASSET = "rootfs.tar.gz";
    private static final String VERSION_ASSET = "runtime-version.txt";
    private static final String RUNTIME_EXE =
            "opt/dsh/deepseek-harness-sdk-runtime-linux-arm64";

    private RuntimeInstaller() {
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

        try (InputStream raw = context.getAssets().open(ROOTFS_ASSET);
             GZIPInputStream gzip = new GZIPInputStream(raw, 1 << 16);
             TarArchiveInputStream tar = new TarArchiveInputStream(gzip, 1 << 16)) {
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
                    File source = new File(dest, sanitize(entry.getLinkName()));
                    Files.deleteIfExists(out.toPath());
                    copyFile(source, out);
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
                    progress.onProgress(totalUncompressed);
                }
            }
        }

        File marker = new File(dest, ".dsq-runtime");
        try (FileOutputStream out = new FileOutputStream(marker)) {
            out.write(version.getBytes(StandardCharsets.UTF_8));
        }
        chmod(marker, 0644);
        if (progress != null) {
            progress.onProgress(totalUncompressed);
        }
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
