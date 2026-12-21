package com.aaaa5458.icloudgallery;

import android.content.Context;
import android.util.Log;

import androidx.work.Constraints;
import androidx.work.ExistingPeriodicWorkPolicy;
import androidx.work.NetworkType;
import androidx.work.PeriodicWorkRequest;
import androidx.work.WorkManager;

import java.util.concurrent.TimeUnit;

/**
 * Owns the periodic auto-sync schedule (#3).
 *
 * WorkManager handles process death and Doze; the constraints here are the
 * coarse device-level ones (unmetered network, battery not low) and the finer
 * per-user switches (Wi-Fi-only / charging-only / interval) are applied by
 * {@link SyncWorker} through the Python policy.
 *
 * Large transfers still run in {@link SyncService}; this only decides when a
 * run is allowed to start.
 */
public final class SyncScheduler {

    private static final String TAG = "igsync-scheduler";
    private static final String WORK_NAME = "igsync-auto-sync";

    private SyncScheduler() {
    }

    /**
     * Schedule (or reschedule) the periodic sync.
     *
     * @param intervalHours one of 6 / 12 / 24
     * @param wifiOnly      request an unmetered network constraint
     */
    public static void schedule(Context ctx, int intervalHours, boolean wifiOnly) {
        schedule(ctx, intervalHours, wifiOnly, false);
    }

    /**
     * Schedule with all three device-level constraints. Charging-only is a
     * WorkManager constraint too, so the system won't wake the app on every
     * interval just to have the Python policy reject it.
     */
    public static void schedule(
            Context ctx, int intervalHours, boolean wifiOnly, boolean chargingOnly) {
        long hours = (intervalHours == 6 || intervalHours == 12) ? intervalHours : 24;

        Constraints.Builder builder = new Constraints.Builder()
                .setRequiresBatteryNotLow(true)
                .setRequiresCharging(chargingOnly);
        if (wifiOnly) {
            builder.setRequiredNetworkType(NetworkType.UNMETERED);
        } else {
            builder.setRequiredNetworkType(NetworkType.CONNECTED);
        }

        PeriodicWorkRequest request = new PeriodicWorkRequest.Builder(
                SyncWorker.class, hours, TimeUnit.HOURS)
                .setConstraints(builder.build())
                .build();

        // REPLACE: interval / constraint changes must take effect immediately.
        WorkManager.getInstance(ctx)
                .enqueueUniquePeriodicWork(WORK_NAME, ExistingPeriodicWorkPolicy.REPLACE, request);
        Log.i(TAG, "scheduled: every " + hours + "h wifiOnly=" + wifiOnly
                + " chargingOnly=" + chargingOnly);
    }

    /**
     * Restore the periodic schedule after boot without overwriting the user's
     * configured interval/constraints (Python aligns them on engine start).
     * Android 15+ forbids launching a dataSync foreground service from
     * BOOT_COMPLETED, so WorkManager is the compliant way to resume auto-sync.
     */
    public static void scheduleOnBoot(Context ctx) {
        Constraints constraints = new Constraints.Builder()
                .setRequiredNetworkType(NetworkType.CONNECTED)
                .setRequiresBatteryNotLow(true)
                .build();
        PeriodicWorkRequest request = new PeriodicWorkRequest.Builder(
                SyncWorker.class, 24, TimeUnit.HOURS)
                .setConstraints(constraints)
                .build();
        WorkManager.getInstance(ctx)
                .enqueueUniquePeriodicWork(WORK_NAME, ExistingPeriodicWorkPolicy.KEEP, request);
        Log.i(TAG, "boot: periodic schedule ensured (KEEP existing)");
    }

    /** Cancel auto-sync entirely (switch off, logout). */
    public static void cancel(Context ctx) {
        WorkManager.getInstance(ctx).cancelUniqueWork(WORK_NAME);
        Log.i(TAG, "auto-sync cancelled");
    }

    /** True when a periodic schedule is currently registered. */
    public static boolean isScheduled(Context ctx) {
        try {
            return WorkManager.getInstance(ctx)
                    .getWorkInfosForUniqueWork(WORK_NAME).get().size() > 0;
        } catch (Exception e) {
            return false;
        }
    }
}
