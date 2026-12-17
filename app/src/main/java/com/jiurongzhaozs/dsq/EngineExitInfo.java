package com.jiurongzhaozs.dsq;

import android.app.ActivityManager;
import android.app.ApplicationExitInfo;
import android.content.Context;
import android.content.SharedPreferences;
import android.os.Build;

import java.text.SimpleDateFormat;
import java.util.Date;
import java.util.List;
import java.util.Locale;

/**
 * Reads the system's reason for the previous process exit (API 30+). This is
 * reported once per new exit so the engine journal can tell a recents swipe /
 * OEM cleaner apart from a crash or an OOM kill.
 */
final class EngineExitInfo {
    private static final String PREFS = "dsq_engine_exit";
    private static final String KEY_LAST_TS = "last_exit_ts";

    private EngineExitInfo() {
    }

    static String describeLastExit(Context context) {
        if (Build.VERSION.SDK_INT < 30) {
            return "";
        }
        try {
            ActivityManager manager = (ActivityManager) context.getSystemService(
                    Context.ACTIVITY_SERVICE);
            if (manager == null) {
                return "";
            }
            List<ApplicationExitInfo> list = manager
                    .getHistoricalProcessExitReasons(
                            context.getPackageName(), 0, 10);
            if (list == null) {
                return "";
            }
            String packageName = context.getPackageName();
            ApplicationExitInfo latest = null;
            for (ApplicationExitInfo info : list) {
                if (info == null) {
                    continue;
                }
                String processName = info.getProcessName();
                if (processName != null
                        && !processName.equals(packageName)) {
                    continue;
                }
                if (info.getTimestamp() <= 0L) {
                    continue;
                }
                if (latest == null
                        || info.getTimestamp() > latest.getTimestamp()) {
                    latest = info;
                }
            }
            if (latest == null) {
                return "";
            }
            SharedPreferences prefs = context.getSharedPreferences(PREFS,
                    Context.MODE_PRIVATE);
            long lastLogged = prefs.getLong(KEY_LAST_TS, 0L);
            long timestamp = latest.getTimestamp();
            if (timestamp <= lastLogged) {
                return "";
            }
            prefs.edit().putLong(KEY_LAST_TS, timestamp).apply();
            StringBuilder text = new StringBuilder();
            text.append("系统退出记录：")
                    .append(new SimpleDateFormat("yyyy-MM-dd HH:mm:ss",
                            Locale.US).format(new Date(timestamp)))
                    .append(" reason=").append(latest.getReason())
                    .append("(").append(reasonName(latest.getReason()))
                    .append(") importance=").append(latest.getImportance())
                    .append(" pss=")
                    .append(latest.getPss() / (1024L * 1024L)).append("MB")
                    .append(" rss=")
                    .append(latest.getRss() / (1024L * 1024L)).append("MB");
            String description = latest.getDescription();
            if (description != null && !description.isEmpty()) {
                text.append(" desc=").append(description);
            }
            text.append('\n');
            return text.toString();
        } catch (Throwable t) {
            return "";
        }
    }

    private static String reasonName(int reason) {
        switch (reason) {
            case ApplicationExitInfo.REASON_EXIT_SELF:
                return "EXIT_SELF";
            case ApplicationExitInfo.REASON_SIGNALED:
                return "SIGNALED";
            case ApplicationExitInfo.REASON_LOW_MEMORY:
                return "LOW_MEMORY";
            case ApplicationExitInfo.REASON_CRASH:
                return "CRASH";
            case ApplicationExitInfo.REASON_CRASH_NATIVE:
                return "CRASH_NATIVE";
            case ApplicationExitInfo.REASON_ANR:
                return "ANR";
            case ApplicationExitInfo.REASON_INITIALIZATION_FAILURE:
                return "INITIALIZATION_FAILURE";
            case ApplicationExitInfo.REASON_PERMISSION_CHANGE:
                return "PERMISSION_CHANGE";
            case ApplicationExitInfo.REASON_EXCESSIVE_RESOURCE_USAGE:
                return "EXCESSIVE_RESOURCE_USAGE";
            case ApplicationExitInfo.REASON_USER_REQUESTED:
                return "USER_REQUESTED";
            case ApplicationExitInfo.REASON_USER_STOPPED:
                return "USER_STOPPED";
            case ApplicationExitInfo.REASON_DEPENDENCY_DIED:
                return "DEPENDENCY_DIED";
            case ApplicationExitInfo.REASON_OTHER:
                return "OTHER_KILLS_BY_SYSTEM";
            case ApplicationExitInfo.REASON_UNKNOWN:
                return "UNKNOWN";
            default:
                return "REASON_" + reason;
        }
    }
}
