package com.jiurongzhaozs.dsq;

import android.content.Context;
import android.content.res.AssetManager;
import android.util.Log;

import java.io.File;
import java.io.FileOutputStream;
import java.io.IOException;
import java.io.InputStream;
import java.io.OutputStream;
import java.security.MessageDigest;

/**
 * 把 APK 里内置的小模型（GGUF）释放到 app 存储，供 helix 本地推理使用。
 *
 * <p>为什么不放在 assets 里直接用：{@code llama-server} 需要**真实文件路径**，
 * 而 assets 在 APK 内部只能通过流读取（不能 mmap）。所以首次启动时拷到
 * {@code filesDir/home/models/}，在 proot 里对应 {@code /root/models}，
 * 由 {@code DshService} 通过 {@code HELIX_MODEL_DIR} 传给运行时。
 *
 * <p>幂等：目标文件已存在且大小吻合就直接跳过（1GB 的拷贝不该每次启动都做）。
 * 拷贝先写 {@code .part} 再改名，避免半截文件被当成完整模型加载。
 */
final class ModelInstaller {
    private static final String TAG = "DshModel";

    /** assets 下的模型相对路径。CI 会把模型下到这里；仓库里不提交模型本体。 */
    static final String ASSET = "models/qwen2.5-1.5b-instruct-q4_k_m.gguf";
    static final String FILE_NAME = "qwen2.5-1.5b-instruct-q4_k_m.gguf";
    /** 模型 sha256（用于校验；空串表示不校验）。 */
    static final String SHA256 =
            "6a1a2eb6d15622bf3c96857206351ba97e1af16c30d7a74ee38970e434e9407e";

    interface Progress {
        void onProgress(long bytes, long total);
    }

    private ModelInstaller() {
    }

    /** 内置模型的落盘目录（proot 内为 /root/models）。 */
    static File targetDir(File filesDir) {
        return new File(new File(filesDir, "home"), "models");
    }

    static File targetFile(File filesDir) {
        return new File(targetDir(filesDir), FILE_NAME);
    }

    /**
     * 若 APK 里带了模型且本地还没有，就释放出来。失败只记日志，不阻断启动
     * （没有本地模型时网关会走云端，属于可降级能力）。
     *
     * @return 模型文件（可能不存在）
     */
    static File ensureInstalled(Context context, Progress progress) {
        File filesDir = context.getFilesDir();
        File target = targetFile(filesDir);
        AssetManager assets = context.getAssets();

        long assetSize = assetSize(assets, ASSET);
        if (assetSize <= 0) {
            Log.i(TAG, "APK 内未内置模型，跳过安装");
            return target;
        }
        if (target.isFile() && target.length() == assetSize) {
            Log.i(TAG, "模型已存在，跳过：" + target);
            return target;
        }

        File dir = targetDir(filesDir);
        //noinspection ResultOfMethodCallIgnored
        dir.mkdirs();
        File part = new File(dir, FILE_NAME + ".part");
        long started = System.currentTimeMillis();
        try (InputStream in = assets.open(ASSET);
             OutputStream out = new FileOutputStream(part)) {
            byte[] buf = new byte[1 << 20];
            long done = 0;
            int read;
            while ((read = in.read(buf)) > 0) {
                out.write(buf, 0, read);
                done += read;
                if (progress != null) {
                    progress.onProgress(done, assetSize);
                }
            }
            out.flush();
        } catch (IOException e) {
            Log.w(TAG, "释放内置模型失败", e);
            //noinspection ResultOfMethodCallIgnored
            part.delete();
            return target;
        }

        if (SHA256 != null && !SHA256.isEmpty()) {
            String got = sha256(part);
            if (!SHA256.equalsIgnoreCase(got)) {
                Log.w(TAG, "内置模型 sha256 不符，丢弃：" + got);
                //noinspection ResultOfMethodCallIgnored
                part.delete();
                return target;
            }
        }
        if (target.exists()) {
            //noinspection ResultOfMethodCallIgnored
            target.delete();
        }
        if (!part.renameTo(target)) {
            Log.w(TAG, "模型改名失败：" + part + " -> " + target);
            return target;
        }
        Log.i(TAG, "内置模型已就绪：" + target + "（"
                + (target.length() / (1024L * 1024L)) + " MB，耗时 "
                + (System.currentTimeMillis() - started) + " ms）");
        return target;
    }

    private static long assetSize(AssetManager assets, String path) {
        // 首选 openFd：gguf 已设 noCompress，APK 里是**未压缩**条目，
        // 可以直接拿到长度（O(1)）。绝不能用"读一遍算大小"——那是 1GB 的解压量，
        // 会让首次启动平白多花一倍时间。
        try {
            try (android.content.res.AssetFileDescriptor fd = assets.openFd(path)) {
                return fd.getLength();
            }
        } catch (IOException ignored) {
            // 万一被压缩了（openFd 会抛异常），退回流式统计
        }
        try (InputStream in = assets.open(path)) {
            long total = 0;
            byte[] buf = new byte[1 << 16];
            int read;
            while ((read = in.read(buf)) > 0) {
                total += read;
            }
            return total;
        } catch (IOException e) {
            return -1;
        }
    }

    private static String sha256(File file) {
        try (InputStream in = new java.io.FileInputStream(file)) {
            MessageDigest md = MessageDigest.getInstance("SHA-256");
            byte[] buf = new byte[1 << 20];
            int read;
            while ((read = in.read(buf)) > 0) {
                md.update(buf, 0, read);
            }
            StringBuilder sb = new StringBuilder();
            for (byte b : md.digest()) {
                sb.append(String.format("%02x", b));
            }
            return sb.toString();
        } catch (Exception e) {
            Log.w(TAG, "计算模型 sha256 失败", e);
            return "";
        }
    }
}
