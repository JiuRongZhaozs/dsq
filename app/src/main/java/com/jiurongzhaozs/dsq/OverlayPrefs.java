package com.jiurongzhaozs.dsq;

import android.content.Context;
import android.content.SharedPreferences;

/** Persistent appearance and behaviour preferences for the floating bubble. */
final class OverlayPrefs {
    private static final String FILE = "dsq_overlay";
    private static final String KEY_COLOR = "color_index";
    private static final String KEY_SIZE = "size_index";
    private static final String KEY_LABEL = "label_index";
    private static final String KEY_ALPHA = "alpha_percent";
    private static final String KEY_EDGE_SNAP = "edge_snap";
    private static final String KEY_HIDE_WHEN_OPEN = "hide_when_open";
    private static final String KEY_X = "bubble_x";
    private static final String KEY_Y = "bubble_y";

    static final int[] COLORS = {
            0xFF4F8CFF, 0xFF8B5CF6, 0xFF14B8A6,
            0xFFFB923C, 0xFFF472B6, 0xFF64748B
    };
    static final String[] COLOR_NAMES = {"海蓝", "靛紫", "青绿", "日落橙", "樱粉", "石墨"};
    static final String[] LABELS = {"D", "DS", "鲸"};
    static final int[] SIZES_DP = {44, 54, 64};
    static final String[] SIZE_NAMES = {"小", "中", "大"};
    static final int MIN_ALPHA = 40;
    static final int MAX_ALPHA = 100;
    static final int DEFAULT_COLOR_INDEX = 0;
    static final int DEFAULT_SIZE_INDEX = 1;
    static final int DEFAULT_LABEL_INDEX = 0;
    static final int DEFAULT_ALPHA = 100;
    static final boolean DEFAULT_EDGE_SNAP = true;
    static final boolean DEFAULT_HIDE_WHEN_OPEN = true;

    private OverlayPrefs() {
    }

    private static SharedPreferences sp(Context context) {
        return context.getApplicationContext()
                .getSharedPreferences(FILE, Context.MODE_PRIVATE);
    }

    private static int clamp(int value, int min, int max) {
        return Math.max(min, Math.min(max, value));
    }

    static int colorIndex(Context context) {
        return clamp(sp(context).getInt(KEY_COLOR, DEFAULT_COLOR_INDEX),
                0, COLORS.length - 1);
    }

    static void setColorIndex(Context context, int index) {
        sp(context).edit().putInt(KEY_COLOR,
                clamp(index, 0, COLORS.length - 1)).apply();
    }

    static int color(Context context) {
        return COLORS[colorIndex(context)];
    }

    static String colorName(Context context) {
        return COLOR_NAMES[colorIndex(context)];
    }

    static int sizeIndex(Context context) {
        return clamp(sp(context).getInt(KEY_SIZE, DEFAULT_SIZE_INDEX),
                0, SIZES_DP.length - 1);
    }

    static void setSizeIndex(Context context, int index) {
        sp(context).edit().putInt(KEY_SIZE,
                clamp(index, 0, SIZES_DP.length - 1)).apply();
    }

    static int sizeDp(Context context) {
        return SIZES_DP[sizeIndex(context)];
    }

    static String sizeName(Context context) {
        return SIZE_NAMES[sizeIndex(context)];
    }

    static int labelIndex(Context context) {
        return clamp(sp(context).getInt(KEY_LABEL, DEFAULT_LABEL_INDEX),
                0, LABELS.length - 1);
    }

    static void setLabelIndex(Context context, int index) {
        sp(context).edit().putInt(KEY_LABEL,
                clamp(index, 0, LABELS.length - 1)).apply();
    }

    static String label(Context context) {
        return LABELS[labelIndex(context)];
    }

    static int alphaPercent(Context context) {
        return clamp(sp(context).getInt(KEY_ALPHA, DEFAULT_ALPHA),
                MIN_ALPHA, MAX_ALPHA);
    }

    static void setAlphaPercent(Context context, int percent) {
        sp(context).edit().putInt(KEY_ALPHA,
                clamp(percent, MIN_ALPHA, MAX_ALPHA)).apply();
    }

    static float alpha(Context context) {
        return alphaPercent(context) / 100f;
    }

    static boolean edgeSnap(Context context) {
        return sp(context).getBoolean(KEY_EDGE_SNAP, DEFAULT_EDGE_SNAP);
    }

    static void setEdgeSnap(Context context, boolean value) {
        sp(context).edit().putBoolean(KEY_EDGE_SNAP, value).apply();
    }

    static boolean hideWhenOpen(Context context) {
        return sp(context).getBoolean(KEY_HIDE_WHEN_OPEN,
                DEFAULT_HIDE_WHEN_OPEN);
    }

    static void setHideWhenOpen(Context context, boolean value) {
        sp(context).edit().putBoolean(KEY_HIDE_WHEN_OPEN, value).apply();
    }

    static int bubbleX(Context context) {
        return sp(context).getInt(KEY_X, -1);
    }

    static int bubbleY(Context context) {
        return sp(context).getInt(KEY_Y, -1);
    }

    static void saveBubblePosition(Context context, int x, int y) {
        sp(context).edit().putInt(KEY_X, x).putInt(KEY_Y, y).apply();
    }

    static void resetBubblePosition(Context context) {
        sp(context).edit().remove(KEY_X).remove(KEY_Y).apply();
    }

    static void resetAll(Context context) {
        sp(context).edit().clear().apply();
    }
}
