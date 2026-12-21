package com.aaaa5458.icloudgallery;

import android.content.Context;
import android.database.Cursor;
import android.net.Uri;
import android.os.Build;
import android.provider.MediaStore;

import java.util.HashSet;
import java.util.Locale;
import java.util.Set;

/**
 * 查询系统相册（MediaStore）里的图片与视频路径。
 *
 * 应用开启了「仅上传系统相册内容」时，Python 侧上传扫描不再递归整个
 * upload_dirs，而是只处理这里返回的文件。这里会排除回收站、待写入、
 * 应用私有缓存（Android/data）与系统缩略图目录，尽量与相册 App 所见一致，
 * 避免把缓存图、表情、应用素材等不在相册中的内容算进「待上传」。
 */
public final class GalleryMedia {

    private GalleryMedia() {}

    public static String listPaths(Context context) {
        if (context == null) {
            return "";
        }
        StringBuilder out = new StringBuilder();
        Set<String> seen = new HashSet<String>();
        Uri[] uris = new Uri[] {
            MediaStore.Images.Media.EXTERNAL_CONTENT_URI,
            MediaStore.Video.Media.EXTERNAL_CONTENT_URI
        };
        for (Uri uri : uris) {
            collect(context, uri, out, seen);
        }
        return out.toString();
    }

    private static boolean excludedPath(String path) {
        if (path == null) {
            return true;
        }
        String lower = path.toLowerCase(Locale.ROOT);
        // 应用私有缓存、系统缩略图缓存都不属于用户可见相册
        return lower.contains("/android/data/")
            || lower.contains("/android/obb/")
            || lower.contains("/android/media/")
            || lower.contains("/.thumbnails/");
    }

    private static void collect(Context context, Uri uri, StringBuilder out, Set<String> seen) {
        String[] columns;
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
            columns = new String[] {
                MediaStore.MediaColumns.DATA,
                MediaStore.MediaColumns.RELATIVE_PATH,
                MediaStore.MediaColumns.DISPLAY_NAME,
                MediaStore.MediaColumns.IS_PENDING,
                MediaStore.MediaColumns.IS_TRASHED
            };
        } else {
            columns = new String[] {MediaStore.MediaColumns.DATA};
        }
        Cursor cursor = null;
        try {
            // 按加入时间倒序，与系统相册的时间流顺序一致
            cursor = context.getContentResolver().query(
                    uri, columns, null, null,
                    MediaStore.MediaColumns.DATE_ADDED + " DESC");
            if (cursor == null) {
                return;
            }
            int dataIndex = cursor.getColumnIndex(MediaStore.MediaColumns.DATA);
            int relIndex = Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q
                ? cursor.getColumnIndex(MediaStore.MediaColumns.RELATIVE_PATH) : -1;
            int nameIndex = Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q
                ? cursor.getColumnIndex(MediaStore.MediaColumns.DISPLAY_NAME) : -1;
            int pendingIndex = Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q
                ? cursor.getColumnIndex(MediaStore.MediaColumns.IS_PENDING) : -1;
            int trashedIndex = Build.VERSION.SDK_INT >= Build.VERSION_CODES.R
                ? cursor.getColumnIndex(MediaStore.MediaColumns.IS_TRASHED) : -1;
            while (cursor.moveToNext()) {
                // 回收站与尚未写入完成的条目不算相册照片
                if (pendingIndex >= 0 && cursor.getInt(pendingIndex) != 0) {
                    continue;
                }
                if (trashedIndex >= 0 && cursor.getInt(trashedIndex) != 0) {
                    continue;
                }
                String path = dataIndex >= 0 ? cursor.getString(dataIndex) : null;
                if (path == null || path.isEmpty()) {
                    // 个别 ROM 的 DATA 为空，用相对路径 + 文件名拼回共享存储路径
                    if (relIndex >= 0 && nameIndex >= 0) {
                        String rel = cursor.getString(relIndex);
                        String name = cursor.getString(nameIndex);
                        if (rel != null && name != null && !name.isEmpty()) {
                            path = "/storage/emulated/0/" + rel + name;
                        }
                    }
                }
                if (excludedPath(path)) {
                    continue;
                }
                if (seen.add(path)) {
                    out.append(path).append('\n');
                }
            }
        } catch (Exception ignored) {
            // 权限不足或厂商 ROM 限制时返回已收集到的部分，Python 侧会处理
        } finally {
            if (cursor != null) {
                try {
                    cursor.close();
                } catch (Exception ignored) {
                    // ignore
                }
            }
        }
    }
}
