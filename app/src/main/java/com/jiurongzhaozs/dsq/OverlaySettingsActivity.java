package com.jiurongzhaozs.dsq;

import android.app.Activity;
import android.content.Context;
import android.content.Intent;
import android.content.res.ColorStateList;
import android.graphics.Canvas;
import android.graphics.Color;
import android.graphics.LinearGradient;
import android.graphics.Paint;
import android.graphics.Path;
import android.graphics.Shader;
import android.graphics.Typeface;
import android.graphics.drawable.GradientDrawable;
import android.os.Bundle;
import android.util.TypedValue;
import android.view.Gravity;
import android.view.View;
import android.view.ViewGroup;
import android.widget.FrameLayout;
import android.widget.LinearLayout;
import android.widget.ScrollView;
import android.widget.SeekBar;
import android.widget.Switch;
import android.widget.TextView;
import android.widget.Toast;

import java.util.ArrayList;
import java.util.List;

/** Polished settings screen for the floating bubble (appearance + behaviour). */
public final class OverlaySettingsActivity extends Activity {
    private static final int BG_TOP = 0xFF091120;
    private static final int BG_BOTTOM = 0xFF0E1A2E;
    private static final int CARD_BG = 0xFF101C30;
    private static final int CARD_STROKE = 0xFF1E304B;
    private static final int TEXT_PRIMARY = 0xFFF2F6FC;
    private static final int TEXT_SECONDARY = 0xFF93A5C0;
    private static final int TEXT_MUTED = 0xFF7286A3;
    private static final int ACCENT = 0xFF4F8CFF;

    private int colorIndex;
    private int sizeIndex;
    private int labelIndex;
    private int alphaPercent;
    private boolean edgeSnap;
    private boolean hideWhenOpen;

    private OverlayBubbleView previewBubble;
    private TextView alphaValueView;
    private SeekBar alphaSeek;
    private final List<SwatchView> swatches = new ArrayList<>();
    private final List<TextView> sizeChips = new ArrayList<>();
    private final List<TextView> labelChips = new ArrayList<>();
    private Switch snapSwitch;
    private Switch hideSwitch;

    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);
        getWindow().setStatusBarColor(BG_TOP);
        getWindow().setNavigationBarColor(BG_TOP);
        getWindow().getDecorView().setSystemUiVisibility(0);
        loadPrefs();
        setContentView(buildContent());
        syncControls();
    }

    private void loadPrefs() {
        colorIndex = OverlayPrefs.colorIndex(this);
        sizeIndex = OverlayPrefs.sizeIndex(this);
        labelIndex = OverlayPrefs.labelIndex(this);
        alphaPercent = OverlayPrefs.alphaPercent(this);
        edgeSnap = OverlayPrefs.edgeSnap(this);
        hideWhenOpen = OverlayPrefs.hideWhenOpen(this);
    }

    private int dp(float value) {
        return Math.round(TypedValue.applyDimension(TypedValue.COMPLEX_UNIT_DIP,
                value, getResources().getDisplayMetrics()));
    }

    private GradientDrawable rounded(int fill, float radiusDp, int strokeColor) {
        GradientDrawable drawable = new GradientDrawable();
        drawable.setColor(fill);
        drawable.setCornerRadius(dp(radiusDp));
        if (strokeColor != 0) {
            drawable.setStroke(dp(1), strokeColor);
        }
        return drawable;
    }

    private View buildContent() {
        ScrollView scroll = new ScrollView(this);
        scroll.setFillViewport(true);
        scroll.setVerticalScrollBarEnabled(false);
        GradientDrawable bg = new GradientDrawable(
                GradientDrawable.Orientation.TL_BR,
                new int[]{BG_TOP, BG_BOTTOM});
        scroll.setBackground(bg);

        LinearLayout content = new LinearLayout(this);
        content.setOrientation(LinearLayout.VERTICAL);
        content.setPadding(dp(18), dp(10), dp(18), dp(28));
        scroll.addView(content, new ScrollView.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT));

        content.addView(buildHeader());
        LinearLayout.LayoutParams previewParams = new LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, dp(156));
        previewParams.setMargins(0, dp(14), 0, 0);
        content.addView(buildPreviewCard(), previewParams);
        content.addView(sectionLabel("外观"), marginParams(4, 18, 0, 8));
        content.addView(buildAppearanceCard());
        content.addView(sectionLabel("交互"), marginParams(4, 18, 0, 8));
        content.addView(buildInteractionCard());
        content.addView(buildDoneButton(), marginParams(0, 20, 0, 0));

        TextView footer = new TextView(this);
        footer.setText("悬浮窗拖到屏幕最左/最右侧松手会自动收成悬浮球，点悬浮球回到悬浮窗；长按悬浮球也可打开此页 · 设置即时生效");
        footer.setTextColor(TEXT_MUTED);
        footer.setTextSize(11);
        footer.setGravity(Gravity.CENTER);
        content.addView(footer, marginParams(0, 14, 0, 0));
        return scroll;
    }

    private LinearLayout.LayoutParams marginParams(int left, int top, int right, int bottom) {
        LinearLayout.LayoutParams params = new LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT);
        params.setMargins(dp(left), dp(top), dp(right), dp(bottom));
        return params;
    }

    private View buildHeader() {
        LinearLayout header = new LinearLayout(this);
        header.setOrientation(LinearLayout.HORIZONTAL);
        header.setGravity(Gravity.CENTER_VERTICAL);

        TextView back = new TextView(this);
        back.setText("←");
        back.setTextColor(TEXT_PRIMARY);
        back.setTextSize(20);
        back.setGravity(Gravity.CENTER);
        back.setBackground(rounded(0xFF18253C, 14, 0xFF2A3B57));
        back.setContentDescription("返回");
        back.setOnClickListener(v -> finish());
        header.addView(back, new LinearLayout.LayoutParams(dp(42), dp(42)));

        LinearLayout titles = new LinearLayout(this);
        titles.setOrientation(LinearLayout.VERTICAL);
        titles.setPadding(dp(12), 0, 0, 0);
        TextView title = new TextView(this);
        title.setText("悬浮球设置");
        title.setTextColor(TEXT_PRIMARY);
        title.setTextSize(23);
        title.setTypeface(Typeface.create("sans-serif-medium", Typeface.NORMAL));
        titles.addView(title);
        TextView subtitle = new TextView(this);
        subtitle.setText("外观与手感，随你调整");
        subtitle.setTextColor(TEXT_SECONDARY);
        subtitle.setTextSize(12);
        subtitle.setPadding(0, dp(3), 0, 0);
        titles.addView(subtitle);
        header.addView(titles, new LinearLayout.LayoutParams(0,
                ViewGroup.LayoutParams.WRAP_CONTENT, 1f));

        TextView reset = new TextView(this);
        reset.setText("恢复默认");
        reset.setTextColor(ACCENT);
        reset.setTextSize(12);
        reset.setPadding(dp(8), dp(8), dp(4), dp(8));
        reset.setOnClickListener(v -> resetAll());
        header.addView(reset);
        return header;
    }

    private View buildPreviewCard() {
        FrameLayout card = new FrameLayout(this);
        GradientDrawable cardBg = new GradientDrawable(
                GradientDrawable.Orientation.TL_BR,
                new int[]{0xFF1A2A45, 0xFF101B2F});
        cardBg.setCornerRadius(dp(24));
        cardBg.setStroke(dp(1), 0xFF263A59);
        card.setBackground(cardBg);
        card.setClipToOutline(true);
        card.setPadding(dp(14), dp(14), dp(14), dp(14));

        // decorative soft halo behind the bubble
        View halo = new View(this);
        GradientDrawable haloBg = new GradientDrawable();
        haloBg.setShape(GradientDrawable.OVAL);
        haloBg.setGradientType(GradientDrawable.RADIAL_GRADIENT);
        haloBg.setColors(new int[]{0x334F8CFF, 0x004F8CFF});
        haloBg.setGradientRadius(dp(120));
        halo.setBackground(haloBg);
        FrameLayout.LayoutParams haloParams = new FrameLayout.LayoutParams(
                dp(210), dp(210));
        haloParams.gravity = Gravity.CENTER;
        card.addView(halo, haloParams);

        previewBubble = new OverlayBubbleView(this);
        FrameLayout.LayoutParams bubbleParams = new FrameLayout.LayoutParams(
                dp(76), dp(76));
        bubbleParams.gravity = Gravity.CENTER;
        card.addView(previewBubble, bubbleParams);

        TextView badge = new TextView(this);
        badge.setText("实时预览");
        badge.setTextColor(0xFFB8C9E4);
        badge.setTextSize(11);
        badge.setPadding(dp(2), dp(2), dp(2), dp(2));
        FrameLayout.LayoutParams badgeParams = new FrameLayout.LayoutParams(
                ViewGroup.LayoutParams.WRAP_CONTENT,
                ViewGroup.LayoutParams.WRAP_CONTENT);
        badgeParams.gravity = Gravity.BOTTOM | Gravity.START;
        card.addView(badge, badgeParams);

        return card;
    }

    private TextView sectionLabel(String text) {
        TextView label = new TextView(this);
        label.setText(text);
        label.setTextColor(TEXT_MUTED);
        label.setTextSize(12);
        label.setLetterSpacing(0.12f);
        label.setPadding(dp(4), 0, 0, 0);
        return label;
    }

    private LinearLayout buildAppearanceCard() {
        LinearLayout card = new LinearLayout(this);
        card.setOrientation(LinearLayout.VERTICAL);
        card.setBackground(rounded(CARD_BG, 22, CARD_STROKE));
        card.setPadding(dp(16), dp(6), dp(16), dp(10));

        // color
        card.addView(rowLabel("颜色", null));
        LinearLayout swatchRow = new LinearLayout(this);
        swatchRow.setOrientation(LinearLayout.HORIZONTAL);
        swatchRow.setGravity(Gravity.CENTER_VERTICAL);
        swatchRow.setPadding(0, dp(2), 0, dp(10));
        for (int i = 0; i < OverlayPrefs.COLORS.length; i++) {
            final int index = i;
            SwatchView swatch = new SwatchView(this, OverlayPrefs.COLORS[i],
                    OverlayPrefs.COLOR_NAMES[i]);
            swatch.setOnClickListener(v -> {
                colorIndex = index;
                saveAndRefresh(false);
                syncControls();
            });
            LinearLayout.LayoutParams params = new LinearLayout.LayoutParams(
                    dp(36), dp(36));
            params.rightMargin = dp(9);
            swatchRow.addView(swatch, params);
            swatches.add(swatch);
        }
        card.addView(swatchRow);
        card.addView(divider());

        // size
        LinearLayout sizeRow = new LinearLayout(this);
        sizeRow.setOrientation(LinearLayout.HORIZONTAL);
        sizeRow.setGravity(Gravity.CENTER_VERTICAL);
        sizeRow.setPadding(0, dp(10), 0, dp(10));
        sizeRow.addView(rowLabel("大小", null), new LinearLayout.LayoutParams(
                0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f));
        LinearLayout sizeChipsRow = new LinearLayout(this);
        sizeChipsRow.setOrientation(LinearLayout.HORIZONTAL);
        for (int i = 0; i < OverlayPrefs.SIZE_NAMES.length; i++) {
            final int index = i;
            TextView chip = makePill(OverlayPrefs.SIZE_NAMES[i]);
            LinearLayout.LayoutParams params = new LinearLayout.LayoutParams(
                    ViewGroup.LayoutParams.WRAP_CONTENT, dp(34));
            params.leftMargin = dp(8);
            chip.setOnClickListener(v -> {
                sizeIndex = index;
                saveAndRefresh(false);
                syncControls();
            });
            sizeChipsRow.addView(chip, params);
            sizeChips.add(chip);
        }
        sizeRow.addView(sizeChipsRow);
        card.addView(sizeRow);
        card.addView(divider());

        // alpha
        LinearLayout alphaHeader = new LinearLayout(this);
        alphaHeader.setOrientation(LinearLayout.HORIZONTAL);
        alphaHeader.setGravity(Gravity.CENTER_VERTICAL);
        alphaHeader.setPadding(0, dp(10), 0, 0);
        alphaHeader.addView(rowLabel("透明度", null), new LinearLayout.LayoutParams(
                0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f));
        alphaValueView = new TextView(this);
        alphaValueView.setTextColor(ACCENT);
        alphaValueView.setTextSize(12);
        alphaHeader.addView(alphaValueView);
        card.addView(alphaHeader);

        SeekBar seek = new SeekBar(this);
        alphaSeek = seek;
        seek.setMax(OverlayPrefs.MAX_ALPHA - OverlayPrefs.MIN_ALPHA);
        seek.setProgress(alphaPercent - OverlayPrefs.MIN_ALPHA);
        seek.setProgressTintList(ColorStateList.valueOf(ACCENT));
        seek.setThumbTintList(ColorStateList.valueOf(0xFFFFFFFF));
        seek.setProgressBackgroundTintList(ColorStateList.valueOf(0xFF263650));
        seek.setPadding(0, dp(4), 0, dp(6));
        seek.setOnSeekBarChangeListener(new SeekBar.OnSeekBarChangeListener() {
            @Override
            public void onProgressChanged(SeekBar bar, int progress, boolean fromUser) {
                alphaPercent = OverlayPrefs.MIN_ALPHA + progress;
                OverlayPrefs.setAlphaPercent(OverlaySettingsActivity.this, alphaPercent);
                alphaValueView.setText(alphaPercent + "%");
                updatePreview();
            }

            @Override
            public void onStartTrackingTouch(SeekBar bar) {
            }

            @Override
            public void onStopTrackingTouch(SeekBar bar) {
                notifyOverlay(false);
            }
        });
        card.addView(seek);
        card.addView(divider());

        // label
        LinearLayout labelRow = new LinearLayout(this);
        labelRow.setOrientation(LinearLayout.HORIZONTAL);
        labelRow.setGravity(Gravity.CENTER_VERTICAL);
        labelRow.setPadding(0, dp(10), 0, dp(10));
        labelRow.addView(rowLabel("显示文字", null), new LinearLayout.LayoutParams(
                0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f));
        LinearLayout labelChipsRow = new LinearLayout(this);
        labelChipsRow.setOrientation(LinearLayout.HORIZONTAL);
        for (int i = 0; i < OverlayPrefs.LABELS.length; i++) {
            final int index = i;
            TextView chip = makePill(OverlayPrefs.LABELS[i]);
            LinearLayout.LayoutParams params = new LinearLayout.LayoutParams(
                    ViewGroup.LayoutParams.WRAP_CONTENT, dp(34));
            params.leftMargin = dp(8);
            chip.setOnClickListener(v -> {
                labelIndex = index;
                saveAndRefresh(false);
                syncControls();
            });
            labelChipsRow.addView(chip, params);
            labelChips.add(chip);
        }
        labelRow.addView(labelChipsRow);
        card.addView(labelRow);
        return card;
    }

    private LinearLayout buildInteractionCard() {
        LinearLayout card = new LinearLayout(this);
        card.setOrientation(LinearLayout.VERTICAL);
        card.setBackground(rounded(CARD_BG, 22, CARD_STROKE));
        card.setPadding(dp(16), dp(4), dp(16), dp(6));

        snapSwitch = new Switch(this);
        styleSwitch(snapSwitch);
        snapSwitch.setChecked(edgeSnap);
        snapSwitch.setOnCheckedChangeListener((buttonView, isChecked) -> {
            edgeSnap = isChecked;
            saveAndRefresh(false);
        });
        card.addView(switchRow("拖动后自动贴边", "松手后自动吸附到屏幕左右边缘",
                snapSwitch));
        card.addView(divider());

        hideSwitch = new Switch(this);
        styleSwitch(hideSwitch);
        hideSwitch.setChecked(hideWhenOpen);
        hideSwitch.setOnCheckedChangeListener((buttonView, isChecked) -> {
            hideWhenOpen = isChecked;
            saveAndRefresh(false);
        });
        card.addView(switchRow("打开窗口时隐藏悬浮球",
                "关闭后，悬浮球会保留在窗口旁边", hideSwitch));
        card.addView(divider());

        LinearLayout resetPosition = actionRow("重置悬浮球位置", "回到默认位置",
                false);
        resetPosition.setOnClickListener(v -> {
            OverlayPrefs.resetBubblePosition(this);
            notifyOverlay(true);
            Toast.makeText(this, "已重置悬浮球位置", Toast.LENGTH_SHORT).show();
        });
        card.addView(resetPosition);
        card.addView(divider());

        LinearLayout resetAllRow = actionRow("恢复默认设置", "颜色、大小、透明度全部还原",
                true);
        resetAllRow.setOnClickListener(v -> resetAll());
        card.addView(resetAllRow);
        return card;
    }

    private void styleSwitch(Switch sw) {
        sw.setShowText(false);
        sw.setThumbTintList(new ColorStateList(
                new int[][]{{android.R.attr.state_checked}, {}},
                new int[]{0xFFFFFFFF, 0xFF93A6C4}));
        sw.setTrackTintList(new ColorStateList(
                new int[][]{{android.R.attr.state_checked}, {}},
                new int[]{ACCENT, 0xFF2A3B56}));
    }

    private View switchRow(String title, String subtitle, Switch sw) {
        LinearLayout row = new LinearLayout(this);
        row.setOrientation(LinearLayout.HORIZONTAL);
        row.setGravity(Gravity.CENTER_VERTICAL);
        row.setPadding(0, dp(11), 0, dp(11));
        LinearLayout texts = new LinearLayout(this);
        texts.setOrientation(LinearLayout.VERTICAL);
        TextView titleView = new TextView(this);
        titleView.setText(title);
        titleView.setTextColor(TEXT_PRIMARY);
        titleView.setTextSize(14);
        texts.addView(titleView);
        TextView subtitleView = new TextView(this);
        subtitleView.setText(subtitle);
        subtitleView.setTextColor(TEXT_SECONDARY);
        subtitleView.setTextSize(11);
        subtitleView.setPadding(0, dp(2), dp(8), 0);
        texts.addView(subtitleView);
        row.addView(texts, new LinearLayout.LayoutParams(0,
                ViewGroup.LayoutParams.WRAP_CONTENT, 1f));
        row.addView(sw);
        return row;
    }

    private LinearLayout actionRow(String title, String subtitle, boolean danger) {
        LinearLayout row = new LinearLayout(this);
        row.setOrientation(LinearLayout.HORIZONTAL);
        row.setGravity(Gravity.CENTER_VERTICAL);
        row.setPadding(0, dp(12), 0, dp(12));
        row.setClickable(true);
        row.setBackground(rounded(0x00000000, 12, 0));

        LinearLayout texts = new LinearLayout(this);
        texts.setOrientation(LinearLayout.VERTICAL);
        TextView titleView = new TextView(this);
        titleView.setText(title);
        titleView.setTextColor(danger ? 0xFFFF9B9B : TEXT_PRIMARY);
        titleView.setTextSize(14);
        texts.addView(titleView);
        TextView subtitleView = new TextView(this);
        subtitleView.setText(subtitle);
        subtitleView.setTextColor(TEXT_SECONDARY);
        subtitleView.setTextSize(11);
        subtitleView.setPadding(0, dp(2), 0, 0);
        texts.addView(subtitleView);
        row.addView(texts, new LinearLayout.LayoutParams(0,
                ViewGroup.LayoutParams.WRAP_CONTENT, 1f));
        TextView arrow = new TextView(this);
        arrow.setText("›");
        arrow.setTextColor(danger ? 0xFFFF9B9B : TEXT_MUTED);
        arrow.setTextSize(20);
        row.addView(arrow);
        return row;
    }

    private TextView rowLabel(String title, String value) {
        TextView view = new TextView(this);
        view.setText(title);
        view.setTextColor(TEXT_PRIMARY);
        view.setTextSize(14);
        return view;
    }

    private View divider() {
        View view = new View(this);
        view.setBackgroundColor(0xFF1B2A42);
        view.setLayoutParams(new LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, dp(1)));
        return view;
    }

    private TextView makePill(String text) {
        TextView chip = new TextView(this);
        chip.setText(text);
        chip.setTextSize(12);
        chip.setGravity(Gravity.CENTER);
        chip.setPadding(dp(16), 0, dp(16), 0);
        chip.setClickable(true);
        return chip;
    }

    private void stylePill(TextView chip, boolean selected) {
        GradientDrawable bg = new GradientDrawable();
        bg.setCornerRadius(dp(17));
        bg.setColor(selected ? 0x334F8CFF : 0xFF1A2942);
        bg.setStroke(dp(1), selected ? ACCENT : 0xFF2B3C58);
        chip.setBackground(bg);
        chip.setTextColor(selected ? 0xFFDCE7FF : 0xFFB6C4DB);
        chip.setTypeface(Typeface.create("sans-serif",
                selected ? Typeface.BOLD : Typeface.NORMAL));
    }

    private View buildDoneButton() {
        TextView done = new TextView(this);
        done.setText("完成");
        done.setTextColor(Color.WHITE);
        done.setTextSize(15);
        done.setTypeface(Typeface.create("sans-serif-medium", Typeface.NORMAL));
        done.setGravity(Gravity.CENTER);
        GradientDrawable bg = new GradientDrawable(
                GradientDrawable.Orientation.TL_BR,
                new int[]{0xFF5B9BFF, 0xFF3B74F0});
        bg.setCornerRadius(dp(16));
        done.setBackground(bg);
        done.setElevation(dp(4));
        done.setOnClickListener(v -> finish());
        done.setLayoutParams(new LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, dp(50)));
        return done;
    }

    private void syncControls() {
        for (int i = 0; i < swatches.size(); i++) {
            swatches.get(i).setChosen(i == colorIndex);
        }
        for (int i = 0; i < sizeChips.size(); i++) {
            stylePill(sizeChips.get(i), i == sizeIndex);
        }
        for (int i = 0; i < labelChips.size(); i++) {
            stylePill(labelChips.get(i), i == labelIndex);
        }
        if (snapSwitch != null) {
            snapSwitch.setChecked(edgeSnap);
        }
        if (hideSwitch != null) {
            hideSwitch.setChecked(hideWhenOpen);
        }
        if (alphaValueView != null) {
            alphaValueView.setText(alphaPercent + "%");
        }
        if (alphaSeek != null) {
            alphaSeek.setProgress(alphaPercent - OverlayPrefs.MIN_ALPHA);
        }
        updatePreview();
    }

    private void updatePreview() {
        if (previewBubble == null) {
            return;
        }
        previewBubble.setStyle(OverlayPrefs.COLORS[colorIndex],
                OverlayPrefs.LABELS[labelIndex], alphaPercent / 100f);
        int previewDp = sizeIndex == 0 ? 62 : (sizeIndex == 1 ? 76 : 92);
        ViewGroup.LayoutParams params = previewBubble.getLayoutParams();
        if (params != null && (params.width != dp(previewDp)
                || params.height != dp(previewDp))) {
            params.width = dp(previewDp);
            params.height = dp(previewDp);
            previewBubble.setLayoutParams(params);
        }
    }

    private void saveAndRefresh(boolean resetPosition) {
        OverlayPrefs.setColorIndex(this, colorIndex);
        OverlayPrefs.setSizeIndex(this, sizeIndex);
        OverlayPrefs.setLabelIndex(this, labelIndex);
        OverlayPrefs.setAlphaPercent(this, alphaPercent);
        OverlayPrefs.setEdgeSnap(this, edgeSnap);
        OverlayPrefs.setHideWhenOpen(this, hideWhenOpen);
        notifyOverlay(resetPosition);
    }

    private void notifyOverlay(boolean resetPosition) {
        if (!DshOverlayService.isActive()) {
            return;
        }
        try {
            Intent intent = new Intent(this, DshOverlayService.class)
                    .setAction(DshOverlayService.ACTION_REFRESH);
            if (resetPosition) {
                intent.putExtra(DshOverlayService.EXTRA_RESET_POSITION, true);
            }
            startService(intent);
        } catch (Throwable ignored) {
        }
    }

    private void resetAll() {
        OverlayPrefs.resetAll(this);
        loadPrefs();
        syncControls();
        notifyOverlay(true);
        Toast.makeText(this, "已恢复默认设置", Toast.LENGTH_SHORT).show();
    }

    private final class SwatchView extends View {
        private final int swatchColor;
        private final String name;
        private boolean selected;

        SwatchView(Context context, int swatchColor, String name) {
            super(context);
            this.swatchColor = swatchColor;
            this.name = name;
            setClickable(true);
            setContentDescription("颜色：" + name);
        }

        void setChosen(boolean value) {
            if (selected != value) {
                selected = value;
                invalidate();
            }
        }

        @Override
        protected void onDraw(Canvas canvas) {
            super.onDraw(canvas);
            float cx = getWidth() / 2f;
            float cy = getHeight() / 2f;
            float radius = Math.min(getWidth(), getHeight()) / 2f - dp(2);
            Paint paint = new Paint(Paint.ANTI_ALIAS_FLAG);
            if (selected) {
                paint.setStyle(Paint.Style.STROKE);
                paint.setStrokeWidth(dp(2));
                paint.setColor(0xFFFFFFFF);
                canvas.drawCircle(cx, cy, radius, paint);
                radius -= dp(4);
            }
            paint.setStyle(Paint.Style.FILL);
            paint.setColor(swatchColor);
            canvas.drawCircle(cx, cy, radius, paint);
            if (selected) {
                Paint check = new Paint(Paint.ANTI_ALIAS_FLAG);
                check.setStyle(Paint.Style.STROKE);
                check.setStrokeWidth(dp(2));
                check.setStrokeCap(Paint.Cap.ROUND);
                check.setStrokeJoin(Paint.Join.ROUND);
                check.setColor(0xFFFFFFFF);
                Path path = new Path();
                path.moveTo(cx - radius * 0.38f, cy + radius * 0.02f);
                path.lineTo(cx - radius * 0.08f, cy + radius * 0.32f);
                path.lineTo(cx + radius * 0.42f, cy - radius * 0.28f);
                canvas.drawPath(path, check);
            }
        }
    }
}
