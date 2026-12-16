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
import java.util.ArrayList;
import java.util.Iterator;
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
    // The vscreen core/bridge lands in the next phase; keep its plugin asset
    // bundled but do not register tools that would have no 8999 service yet.
    private static final java.util.Set<String> ENABLED = new java.util.HashSet<>(
            java.util.Arrays.asList("dsh-tool-accessibility", "dsh-tool-android",
                    "dsh-tool-shizuku"));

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
            copyAssetTree(assets, assetDir, target);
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
