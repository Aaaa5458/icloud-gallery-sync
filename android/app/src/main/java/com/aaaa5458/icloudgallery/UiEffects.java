package com.aaaa5458.icloudgallery;

import android.content.Context;
import android.os.Build;
import android.provider.Settings;
import android.view.HapticFeedbackConstants;
import android.view.View;
import android.view.animation.DecelerateInterpolator;

/**
 * 原生 UI 动效与触觉反馈的统一入口。
 *
 * 对照 Android 官方 ViewPropertyAnimator / HapticFeedbackConstants 规范：
 * 用属性动画而非布局动画处理淡入与位移，尊重系统的「动画时长缩放」无障碍设置，
 * 系统关闭动画时直接切换、不引入等待，保证低配设备与无障碍场景下依然顺滑。
 */
public final class UiEffects {

    private static final int DEFAULT_DURATION_MS = 220;

    private UiEffects() {
    }

    /** 系统动画时长缩放（0 表示关闭动画或用户偏好减少动效）。 */
    public static float motionScale(Context ctx) {
        try {
            return Settings.Global.getFloat(
                    ctx.getContentResolver(), Settings.Global.ANIMATOR_DURATION_SCALE, 1f);
        } catch (Throwable ignored) {
            return 1f;
        }
    }

    public static boolean motionEnabled(Context ctx) {
        return motionScale(ctx) > 0.01f;
    }

    /** 轻量淡入上浮：权限页首次出现、WebView 出现时复用。 */
    public static void fadeIn(View view, int durationMs) {
        if (view == null) {
            return;
        }
        int dur = scaled(view.getContext(), durationMs);
        if (dur == 0) {
            view.setAlpha(1f);
            view.setTranslationY(0f);
            return;
        }
        view.setAlpha(0f);
        view.setTranslationY(12f);
        view.animate()
                .alpha(1f)
                .translationY(0f)
                .setDuration(dur)
                .setInterpolator(new DecelerateInterpolator())
                .start();
    }

    /**
     * 权限页 → Dashboard 的交叉过渡；hide 已隐藏时直接淡入 show。
     * onShown 立即执行，让本地 Dashboard 在淡入期间并行加载。
     */
    public static void fadeSwap(View hide, View show, Runnable onShown) {
        if (show == null) {
            if (onShown != null) {
                onShown.run();
            }
            return;
        }
        Context ctx = show.getContext();
        int dur = scaled(ctx, DEFAULT_DURATION_MS);
        if (dur == 0) {
            if (hide != null) {
                hide.setVisibility(View.GONE);
            }
            show.setVisibility(View.VISIBLE);
            show.setAlpha(1f);
            show.setTranslationY(0f);
            if (onShown != null) {
                onShown.run();
            }
            return;
        }
        if (onShown != null) {
            onShown.run();
        }
        // 无论权限页当前是否可见，都要先把目标视图显出来，
        // 否则 GONE 的 WebView 即使 alpha 动画到 1 也仍是空白页
        show.setVisibility(View.VISIBLE);
        if (hide != null && hide.getVisibility() == View.VISIBLE) {
            hide.animate()
                    .alpha(0f)
                    .translationY(-8f)
                    .setDuration(Math.max(1, dur / 2))
                    .withEndAction(() -> {
                        hide.setVisibility(View.GONE);
                        hide.setAlpha(1f);
                        hide.setTranslationY(0f);
                    })
                    .start();
        }
        fadeIn(show, DEFAULT_DURATION_MS);
    }

    /** 轻量触觉反馈：确认操作用 CONFIRM（API 30+），其余用 VIRTUAL_KEY。 */
    public static void haptic(View view, boolean confirm) {
        if (view == null) {
            return;
        }
        try {
            int effect = (confirm && Build.VERSION.SDK_INT >= Build.VERSION_CODES.R)
                    ? HapticFeedbackConstants.CONFIRM
                    : HapticFeedbackConstants.VIRTUAL_KEY;
            view.performHapticFeedback(effect);
        } catch (Throwable ignored) {
            // 硬件不支持或用户关闭触觉反馈时静默跳过
        }
    }

    private static int scaled(Context ctx, int durationMs) {
        return motionEnabled(ctx)
                ? Math.max(1, Math.round(durationMs * motionScale(ctx)))
                : 0;
    }
}
