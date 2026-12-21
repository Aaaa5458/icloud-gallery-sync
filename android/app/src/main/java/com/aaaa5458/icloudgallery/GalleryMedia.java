package com.aaaa5458.icloudgallery;

import android.content.Context;
import android.database.Cursor;
import android.net.Uri;
import android.os.Build;
import android.provider.MediaStore;

/**
 * 查询系统相册（MediaStore）里的图片与视频路径。
 *
 * 应用开启了「仅上传系统相册内容」时，Python 侧上传扫描不再递归整个
 * upload_dirs，而是只处理这里返回的文件。这样 Pictures 等目录里的缓存图、
 * 表情、应用素材等不在相册中的内容就不会被误上传。
 */
public final class GalleryMedia {

    private GalleryMedia() {}

    public static String listPaths(Context context) {
        if (context == null) {
            return "";
        }
        StringBuilder out = new StringBuilder();
        Uri[] uris = new Uri[] {
            MediaStore.Images.Media.EXTERNAL_CONTENT_URI,
            MediaStore.Video.Media.EXTERNAL_CONTENT_URI
        };
        for (Uri uri : uris) {
            collect(context, uri, out);
        }
        return out.toString();
    }

    private static void collect(Context context, Uri uri, StringBuilder out) {
        String[] columns;
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
            columns = new String[] {
                MediaStore.MediaColumns.DATA,
                MediaStore.MediaColumns.RELATIVE_PATH,
                MediaStore.MediaColumns.DISPLAY_NAME
            };
        } else {
            columns = new String[] {MediaStore.MediaColumns.DATA};
        }
        Cursor cursor = null;
        try {
            cursor = context.getContentResolver().query(uri, columns, null, null, null);
            if (cursor == null) {
                return;
            }
            int dataIndex = cursor.getColumnIndex(MediaStore.MediaColumns.DATA);
            int relIndex = Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q
                ? cursor.getColumnIndex(MediaStore.MediaColumns.RELATIVE_PATH) : -1;
            int nameIndex = Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q
                ? cursor.getColumnIndex(MediaStore.MediaColumns.DISPLAY_NAME) : -1;
            while (cursor.moveToNext()) {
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
                if (path != null && !path.isEmpty()) {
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
