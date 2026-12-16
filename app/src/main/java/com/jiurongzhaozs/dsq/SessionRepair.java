package com.jiurongzhaozs.dsq;

import android.util.Log;

import org.json.JSONArray;
import org.json.JSONObject;

import java.io.File;
import java.io.FileOutputStream;
import java.io.IOException;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.StandardCopyOption;
import java.util.ArrayList;
import java.util.HashSet;
import java.util.Iterator;
import java.util.LinkedHashSet;
import java.util.List;
import java.util.Set;

/**
 * DSH materializes session logs lazily: a newly created but never-appended
 * session can be referenced by the workspace index while having no
 * session.v*.jsonl.zstd file on disk. After the process is killed (for
 * example during an app update), the UI may still try to open that session
 * and report ENOENT. Prune only unrecoverable references, never live logs.
 */
final class SessionRepair {
    private static final String TAG = "DshService";

    private SessionRepair() {
    }

    static void repair(File filesDir) {
        try {
            File dshHome = new File(filesDir, "home/.dsh");
            File workspaceFile = new File(dshHome, "storages/workspace.json");
            File sessionsRoot = new File(dshHome, "sessions");
            if (!workspaceFile.isFile() || !sessionsRoot.isDirectory()) {
                return;
            }

            Set<String> valid = new HashSet<>();
            List<File> staleSessionDirs = new ArrayList<>();
            File[] projectDirs = sessionsRoot.listFiles();
            if (projectDirs != null) {
                for (File project : projectDirs) {
                    if (project == null || !project.isDirectory()) {
                        continue;
                    }
                    File[] sessionDirs = project.listFiles();
                    if (sessionDirs == null) {
                        continue;
                    }
                    for (File session : sessionDirs) {
                        if (session == null || !session.isDirectory()) {
                            continue;
                        }
                        if (hasSessionLog(session)) {
                            valid.add(session.getName());
                        } else {
                            staleSessionDirs.add(session);
                        }
                    }
                }
            }

            int staleDirsRemoved = 0;
            for (File staleDir : staleSessionDirs) {
                if (deleteTree(staleDir)) {
                    staleDirsRemoved++;
                }
            }

            JSONObject root = new JSONObject(
                    new String(Files.readAllBytes(workspaceFile.toPath()),
                            StandardCharsets.UTF_8));
            Set<String> removed = new LinkedHashSet<>();
            boolean changed = false;

            JSONObject global = root.optJSONObject("global");
            if (global != null) {
                changed |= filterIds(global, "archivedSessionIds", valid, removed);
                changed |= filterIds(global, "pinnedSessionIds", valid, removed);
            }
            JSONObject tables = root.optJSONObject("tables");
            JSONObject workspaces = tables == null ? null
                    : tables.optJSONObject("workspaces");
            if (workspaces != null) {
                Iterator<String> keys = workspaces.keys();
                while (keys.hasNext()) {
                    JSONObject workspace = workspaces.optJSONObject(keys.next());
                    if (workspace == null) {
                        continue;
                    }
                    changed |= filterIds(workspace, "sessionIds", valid, removed);
                    changed |= filterIds(workspace, "archivedSessionIds", valid, removed);
                    changed |= filterIds(workspace, "pinnedSessionIds", valid, removed);
                }
            }

            int cacheRemoved = cleanProjectionCache(dshHome, valid);
            if (changed) {
                File backup = new File(workspaceFile.getParentFile(),
                        "workspace.json.bak");
                Files.copy(workspaceFile.toPath(), backup.toPath(),
                        StandardCopyOption.REPLACE_EXISTING);
                writeAtomic(workspaceFile, root.toString(2));
                Log.i(TAG, "session repair: pruned " + removed.size()
                        + " stale session refs, cache entries removed="
                        + cacheRemoved + ", stale dirs removed="
                        + staleDirsRemoved);
            } else if (cacheRemoved > 0 || staleDirsRemoved > 0) {
                Log.i(TAG, "session repair: removed " + cacheRemoved
                        + " stale projection cache entries and "
                        + staleDirsRemoved + " unmaterialized session dirs");
            }
        } catch (Throwable error) {
            // Never block startup because of optional session-housekeeping.
            Log.w(TAG, "session repair skipped", error);
        }
    }

    private static boolean hasSessionLog(File sessionDir) {
        File[] files = sessionDir.listFiles();
        if (files == null) {
            return false;
        }
        for (File file : files) {
            if (file.isFile()) {
                String name = file.getName();
                if (name.startsWith("session") && name.contains("jsonl")) {
                    return true;
                }
            }
        }
        return false;
    }

    private static boolean deleteTree(File file) {
        if (file == null || !file.exists()) {
            return false;
        }
        try {
            if (Files.isSymbolicLink(file.toPath())) {
                return file.delete();
            }
        } catch (Throwable ignored) {
        }
        File[] children = file.listFiles();
        if (children != null) {
            for (File child : children) {
                deleteTree(child);
            }
        }
        return file.delete();
    }

    private static boolean filterIds(JSONObject object, String key,
            Set<String> valid, Set<String> removed) {
        JSONArray array = object.optJSONArray(key);
        if (array == null) {
            return false;
        }
        JSONArray kept = new JSONArray();
        boolean changed = false;
        for (int i = 0; i < array.length(); i++) {
            String id = array.optString(i, null);
            if (id != null && !id.isEmpty() && valid.contains(id)) {
                kept.put(id);
            } else {
                changed = true;
                if (id != null && !id.isEmpty()) {
                    removed.add(id);
                }
            }
        }
        if (changed) {
            try {
                object.put(key, kept);
            } catch (Throwable error) {
                return false;
            }
        }
        return changed;
    }

    private static int cleanProjectionCache(File dshHome, Set<String> valid) {
        File cacheDir = new File(dshHome,
                "storages/session_projcache/sessions");
        if (!cacheDir.isDirectory()) {
            return 0;
        }
        File[] files = cacheDir.listFiles();
        if (files == null) {
            return 0;
        }
        int removed = 0;
        for (File file : files) {
            if (!file.isFile()) {
                continue;
            }
            String name = file.getName();
            if (!name.endsWith(".json")) {
                continue;
            }
            String id = name.substring(0, name.length() - ".json".length());
            if (!valid.contains(id) && file.delete()) {
                removed++;
            }
        }
        return removed;
    }

    private static void writeAtomic(File target, String content)
            throws IOException {
        File temporary = new File(target.getParentFile(),
                target.getName() + ".tmp");
        try (FileOutputStream output = new FileOutputStream(temporary)) {
            output.write(content.getBytes(StandardCharsets.UTF_8));
            output.getFD().sync();
        }
        try {
            Files.move(temporary.toPath(), target.toPath(),
                    StandardCopyOption.REPLACE_EXISTING,
                    StandardCopyOption.ATOMIC_MOVE);
        } catch (Throwable atomicFailed) {
            Files.move(temporary.toPath(), target.toPath(),
                    StandardCopyOption.REPLACE_EXISTING);
        }
    }
}
