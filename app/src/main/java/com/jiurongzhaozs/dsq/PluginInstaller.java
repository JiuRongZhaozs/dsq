package com.jiurongzhaozs.dsq;

import android.content.Context;
import android.content.res.AssetManager;
import android.util.Log;

import org.json.JSONObject;

import java.io.ByteArrayOutputStream;
import java.io.File;
import java.io.FileInputStream;
import java.io.FileOutputStream;
import java.io.InputStream;
import java.nio.charset.StandardCharsets;
import java.security.MessageDigest;
import java.util.ArrayList;
import java.util.Arrays;
import java.util.Comparator;
import java.util.List;

/**
 * Installs the bundled Android tool plugins into the persistent DSH home
 * (host filesDir/home/.dsh, mapped to /root/.dsh inside proot). The profile
 * package.json and cordis.patch.yml are merged, never overwritten, so user
 * settings survive upgrades.
 */
final class PluginInstaller {
    private static final String TAG = "DshPlugins";
    private static final String ASSET_ROOT = "dsh-plugins";
    private static final String DSH_SCOPE = "@deepseek-ai/";
    private static final String DSH_PREFIX = "@deepseek-ai/dsh-";
    private static final String PREFS = "dsq_plugin_install";
    private static final java.util.Set<String> ENABLED = new java.util.HashSet<>(
            java.util.Arrays.asList("dsh-tool-accessibility", "dsh-tool-android",
                    "dsh-tool-shizuku", "dsh-tool-vscreen"));

    private PluginInstaller() {
    }

    static void install(Context context) throws Exception {
        AssetManager assets = context.getAssets();
        String[] names;
        try {
            names = assets.list(ASSET_ROOT);
        } catch (Throwable t) {
            return;
        }
        if (names == null || names.length == 0) {
            return;
        }
        File profile = new File(new File(context.getFilesDir(), "home/.dsh"),
                "profiles/web");
        File modules = new File(profile, "node_modules/@deepseek-ai");
        if (!modules.exists() && !modules.mkdirs()) {
            throw new java.io.IOException("cannot create " + modules);
        }
        android.content.SharedPreferences prefs = context.getSharedPreferences(
                PREFS, Context.MODE_PRIVATE);

        List<String> pluginNames = new ArrayList<>();
        List<String> pluginVersions = new ArrayList<>();
        for (int i = 0; i < names.length; i++) {
            String dirName = names[i];
            if (dirName == null || dirName.isEmpty() || dirName.startsWith(".")) {
                continue;
            }
            if (!ENABLED.contains(dirName)) {
                continue;
            }
            String assetDir = ASSET_ROOT + "/" + dirName;
            String[] children;
            try {
                children = assets.list(assetDir);
            } catch (Throwable t) {
                continue;
            }
            if (children == null || children.length == 0) {
                continue;
            }
            File target = new File(modules, dirName);
            String bundledVersion = readVersion(
                    readAssetText(assets, assetDir + "/package.json"));
            String installedVersion = readVersion(
                    readFile(new File(target, "package.json")));
            if (shouldInstall(target, dirName, bundledVersion,
                    installedVersion, prefs)) {
                // Mark an in-progress copy so a process kill during installation
                // forces a clean re-copy on the next start.
                prefs.edit().putBoolean("pending:" + dirName, true).commit();
                deleteTree(target);
                copyAssetTree(assets, assetDir, target);
                prefs.edit().putString("hash:" + dirName, hashTree(target))
                        .remove("pending:" + dirName).commit();
                Log.i(TAG, "installed bundled plugin " + dirName + " "
                        + bundledVersion);
            } else {
                Log.i(TAG, "kept newer/modified plugin " + dirName + " "
                        + installedVersion + " (bundled " + bundledVersion + ")");
            }
            File pkg = new File(target, "package.json");
            String pkgText = readFile(pkg);
            String name = dirName;
            String version = "0.1.0";
            if (!pkgText.isEmpty()) {
                try {
                    JSONObject parsed = new JSONObject(pkgText);
                    name = parsed.optString("name", dirName);
                    version = parsed.optString("version", version);
                } catch (Throwable t) {
                    Log.w(TAG, "bad plugin package.json: " + dirName);
                }
            }
            if (!name.startsWith(DSH_SCOPE)) {
                name = DSH_SCOPE + name;
            }
            pluginNames.add(name);
            pluginVersions.add(version);
        }
        if (pluginNames.isEmpty()) {
            return;
        }

        mergeProfilePackage(profile, pluginNames, pluginVersions);
        mergeProfilePatch(profile, pluginNames);
        Log.i(TAG, "plugins merged: " + pluginNames);
    }

    /**
     * Preserve plugin updates. During the first run with this logic the
     * previous bundled copy has no recorded hash; when versions are equal we
     * leave the installed tree untouched (it may be a user/DSH update), and
     * only overwrite when the APK bundles a strictly newer version. After the
     * app has installed a version itself, its hash is remembered: an unchanged
     * tree can be replaced by a newer bundled tree even with the same package
     * version, while a tree modified by someone else is left alone.
     */
    private static boolean shouldInstall(File target, String dirName,
            String bundledVersion, String installedVersion,
            android.content.SharedPreferences prefs) {
        if (!new File(target, "package.json").isFile()) {
            return true;
        }
        if (prefs.getBoolean("pending:" + dirName, false)) {
            return true;
        }
        int cmp = compareVersions(bundledVersion, installedVersion);
        if (cmp > 0) {
            return true;
        }
        if (cmp < 0) {
            return false;
        }
        String previous = prefs.getString("hash:" + dirName, "");
        if (previous.isEmpty()) {
            return false;
        }
        try {
            return previous.equals(hashTree(target));
        } catch (Throwable t) {
            Log.w(TAG, "hash plugin dir failed: " + dirName, t);
            return false;
        }
    }

    private static String readAssetText(AssetManager assets, String path) {
        try (InputStream input = assets.open(path)) {
            ByteArrayOutputStream out = new ByteArrayOutputStream();
            byte[] buffer = new byte[8192];
            int read;
            while ((read = input.read(buffer)) > 0) {
                out.write(buffer, 0, read);
            }
            return new String(out.toByteArray(), StandardCharsets.UTF_8);
        } catch (Throwable t) {
            return "";
        }
    }

    private static String readVersion(String packageJson) {
        if (packageJson == null || packageJson.trim().isEmpty()) {
            return "0.0.0";
        }
        try {
            return new JSONObject(packageJson).optString("version", "0.0.0");
        } catch (Throwable t) {
            return "0.0.0";
        }
    }

    private static int compareVersions(String a, String b) {
        String[] pa = String.valueOf(a == null ? "" : a).trim()
                .split("[.+\\-]");
        String[] pb = String.valueOf(b == null ? "" : b).trim()
                .split("[.+\\-]");
        int n = Math.max(pa.length, pb.length);
        for (int i = 0; i < n; i++) {
            String x = i < pa.length ? pa[i] : "0";
            String y = i < pb.length ? pb[i] : "0";
            int cmp;
            try {
                cmp = Integer.compare(Integer.parseInt(x), Integer.parseInt(y));
            } catch (Throwable t) {
                cmp = x.compareTo(y);
            }
            if (cmp != 0) {
                return cmp;
            }
        }
        return 0;
    }

    private static String hashTree(File root) throws Exception {
        MessageDigest digest = MessageDigest.getInstance("SHA-256");
        hashInto(root, root, digest);
        byte[] bytes = digest.digest();
        StringBuilder hex = new StringBuilder(bytes.length * 2);
        for (int i = 0; i < bytes.length; i++) {
            hex.append(Character.forDigit((bytes[i] >> 4) & 0xf, 16));
            hex.append(Character.forDigit(bytes[i] & 0xf, 16));
        }
        return hex.toString();
    }

    private static void hashInto(File root, File dir, MessageDigest digest)
            throws Exception {
        File[] files = dir.listFiles();
        if (files == null) {
            return;
        }
        Arrays.sort(files, new Comparator<File>() {
            @Override
            public int compare(File x, File y) {
                return x.getName().compareTo(y.getName());
            }
        });
        String rootPath = root.getAbsolutePath();
        for (File file : files) {
            String relative = file.getAbsolutePath().substring(rootPath.length());
            if (file.isDirectory()) {
                digest.update(("D:" + relative + "\n")
                        .getBytes(StandardCharsets.UTF_8));
                hashInto(root, file, digest);
            } else {
                digest.update(("F:" + relative + "\n")
                        .getBytes(StandardCharsets.UTF_8));
                try (InputStream input = new FileInputStream(file)) {
                    byte[] buffer = new byte[8192];
                    int read;
                    while ((read = input.read(buffer)) > 0) {
                        digest.update(buffer, 0, read);
                    }
                }
            }
        }
    }

    private static void deleteTree(File file) {
        if (file == null || !file.exists()) {
            return;
        }
        if (file.isDirectory()) {
            File[] children = file.listFiles();
            if (children != null) {
                for (File child : children) {
                    deleteTree(child);
                }
            }
        }
        file.delete();
    }

    private static void mergeProfilePackage(File profile, List<String> names,
            List<String> versions) throws Exception {
        File file = new File(profile, "package.json");
        JSONObject pkg;
        String existing = readFile(file);
        if (!existing.trim().isEmpty()) {
            try {
                pkg = new JSONObject(existing);
            } catch (Throwable t) {
                pkg = new JSONObject();
            }
        } else {
            pkg = new JSONObject();
        }
        if (!pkg.has("name")) {
            pkg.put("name", "dsh-profile-web");
        }
        if (!pkg.has("private")) {
            pkg.put("private", true);
        }
        JSONObject deps = pkg.optJSONObject("dependencies");
        if (deps == null) {
            deps = new JSONObject();
            pkg.put("dependencies", deps);
        }
        for (int i = 0; i < names.size(); i++) {
            deps.put(names.get(i), versions.get(i));
        }
        if (!pkg.has("dsh")) {
            JSONObject dsh = new JSONObject();
            JSONObject prof = new JSONObject();
            org.json.JSONArray bundles = new org.json.JSONArray();
            bundles.put("@deepseek-ai/dsh-base");
            bundles.put("@deepseek-ai/dsh-web-app");
            prof.put("bundles", bundles);
            dsh.put("profile", prof);
            pkg.put("dsh", dsh);
        }
        writeFile(file, pkg.toString(2) + "\n");
    }

    private static void mergeProfilePatch(File profile, List<String> names)
            throws Exception {
        File file = new File(profile, "cordis.patch.yml");
        String text = readFile(file);
        String trimmed = text.trim();
        List<String> missing = new ArrayList<>();
        for (int i = 0; i < names.size(); i++) {
            String name = names.get(i);
            if (!text.contains("'" + name + "'") && !text.contains("\"" + name + "\"")) {
                missing.add(name);
            }
        }
        if (missing.isEmpty()) {
            return;
        }
        if (trimmed.equals("[]")) {
            text = "";
        }
        StringBuilder append = new StringBuilder();
        if (!text.isEmpty() && !text.endsWith("\n")) {
            append.append('\n');
        }
        append.append("# DSQ Android tools (auto-installed by the app)\n");
        append.append("- insert:\n");
        for (int i = 0; i < missing.size(); i++) {
            String name = missing.get(i);
            String id = name.startsWith(DSH_PREFIX)
                    ? name.substring(DSH_PREFIX.length()) : name;
            append.append("    - id: ").append(id).append('\n');
            append.append("      name: '").append(name).append("'\n");
        }
        writeFile(file, text + append);
    }

    private static void copyAssetTree(AssetManager assets, String path,
            File target) throws Exception {
        String[] children = assets.list(path);
        if (children == null || children.length == 0) {
            if (!target.getParentFile().exists()) {
                target.getParentFile().mkdirs();
            }
            try (InputStream input = assets.open(path);
                    FileOutputStream output = new FileOutputStream(target)) {
                byte[] buffer = new byte[8192];
                int read;
                while ((read = input.read(buffer)) > 0) {
                    output.write(buffer, 0, read);
                }
            }
            return;
        }
        if (!target.exists() && !target.mkdirs()) {
            throw new java.io.IOException("cannot create " + target);
        }
        for (int i = 0; i < children.length; i++) {
            String child = children[i];
            String childPath = path + "/" + child;
            File childTarget = new File(target, child);
            copyAssetTree(assets, childPath, childTarget);
        }
    }

    private static String readFile(File file) throws Exception {
        if (!file.isFile()) {
            return "";
        }
        try (InputStream input = new FileInputStream(file)) {
            ByteArrayOutputStream out = new ByteArrayOutputStream();
            byte[] buffer = new byte[8192];
            int read;
            while ((read = input.read(buffer)) > 0) {
                out.write(buffer, 0, read);
            }
            return new String(out.toByteArray(), StandardCharsets.UTF_8);
        }
    }

    private static void writeFile(File file, String text) throws Exception {
        File parent = file.getParentFile();
        if (parent != null && !parent.exists()) {
            parent.mkdirs();
        }
        try (FileOutputStream output = new FileOutputStream(file)) {
            output.write(text.getBytes(StandardCharsets.UTF_8));
            output.flush();
        }
    }
}
