package com.aaaa5458.icloudgallery;

import android.content.Context;
import android.net.ConnectivityManager;
import android.net.Network;
import android.net.NetworkCapabilities;
import android.os.BatteryManager;
import android.os.Build;
import android.os.PowerManager;
import android.util.Log;

import androidx.work.Worker;
import androidx.work.WorkerParameters;

import com.chaquo.python.Python;
import com.chaquo.python.android.AndroidPlatform;

/**
 * Periodic worker that decides whether an automatic sync may run and, if so,
 * hands off to the Python engine.
 *
 * The policy (Wi-Fi-only / charging-only / interval) lives in Python
 * (igsync.scheduler) so the periodic worker, the boot receiver and a manual
 * tap all get the same answer. This worker only gathers the device state the
 * policy needs - network metering and charging - and reports the decision.
 *
 * Long transfers stay in {@link SyncService} (foreground service); this worker
 * is the trigger, not the transport.
 */
public class SyncWorker extends Worker {

    private static final String TAG = "igsync-worker";

    public SyncWorker(Context context, WorkerParameters params) {
        super(context, params);
    }

    @Override
    public Result doWork() {
        Context ctx = getApplicationContext();
        boolean onUnmetered = isOnUnmetered(ctx);
        boolean charging = isCharging(ctx);
        Log.i(TAG, "auto sync tick: unmetered=" + onUnmetered + " charging=" + charging);

        try {
            System.loadLibrary("ffi");
        } catch (Throwable ignored) {
            // Same as SyncService: pre-load libffi for cffi.
        }
        if (!Python.isStarted()) {
            Python.start(new AndroidPlatform(ctx));
        }
        Python python = Python.getInstance();

        // Ask the Python policy whether this tick may run. Returns a dict-like
        // with allowed / reason; only the decision is used here.
        Object decision = python.getModule("igsync_app")
                .callAttr("auto_sync_allowed", onUnmetered, charging);

        String text = String.valueOf(decision);
        Log.i(TAG, "policy: " + text);
        if (text.contains("allowed=False")) {
            return Result.success();  // constraint not met, not an error
        }

        // Constraints satisfied: start the foreground sync service, which owns
        // the notification and keeps the engine alive for the transfer.
        try {
            python.getModule("igsync_app").callAttr("maybe_auto_start");
        } catch (Throwable t) {
            Log.w(TAG, "auto start failed", t);
            return Result.retry();
        }
        return Result.success();
    }

    /** True when the active network is unmetered (Wi-Fi / ethernet). */
    static boolean isOnUnmetered(Context ctx) {
        ConnectivityManager cm =
                (ConnectivityManager) ctx.getSystemService(Context.CONNECTIVITY_SERVICE);
        if (cm == null) {
            return false;
        }
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.M) {
            Network network = cm.getActiveNetwork();
            if (network == null) {
                return false;
            }
            NetworkCapabilities caps = cm.getNetworkCapabilities(network);
            if (caps == null) {
                return false;
            }
            // NOT_METERED = Wi-Fi / 以太网等不计费网络，正是「仅 Wi-Fi」要的语义；
            // 同时要求可用且已联网，避免连上没有互联网的 Wi-Fi 时误判为可同步
            return caps.hasCapability(NetworkCapabilities.NET_CAPABILITY_NOT_METERED)
                    && caps.hasCapability(NetworkCapabilities.NET_CAPABILITY_INTERNET)
                    && caps.hasCapability(NetworkCapabilities.NET_CAPABILITY_VALIDATED);
        }
        return false;
    }

    /** True when the device is on AC or USB power. */
    static boolean isCharging(Context ctx) {
        BatteryManager bm =
                (BatteryManager) ctx.getSystemService(Context.BATTERY_SERVICE);
        if (bm == null) {
            return false;
        }
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.M) {
            return bm.isCharging();
        }
        PowerManager pm = (PowerManager) ctx.getSystemService(Context.POWER_SERVICE);
        return pm != null && pm.isInteractive();
    }
}
