package com.aaaa5458.icloudgallery;

import android.app.Notification;
import android.app.NotificationChannel;
import android.app.NotificationManager;
import android.app.PendingIntent;
import android.app.Service;
import android.content.BroadcastReceiver;
import android.content.Context;
import android.content.Intent;
import android.content.IntentFilter;
import android.content.pm.ServiceInfo;
import android.graphics.drawable.Icon;
import android.os.Build;
import android.os.Handler;
import android.os.HandlerThread;
import android.os.IBinder;
import android.os.PowerManager;
import android.util.Log;

import com.chaquo.python.PyObject;
import com.chaquo.python.Python;
import com.chaquo.python.android.AndroidPlatform;

import org.json.JSONObject;

import java.util.Locale;

/**
 * Foreground service that keeps the embedded Python sync engine alive and
 * mirrors its live upload/download progress into the notification shade.
 *
 * The actual work (scan, upload, download) runs inside Python; this service
 * owns the notification, keeps a partial wake lock while a transfer is active
 * (so screen-off background syncing is not throttled), and restarts the
 * engine after process death.
 */
public class SyncService extends Service {

    private static final String TAG = "igsync.service";
    public static final String CHANNEL_ID = "igsync_sync";
    /** 通知栏「停止同步」动作的本地广播，只在本进程内接收。 */
    public static final String ACTION_STOP = "com.aaaa5458.icloudgallery.STOP_SYNC";
    private static final int NOTIFY_ID = 1;
    private static final long POLL_MS = 1000L;

    private HandlerThread pollThread;
    private Handler pollHandler;
    private PowerManager.WakeLock wakeLock;
    private String lastNotifyKey = "";
    private BroadcastReceiver stopReceiver;

    private final Runnable pollRunnable = new Runnable() {
        @Override
        public void run() {
            refreshNotification();
            Handler handler = pollHandler;
            if (handler != null) {
                handler.postDelayed(this, POLL_MS);
            }
        }
    };

    @Override
    public void onCreate() {
        super.onCreate();
        createChannel();
        PowerManager pm = (PowerManager) getSystemService(POWER_SERVICE);
        if (pm != null) {
            wakeLock = pm.newWakeLock(
                    PowerManager.PARTIAL_WAKE_LOCK, "igsync:transfer");
            wakeLock.setReferenceCounted(false);
        }
        Notification initial = buildNotification(
                getString(R.string.notify_title),
                getString(R.string.notify_text),
                "", false, false, 0, 0);
        // Android 10+ 明确声明前台服务类型，与 Manifest 的 dataSync 对应
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
            startForeground(NOTIFY_ID, initial,
                    ServiceInfo.FOREGROUND_SERVICE_TYPE_DATA_SYNC);
        } else {
            startForeground(NOTIFY_ID, initial);
        }
        lastNotifyKey = notifyKey(
                getString(R.string.notify_title),
                getString(R.string.notify_text),
                "", false, false, 0, 0);

        // 通知栏「停止同步」按钮：动态注册、仅本应用可见的广播
        stopReceiver = new BroadcastReceiver() {
            @Override
            public void onReceive(Context context, Intent intent) {
                if (!ACTION_STOP.equals(intent.getAction())) {
                    return;
                }
                try {
                    Python python = Python.getInstance();
                    if (python != null) {
                        python.getModule("igsync_app").callAttr("stop_sync");
                    }
                } catch (Throwable error) {
                    Log.w(TAG, "stop from notification failed: " + error);
                }
            }
        };
        IntentFilter filter = new IntentFilter(ACTION_STOP);
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
            registerReceiver(stopReceiver, filter, Context.RECEIVER_NOT_EXPORTED);
        } else {
            registerReceiver(stopReceiver, filter);
        }

        pollThread = new HandlerThread("igsync-notify");
        pollThread.start();
        pollHandler = new Handler(pollThread.getLooper());
        // onStartCommand 里才启动 Python，稍等一拍再开始轮询
        pollHandler.postDelayed(pollRunnable, 1200L);
    }

    /**
     * Android 15 (API 35) 起，dataSync 前台服务在 24 小时内最多运行 6 小时，
     * 到时系统会回调此方法并只允许几秒内收尾；不调用 stopSelf() 会触发
     * RemoteServiceException 崩溃。这里立即停止传输、释放唤醒锁并结束服务，
     * 自动同步周期任务（WorkManager）不受影响，下个周期可继续。
     */
    @Override
    public void onTimeout(int startId, int reason) {
        Log.w(TAG, "dataSync foreground timeout (startId=" + startId
                + ", reason=" + reason + "), stopping gracefully");
        try {
            Python python = Python.getInstance();
            if (python != null) {
                python.getModule("igsync_app").callAttr("stop_transfers_only");
            }
        } catch (Throwable error) {
            Log.w(TAG, "stop transfers on timeout failed: " + error);
        }
        setTransferWakeLock(false);
        stopForeground(STOP_FOREGROUND_REMOVE);
        stopSelf(startId);
    }

    @Override
    public int onStartCommand(Intent intent, int flags, int startId) {
        try {
            System.loadLibrary("ffi");
        } catch (Throwable ignored) {
            // 同 MainActivity：为 cffi 预加载 libffi
        }
        try {
            if (!Python.isStarted()) {
                Python.start(new AndroidPlatform(this));
            }
            Python python = Python.getInstance();
            python.getModule("igsync_app")
                    .callAttr("start", getApplicationContext());
            python.getModule("igsync_app").callAttr("maybe_auto_start");
        } catch (Throwable error) {
            Log.e(TAG, "starting python engine failed", error);
        }
        return START_STICKY;
    }

    @Override
    public void onTaskRemoved(Intent rootIntent) {
        // Keep syncing after the user swipes the app away; restart if killed.
        try {
            Intent restart = new Intent(getApplicationContext(), SyncService.class);
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
                getApplicationContext().startForegroundService(restart);
            } else {
                getApplicationContext().startService(restart);
            }
        } catch (Throwable error) {
            Log.w(TAG, "restart after task removal failed", error);
        }
        super.onTaskRemoved(rootIntent);
    }

    @Override
    public void onDestroy() {
        if (pollHandler != null) {
            pollHandler.removeCallbacksAndMessages(null);
        }
        if (pollThread != null) {
            pollThread.quitSafely();
        }
        pollHandler = null;
        pollThread = null;
        if (stopReceiver != null) {
            try {
                unregisterReceiver(stopReceiver);
            } catch (Throwable ignored) {
                // 已经注销或从未注册
            }
            stopReceiver = null;
        }
        setTransferWakeLock(false);
        super.onDestroy();
    }

    @Override
    public IBinder onBind(Intent intent) {
        return null;
    }

    /** 每秒读一次 Python 侧进度，只在内容变化时更新通知。 */
    private void refreshNotification() {
        if (pollHandler == null) {
            return;
        }
        try {
            PyObject module = Python.getInstance().getModule("igsync_app");
            String raw = module.callAttr("notification_state").toString();
            if (raw == null || raw.isEmpty() || "{}".equals(raw)) {
                return;
            }
            JSONObject st = new JSONObject(raw);
            boolean busy = st.optBoolean("busy", false);
            String mode = st.optString("mode", "idle");
            String phase = st.optString("phase", "");
            boolean done = st.optBoolean("done", false);
            int current = st.optInt("current", 0);
            int total = st.optInt("total", 0);
            String filename = st.optString("filename", "");
            double speed = st.optDouble("speed_bps", 0.0);
            boolean hasError = !st.optString("last_error", "").isEmpty();

            String title = getString(R.string.notify_title);
            String text = getString(R.string.notify_text);
            String sub = "";
            boolean showProgress = false;
            boolean indeterminate = false;
            int max = 0;
            int value = 0;
            boolean transferring = false;

            if (busy && !done) {
                if ("upload".equals(phase) && total > 0) {
                    title = String.format(
                            Locale.US,
                            getString(R.string.notify_upload_title),
                            current, total);
                    text = filename.isEmpty()
                            ? getString(R.string.notify_uploading) : filename;
                    showProgress = true;
                    max = total;
                    value = clamp(current, 0, total);
                    transferring = true;
                } else if ("download".equals(phase) && total > 0) {
                    title = String.format(
                            Locale.US,
                            getString(R.string.notify_download_title),
                            current, total);
                    text = filename.isEmpty()
                            ? getString(R.string.notify_downloading) : filename;
                    sub = formatSpeed(speed);
                    showProgress = true;
                    max = total;
                    value = clamp(current, 0, total);
                    transferring = true;
                } else if ("scan".equals(phase)) {
                    title = getString(R.string.notify_scan_title);
                    text = filename.isEmpty()
                            ? getString(R.string.notify_scanning) : filename;
                    showProgress = true;
                    indeterminate = true;
                    transferring = true;
                } else if ("verify".equals(phase)) {
                    title = getString(R.string.notify_verify_title);
                    text = filename.isEmpty()
                            ? getString(R.string.notify_verifying) : filename;
                    showProgress = true;
                    indeterminate = true;
                    transferring = true;
                } else if ("upload".equals(phase) || "download".equals(phase)) {
                    // 已经开始该阶段但还没拿到总条目数
                    title = "upload".equals(phase)
                            ? "相镜 · 正在上传" : "相镜 · 正在下载";
                    text = filename.isEmpty()
                            ? getString(R.string.notify_preparing) : filename;
                    showProgress = true;
                    indeterminate = true;
                    transferring = true;
                }
            } else if (busy && "auto".equals(mode)) {
                text = getString(R.string.notify_auto_wait);
            } else if (!busy && hasError) {
                text = getString(R.string.notify_error_waiting);
            }

            setTransferWakeLock(transferring);

            String key = notifyKey(
                    title, text, sub, showProgress, indeterminate, max, value);
            if (key.equals(lastNotifyKey)) {
                return;
            }
            lastNotifyKey = key;
            Notification notification = buildNotification(
                    title, text, sub, showProgress, indeterminate, max, value);
            NotificationManager manager = getSystemService(NotificationManager.class);
            if (manager != null) {
                manager.notify(NOTIFY_ID, notification);
            }
        } catch (Throwable error) {
            Log.w(TAG, "refresh notification failed: " + error);
        }
    }

    private void setTransferWakeLock(boolean active) {
        if (wakeLock == null) {
            return;
        }
        try {
            if (active && !wakeLock.isHeld()) {
                // 传输期间保持 CPU 唤醒；12 小时上限防止异常时长期占用
                wakeLock.acquire(12L * 60L * 60L * 1000L);
            } else if (!active && wakeLock.isHeld()) {
                wakeLock.release();
            }
        } catch (Throwable ignored) {
            // wake lock 失败不影响传输
        }
    }

    private Notification buildNotification(String title, String text, String sub,
            boolean showProgress, boolean indeterminate, int max, int value) {
        Notification.Builder builder = new Notification.Builder(this, CHANNEL_ID)
                .setContentTitle(title)
                .setContentText(text)
                .setSmallIcon(R.drawable.ic_notification)
                .setOngoing(true)
                .setOnlyAlertOnce(true)
                .setShowWhen(false)
                .setContentIntent(openAppIntent())
                .setCategory(showProgress
                        ? Notification.CATEGORY_PROGRESS
                        : Notification.CATEGORY_STATUS);
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S) {
            builder.setForegroundServiceBehavior(
                    Notification.FOREGROUND_SERVICE_IMMEDIATE);
        }
        if (sub != null && !sub.isEmpty()) {
            builder.setSubText(sub);
        }
        if (showProgress) {
            builder.setProgress(max, value, indeterminate);
        }
        // 通知栏直接停止传输，无需打开应用
        Intent stop = new Intent(ACTION_STOP).setPackage(getPackageName());
        PendingIntent stopIntent = PendingIntent.getBroadcast(this, 1, stop,
                PendingIntent.FLAG_UPDATE_CURRENT | PendingIntent.FLAG_IMMUTABLE);
        builder.addAction(new Notification.Action.Builder(
                Icon.createWithResource(this, R.drawable.ic_notification),
                getString(R.string.notify_stop), stopIntent).build());
        return builder.build();
    }

    private PendingIntent openAppIntent() {
        Intent open = new Intent(this, MainActivity.class);
        open.setFlags(Intent.FLAG_ACTIVITY_SINGLE_TOP
                | Intent.FLAG_ACTIVITY_CLEAR_TOP);
        return PendingIntent.getActivity(this, 0, open,
                PendingIntent.FLAG_UPDATE_CURRENT | PendingIntent.FLAG_IMMUTABLE);
    }

    private static String notifyKey(String title, String text, String sub,
            boolean showProgress, boolean indeterminate, int max, int value) {
        String bar = showProgress
                ? (indeterminate ? "indeterminate" : (max + "/" + value))
                : "none";
        return title + "\n" + text + "\n" + sub + "\n" + bar;
    }

    private static int clamp(int value, int low, int high) {
        return Math.max(low, Math.min(high, value));
    }

    private static String formatSpeed(double bps) {
        if (bps <= 0 || Double.isNaN(bps) || Double.isInfinite(bps)) {
            return "";
        }
        String[] units = {"B/s", "KiB/s", "MiB/s", "GiB/s"};
        double value = bps;
        int unit = 0;
        while (value >= 1024.0 && unit < units.length - 1) {
            value /= 1024.0;
            unit++;
        }
        return (unit == 0
                ? String.format(Locale.US, "%.0f", value)
                : String.format(Locale.US, "%.1f", value))
                + " " + units[unit];
    }

    private void createChannel() {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
            NotificationChannel channel = new NotificationChannel(
                    CHANNEL_ID,
                    getString(R.string.notify_channel),
                    NotificationManager.IMPORTANCE_LOW);
            channel.setShowBadge(false);
            channel.setDescription(getString(R.string.notify_text));
            NotificationManager manager = getSystemService(NotificationManager.class);
            manager.createNotificationChannel(channel);
        }
    }
}
