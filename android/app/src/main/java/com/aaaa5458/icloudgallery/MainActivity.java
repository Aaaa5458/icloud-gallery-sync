package com.aaaa5458.icloudgallery;

import android.Manifest;
import android.app.Activity;
import android.content.Intent;
import android.content.pm.PackageManager;
import android.net.Uri;
import android.os.Build;
import android.os.Bundle;
import android.os.Environment;
import android.provider.Settings;
import android.view.View;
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

    private WebView webView;
    private View permissionPanel;

    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);

        // cffi 的 _cffi_backend.so 从 files/ 目录加载，依赖 libffi.so；
        // 先按标准方式预加载，确保符号在本应用命名空间内可见
        try {
            System.loadLibrary("ffi");
        } catch (Throwable ignored) {
            // 加载失败时由后续 import 的报错给出具体原因
        }

        if (!Python.isStarted()) {
            Python.start(new AndroidPlatform(this));
        }

        setContentView(R.layout.activity_main);
        webView = findViewById(R.id.webview);
        permissionPanel = findViewById(R.id.permission_panel);

        WebSettings settings = webView.getSettings();
        settings.setJavaScriptEnabled(true);
        settings.setDomStorageEnabled(true);
        settings.setSupportZoom(false);
        settings.setBuiltInZoomControls(false);
        settings.setLoadWithOverviewMode(true);
        settings.setUseWideViewPort(true);
        webView.setWebViewClient(new WebViewClient());

        Button grant = findViewById(R.id.btn_grant);
        grant.setOnClickListener(v -> requestAppPermissions());

        if (hasAllPermissions()) {
            openDashboard();
        } else {
            updatePermissionText();
        }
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
            requestPermissions(
                    new String[] {Manifest.permission.POST_NOTIFICATIONS}, 2);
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
    public void onBackPressed() {
        if (webView != null && webView.canGoBack()) {
            webView.goBack();
        } else {
            super.onBackPressed();
        }
    }
}
