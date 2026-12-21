package com.aaaa5458.icloudgallery;

import android.content.BroadcastReceiver;
import android.content.Context;
import android.content.Intent;

/**
 * Resumes automatic sync after a reboot.
 *
 * Starting a {@code dataSync} foreground service directly from BOOT_COMPLETED
 * is forbidden for apps targeting Android 15+ and throws
 * {@code ForegroundServiceStartNotAllowedException}. Instead we ensure the
 * WorkManager periodic schedule exists; when its constraints are met,
 * {@link SyncWorker} starts {@link SyncService} from a legitimate context.
 */
public class BootReceiver extends BroadcastReceiver {

    @Override
    public void onReceive(Context context, Intent intent) {
        if (!Intent.ACTION_BOOT_COMPLETED.equals(intent.getAction())) {
            return;
        }
        SyncScheduler.scheduleOnBoot(context);
    }
}
