package com.aaaa5458.icloudgallery;

import android.Manifest;
import android.app.Activity;
import android.content.Intent;
import android.content.pm.PackageManager;
import android.net.Uri;
import android.os.Build;
import android.os.Bundle;
import android.content.res.Configuration;
import android.os.Environment;
import android.os.PowerManager;
import android.provider.DocumentsContract;
import android.provider.Settings;
import android.util.Log;
import android.view.View;
import android.webkit.ValueCallback;
import android.webkit.WebChromeClient;
import android.webkit.WebResourceError;
import android.webkit.WebResourceRequest;
import android.webkit.WebSettings;
import android.webkit.WebView;
import android.webkit.WebViewClient;
import android.widget.Button;
import android.widget.TextView;

import com.chaquo.python.Python;
import com.chaquo.python.android.AndroidPlatform;

/**
 * Thin WebView shell around the local igsync dashboard.
 *
 * The dashboard is served by the embedded Python engine on 127.0.0.1 with a
 * one-time token; the password for Apple login never leaves the device.
 */
public class MainActivity extends Activity {

    private static final String TAG = "igsync.shell";
    private static final int REQ_PICK_DIR = 4101;
    private static final int REQ_FILE_CHOOSER = 4102;

    /** 环境自检：libffi 预加载结果，供 Python 侧读取后暴露到 /api/status。 */
    public static volatile String libffiStatus = "未执行";
    public static volatile String libffiDetail = "";
    public static volatile String nativeLibDir = "";

    private WebView webView;
    private View permissionPanel;
    private ValueCallback<Uri[]> filePathCallback;
    private String dirPickCallback;

    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);

        // cffi 的 _cffi_backend.so 从 files/ 目录加载，依赖 libffi.so；
        // 先按标准方式预加载，确保符号在本应用命名空间内可见
        nativeLibDir = getApplicationInfo().nativeLibraryDir;
        try {
            System.loadLibrary("ffi");
            libffiStatus = "已加载";
            libffiDetail = "System.loadLibrary(\"ffi\") 成功";
            Log.i(TAG, "libffi preloaded ok from " + nativeLibDir);
        } catch (Throwable error) {
            // 失败必须留痕，否则 dlopen 报错时无法判断是不是没加载上
            libffiStatus = "加载失败";
            libffiDetail = String.valueOf(error);
            Log.e(TAG, "libffi preload failed: " + error, error);
        }

        if (!Python.isStarted()) {
            Python.start(new AndroidPlatform(this));
        }

        setContentView(R.layout.activity_main);
        webView = findViewById(R.id.webview);
        permissionPanel = findViewById(R.id.permission_panel);
        // 电池优化引导（可选）：不挡主流程，用户点了才跳设置
        Button batteryBtn = findViewById(R.id.btn_battery);
        if (batteryBtn != null) {
            updateBatteryButton(batteryBtn);
            batteryBtn.setOnClickListener(v -> openBatteryOptimizationSettings());
        }

        WebSettings settings = webView.getSettings();
        settings.setJavaScriptEnabled(true);
        settings.setDomStorageEnabled(true);
        settings.setSupportZoom(false);
        settings.setBuiltInZoomControls(false);
        settings.setLoadWithOverviewMode(true);
        settings.setUseWideViewPort(true);
        // 安全约束：带 JS 桥的 WebView 只允许加载本机 Dashboard，
        // 外部链接一律交给系统浏览器，避免不可信网页接触 AndroidBridge。
        webView.setWebViewClient(new WebViewClient() {
            @Override
            public boolean shouldOverrideUrlLoading(
                    WebView view, WebResourceRequest request) {
                Uri uri = request.getUrl();
                if (isLocalDashboard(uri)) {
                    return false;
                }
                try {
                    startActivity(new Intent(Intent.ACTION_VIEW, uri));
                } catch (Exception error) {
                    Log.w(TAG, "open external url failed: " + uri);
                }
                return true;
            }

            @Override
            public void onReceivedError(
                    WebView view, WebResourceRequest request, WebResourceError error) {
                super.onReceivedError(view, request, error);
                if (request.isForMainFrame()) {
                    Log.e(TAG, "dashboard load failed: " + request.getUrl()
                            + " code=" + error.getErrorCode()
                            + " desc=" + error.getDescription());
                }
            }
        });
        // 文件选择器：SAF 目录选择走下方的 AndroidBridge，这里是 <input type=file>
        webView.setWebChromeClient(new WebChromeClient() {
            @Override
            public boolean onShowFileChooser(
                    WebView view, ValueCallback<Uri[]> callback,
                    FileChooserParams params) {
                if (filePathCallback != null) {
                    filePathCallback.onReceiveValue(null);
                }
                filePathCallback = callback;
                Intent intent = new Intent(Intent.ACTION_GET_CONTENT);
                intent.addCategory(Intent.CATEGORY_OPENABLE);
                intent.setType("*/*");
                intent.putExtra(Intent.EXTRA_ALLOW_MULTIPLE, true);
                try {
                    startActivityForResult(intent, REQ_FILE_CHOOSER);
                } catch (Exception error) {
                    Log.e(TAG, "file chooser failed: " + error);
                    filePathCallback = null;
                    callback.onReceiveValue(null);
                    return false;
                }
                return true;
            }
        });
        // 暴露给页面的最小桥：只用来调起系统目录选择器
        webView.addJavascriptInterface(new DirPickerBridge(), "AndroidBridge");

        Button grant = findViewById(R.id.btn_grant);
        grant.setOnClickListener(v -> requestAppPermissions());

        if (hasAllPermissions()) {
            openDashboard();
        } else {
            updatePermissionText();
        }
    }

    private static boolean isLocalDashboard(Uri uri) {
        if (uri == null) {
            return false;
        }
        String scheme = uri.getScheme();
        String host = uri.getHost();
        return "http".equalsIgnoreCase(scheme)
                && ("127.0.0.1".equals(host) || "localhost".equals(host));
    }

    /** 由页面调用：拉起系统目录选择器，结果经 onDirPicked 回写。 */
    public class DirPickerBridge {
        @android.webkit.JavascriptInterface
        public void pickDirectory(String jsCallback) {
            // JS 桥方法运行在非 UI 线程，启动 Activity 必须切回主线程
            runOnUiThread(() -> {
                dirPickCallback = jsCallback;
                Intent intent = new Intent(Intent.ACTION_OPEN_DOCUMENT_TREE);
                intent.addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION
                        | Intent.FLAG_GRANT_WRITE_URI_PERMISSION
                        | Intent.FLAG_GRANT_PERSISTABLE_URI_PERMISSION);
                try {
                    startActivityForResult(intent, REQ_PICK_DIR);
                } catch (Exception error) {
                    Log.e(TAG, "tree picker failed: " + error);
                    dirPickCallback = null;
                }
            });
        }

        /** 页面在概览页按下返回键时调用，由 Activity 在主线程结束自己。 */
        @android.webkit.JavascriptInterface
        public void appFinish() {
            runOnUiThread(MainActivity.this::finish);
        }
    }

    @Override
    protected void onActivityResult(int requestCode, int resultCode, Intent data) {
        super.onActivityResult(requestCode, resultCode, data);

        if (requestCode == REQ_FILE_CHOOSER) {
            ValueCallback<Uri[]> callback = filePathCallback;
            filePathCallback = null;
            if (callback == null) {
                return;
            }
            if (resultCode != RESULT_OK || data == null) {
                callback.onReceiveValue(null);
                return;
            }
            Uri uri = data.getData();
            callback.onReceiveValue(uri == null ? null : new Uri[] {uri});
            return;
        }

        if (requestCode != REQ_PICK_DIR) {
            return;
        }
        String jsCallback = dirPickCallback;
        dirPickCallback = null;
        if (jsCallback == null || webView == null) {
            return;
        }
        String path = "";
        String error = "";
        if (resultCode == RESULT_OK && data != null && data.getData() != null) {
            Uri tree = data.getData();
            try {
                // 持久化授权，重启后仍然可读写
                final int takeFlags = data.getFlags()
                        & (Intent.FLAG_GRANT_READ_URI_PERMISSION
                           | Intent.FLAG_GRANT_WRITE_URI_PERMISSION);
                getContentResolver().takePersistableUriPermission(tree, takeFlags);
            } catch (Exception e) {
                Log.w(TAG, "persistable grant failed: " + e);
            }
            path = treeUriToPath(tree);
            if (path == null) {
                path = "";
                error = "该位置不在可直接访问的存储卷上";
            }
        } else if (resultCode != RESULT_OK) {
            error = "已取消";
        }
        String json = "{\"path\":" + jsonString(path)
                + ",\"error\":" + jsonString(error) + "}";
        webView.evaluateJavascript(
                "typeof " + jsCallback + "==='function' && "
                + jsCallback + "(" + json + ");", null);
    }

    /**
     * 把 SAF 的 tree URI 还原成真实路径。
     *
     * 引擎读写的是普通文件，必须拿到 /storage/... 这样的绝对路径；
     * content:// 只用于选择与授权，不参与传输。
     */
    private static String treeUriToPath(Uri uri) {
        if (uri == null || !"com.android.externalstorage.documents".equals(
                uri.getAuthority())) {
            return null;
        }
        String docId = DocumentsContract.getTreeDocumentId(uri);
        int colon = docId.indexOf(':');
        if (colon < 0) {
            return null;
        }
        String volume = docId.substring(0, colon);
        String relative = docId.substring(colon + 1);
        String root;
        if ("primary".equalsIgnoreCase(volume)) {
            root = Environment.getExternalStorageDirectory().getAbsolutePath();
        } else {
            root = "/storage/" + volume;
        }
        return relative.isEmpty() ? root : root + "/" + relative;
    }

    private static String jsonString(String value) {
        if (value == null) {
            return "null";
        }
        return "\"" + value
                .replace("\\", "\\\\")
                .replace("\"", "\\\"")
                .replace("\n", "\\n") + "\"";
    }

    private boolean hasAllPermissions() {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.R
                && !Environment.isExternalStorageManager()) {
            return false;
        }
        if (Build.VERSION.SDK_INT < Build.VERSION_CODES.R
                && checkSelfPermission(Manifest.permission.WRITE_EXTERNAL_STORAGE)
                        != PackageManager.PERMISSION_GRANTED) {
            return false;
        }
        return Build.VERSION.SDK_INT < Build.VERSION_CODES.TIRAMISU
                || checkSelfPermission(Manifest.permission.POST_NOTIFICATIONS)
                        == PackageManager.PERMISSION_GRANTED;
    }

    private void updatePermissionText() {
        TextView text = findViewById(R.id.permission_text);
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.R
                && !Environment.isExternalStorageManager()) {
            text.setText(R.string.permission_explain_storage);
        } else {
            text.setText(R.string.permission_explain_notify);
        }
        Button batteryBtn = findViewById(R.id.btn_battery);
        if (batteryBtn != null) {
            updateBatteryButton(batteryBtn);
        }
    }

    /** 用 PowerManager 查询真实白名单状态，而不是让用户盲目去设置页猜。 */
    private void updateBatteryButton(Button button) {
        PowerManager pm = (PowerManager) getSystemService(POWER_SERVICE);
        boolean ignored = pm != null
                && pm.isIgnoringBatteryOptimizations(getPackageName());
        button.setText(ignored
                ? R.string.permission_battery_on : R.string.permission_battery);
    }

    /** 跳到系统电池优化设置，让用户把本应用加白名单，避免后台被杀。 */
    private void openBatteryOptimizationSettings() {
        try {
            Intent intent = new Intent(Settings.ACTION_IGNORE_BATTERY_OPTIMIZATION_SETTINGS);
            startActivity(intent);
        } catch (Exception error) {
            Log.w(TAG, "battery optimization settings unavailable", error);
        }
    }

    private void requestAppPermissions() {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.R
                && !Environment.isExternalStorageManager()) {
            try {
                Intent intent = new Intent(
                        Settings.ACTION_MANAGE_APP_ALL_FILES_ACCESS_PERMISSION,
                        Uri.parse("package:" + getPackageName()));
                startActivity(intent);
            } catch (Exception e) {
                Intent intent = new Intent(
                        Settings.ACTION_MANAGE_ALL_FILES_ACCESS_PERMISSION);
                startActivity(intent);
            }
            return;
        }
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
            // 通知 + 细粒度媒体权限（Android 13+ MediaStore 的规范权限，
            // 与「所有文件访问」互补，提升不同 ROM 上读取相册的兼容性）
            requestPermissions(
                    new String[] {
                        Manifest.permission.POST_NOTIFICATIONS,
                        Manifest.permission.READ_MEDIA_IMAGES,
                        Manifest.permission.READ_MEDIA_VIDEO
                    }, 2);
        } else {
            requestPermissions(
                    new String[] {Manifest.permission.WRITE_EXTERNAL_STORAGE}, 2);
        }
    }

    @Override
    public void onRequestPermissionsResult(
            int requestCode, String[] permissions, int[] grantResults) {
        super.onRequestPermissionsResult(requestCode, permissions, grantResults);
        if (hasAllPermissions()) {
            openDashboard();
        } else {
            updatePermissionText();
        }
    }

    @Override
    public void onConfigurationChanged(Configuration newConfig) {
        // 旋转屏幕时不重建 Activity / WebView，避免页面瞬间白屏或丢失当前视图。
        super.onConfigurationChanged(newConfig);
    }

    @Override
    protected void onResume() {
        super.onResume();
        if (hasAllPermissions() && webView.getVisibility() != View.VISIBLE) {
            openDashboard();
        }
    }

    private void openDashboard() {
        permissionPanel.setVisibility(View.GONE);
        webView.setVisibility(View.VISIBLE);

        Intent service = new Intent(this, SyncService.class);
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
            startForegroundService(service);
        } else {
            startService(service);
        }

        Python python = Python.getInstance();
        String url = python.getModule("igsync_app")
                .callAttr("start", getApplicationContext())
                .toString();
        webView.loadUrl(url);
    }

    @Override
    @SuppressWarnings("deprecation")
    public void onBackPressed() {
        if (webView != null && webView.getVisibility() == View.VISIBLE) {
            // 单页 Dashboard 没有 URL 历史，交给页面处理：
            // 先退回概览页，已在概览页则由 AndroidBridge.appFinish() 退出。
            webView.evaluateJavascript(
                    "typeof androidBack === 'function' && androidBack();", null);
            return;
        }
        super.onBackPressed();
    }

    @Override
    protected void onDestroy() {
        // WebView 基于 Chromium，持有大量原生内存；移除父容器并显式销毁，
        // 避免 Activity 内存泄漏（官方文档要求）。
        if (webView != null) {
            android.view.ViewGroup parent = (android.view.ViewGroup) webView.getParent();
            if (parent != null) {
                parent.removeView(webView);
            }
            webView.destroy();
            webView = null;
        }
        super.onDestroy();
    }
}
