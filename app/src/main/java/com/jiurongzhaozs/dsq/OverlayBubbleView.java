package com.jiurongzhaozs.dsq;

import android.content.Context;
import android.graphics.Canvas;
import android.graphics.LinearGradient;
import android.graphics.Paint;
import android.graphics.RadialGradient;
import android.graphics.Shader;
import android.graphics.Typeface;
import android.view.View;

/** Drawn floating ball: soft gradient, glass highlight, ring and bold label. */
final class OverlayBubbleView extends View {
    private int color = 0xFF4F8CFF;
    private String label = "D";
    private float alpha = 1f;

    OverlayBubbleView(Context context) {
        super(context);
        setWillNotDraw(false);
    }

    void setStyle(int color, String label, float alpha) {
        this.color = color;
        this.label = (label == null || label.isEmpty()) ? "D" : label;
        this.alpha = Math.max(0f, Math.min(1f, alpha));
        invalidate();
    }

    private static int blend(int from, int to, float amount) {
        float inv = 1f - amount;
        int a = Math.round(((from >>> 24) & 0xFF) * inv + ((to >>> 24) & 0xFF) * amount);
        int r = Math.round(((from >>> 16) & 0xFF) * inv + ((to >>> 16) & 0xFF) * amount);
        int g = Math.round(((from >>> 8) & 0xFF) * inv + ((to >>> 8) & 0xFF) * amount);
        int b = Math.round((from & 0xFF) * inv + (to & 0xFF) * amount);
        return (a << 24) | (r << 16) | (g << 8) | b;
    }

    private static int withAlpha(int color, int alpha) {
        return (color & 0x00FFFFFF) | ((alpha & 0xFF) << 24);
    }

    @Override
    protected void onDraw(Canvas canvas) {
        super.onDraw(canvas);
        int width = getWidth();
        int height = getHeight();
        if (width <= 0 || height <= 0) {
            return;
        }
        float size = Math.min(width, height);
        float cx = width / 2f;
        float cy = height / 2f;
        float radius = size / 2f - size * 0.045f;
        int alphaInt = Math.round(alpha * 255f);
        if (alphaInt <= 0) {
            return;
        }

        int light = withAlpha(blend(color, 0xFFFFFFFF, 0.30f), alphaInt);
        int dark = withAlpha(blend(color, 0xFF000000, 0.30f), alphaInt);
        Paint body = new Paint(Paint.ANTI_ALIAS_FLAG);
        body.setShader(new LinearGradient(cx - radius, cy - radius,
                cx + radius, cy + radius, light, dark, Shader.TileMode.CLAMP));
        canvas.drawCircle(cx, cy, radius, body);

        // soft glass highlight on the upper-left dome
        Paint gloss = new Paint(Paint.ANTI_ALIAS_FLAG);
        gloss.setShader(new RadialGradient(cx - radius * 0.32f, cy - radius * 0.44f,
                radius * 0.92f,
                new int[]{withAlpha(0xFFFFFFFF, Math.round(alpha * 0x70)),
                        withAlpha(0xFFFFFFFF, 0)},
                new float[]{0f, 1f}, Shader.TileMode.CLAMP));
        canvas.drawCircle(cx, cy, radius, gloss);

        // rim light
        Paint ring = new Paint(Paint.ANTI_ALIAS_FLAG);
        ring.setStyle(Paint.Style.STROKE);
        ring.setStrokeWidth(Math.max(1.2f, radius * 0.065f));
        ring.setColor(withAlpha(0xFFFFFFFF, Math.round(alpha * 0x66)));
        canvas.drawCircle(cx, cy, radius - ring.getStrokeWidth() / 2f, ring);

        // label
        String text = label;
        int len = text.length();
        float ratio = len <= 1 ? 1.02f : (len == 2 ? 0.76f : 0.86f);
        Paint textPaint = new Paint(Paint.ANTI_ALIAS_FLAG);
        textPaint.setColor(withAlpha(0xFFFFFFFF, alphaInt));
        textPaint.setTextAlign(Paint.Align.CENTER);
        textPaint.setTypeface(Typeface.create("sans-serif", Typeface.BOLD));
        textPaint.setTextSize(radius * ratio);
        float maxWidth = radius * 1.55f;
        float measured = textPaint.measureText(text);
        if (measured > maxWidth && measured > 0) {
            textPaint.setTextSize(textPaint.getTextSize() * (maxWidth / measured));
        }
        Paint.FontMetrics fm = textPaint.getFontMetrics();
        float baseline = cy - (fm.ascent + fm.descent) / 2f;
        canvas.drawText(text, cx, baseline, textPaint);
    }
}
