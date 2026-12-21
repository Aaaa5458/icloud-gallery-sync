package com.aaaa5458.icloudgallery;

import android.content.Context;
import android.util.Log;

import com.chaquo.python.PyObject;
import com.chaquo.python.Python;
import com.chaquo.python.android.AndroidPlatform;

/**
 * Java ↔ Python (Chaquopy) 统一调用门面。
 *
 * Activity / Service / Worker 只调用这里的语义化方法，不再各自散落
 * {@code Python.getInstance().getModule("igsync_app").callAttr(...)}：
 * libffi 预加载、Python 运行时初始化、异常隔离与日志格式集中在一处，
 * 后续新增原生能力也通过这一层扩展。
 *
 * 线程约定：Chaquopy 调用可在 UI、前台服务轮询线程或 WorkManager 工作线程执行；
 * 若结果需要更新界面，由调用方自行切回主线程。
 */
public final class PyBridge {

    private static final String TAG = "igsync.bridge";
    private static final String MODULE = "igsync_app";
    private static volatile boolean ffiLoaded = false;

    private PyBridge() {
    }

    /** 幂等初始化 Python 运行时，始终绑定 Application Context，避免持有 Activity。 */
    public static synchronized boolean ensureStarted(Context ctx) {
        if (!ffiLoaded) {
            // cffi 的 _cffi_backend.so 从 files/ 加载，依赖 libffi.so；
            // 状态回填到 MainActivity 的静态字段，供 Python /api/status 自检读取
            MainActivity.nativeLibDir = ctx.getApplicationInfo().nativeLibraryDir;
            try {
                System.loadLibrary("ffi");
                MainActivity.libffiStatus = "已加载";
                MainActivity.libffiDetail = "System.loadLibrary(\"ffi\") 成功";
                Log.i(TAG, "libffi preloaded ok from " + MainActivity.nativeLibDir);
            } catch (Throwable error) {
                MainActivity.libffiStatus = "加载失败";
                MainActivity.libffiDetail = String.valueOf(error);
                Log.e(TAG, "libffi preload failed: " + error, error);
            }
            ffiLoaded = true;
        }
        try {
            if (!Python.isStarted()) {
                Python.start(new AndroidPlatform(ctx.getApplicationContext()));
            }
            return Python.getInstance() != null;
        } catch (Throwable error) {
            Log.e(TAG, "Python runtime start failed", error);
            return false;
        }
    }

    private static PyObject module(Context ctx) {
        if (!ensureStarted(ctx)) {
            return null;
        }
        return Python.getInstance().getModule(MODULE);
    }

    private static PyObject invoke(Context ctx, String name, Object... args) {
        PyObject mod = module(ctx);
        if (mod == null) {
            return null;
        }
        try {
            return mod.callAttr(name, args);
        } catch (Throwable error) {
            Log.w(TAG, "engine call " + name + " failed: " + error);
            return null;
        }
    }

    public static String callString(Context ctx, String name, Object... args) {
        PyObject result = invoke(ctx, name, args);
        return result == null ? "" : String.valueOf(result);
    }

    public static boolean callBool(Context ctx, String name, Object... args) {
        PyObject result = invoke(ctx, name, args);
        return result != null && result.toBoolean();
    }

    public static void callVoid(Context ctx, String name, Object... args) {
        invoke(ctx, name, args);
    }

    /** 启动/获取本地 Dashboard 地址，同时确保自动同步调度按配置对齐。 */
    public static String startEngine(Context ctx) {
        return callString(ctx, "start", ctx.getApplicationContext());
    }

    /** 自动同步周期 tick 时按需拉起传输；返回 false 表示调用异常，可重试。 */
    public static boolean maybeAutoStart(Context ctx) {
        return invoke(ctx, "maybe_auto_start") != null;
    }

    /** 停止当前传输并注销自动同步周期任务（用户主动停止 / 通知栏停止）。 */
    public static void stopSync(Context ctx) {
        callVoid(ctx, "stop_sync");
    }

    /** 只停止传输、保留周期任务（Android 15 dataSync 前台服务超时收尾用）。 */
    public static void stopTransfersOnly(Context ctx) {
        callVoid(ctx, "stop_transfers_only");
    }

    /** 通知栏每秒轮询的实时进度 JSON。 */
    public static String notificationState(Context ctx) {
        return callString(ctx, "notification_state");
    }

    /** 自动同步策略判定，返回形如 {'allowed': True, 'reason': ...} 的字符串。 */
    public static String autoSyncAllowed(Context ctx, boolean onUnmetered, boolean charging) {
        return callString(ctx, "auto_sync_allowed", onUnmetered, charging);
    }
}
