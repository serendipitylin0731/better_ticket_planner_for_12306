package com.ticketplan.rail;

import android.Manifest;
import android.app.Activity;
import android.content.ActivityNotFoundException;
import android.content.Intent;
import android.content.pm.PackageManager;
import android.content.res.Configuration;
import android.graphics.Color;
import android.graphics.Insets;
import android.net.Uri;
import android.os.Build;
import android.os.Bundle;
import android.view.Gravity;
import android.view.ViewGroup;
import android.view.WindowInsets;
import android.webkit.WebResourceRequest;
import android.webkit.WebSettings;
import android.webkit.WebView;
import android.webkit.WebViewClient;
import android.webkit.JavascriptInterface;
import android.widget.FrameLayout;
import android.widget.ProgressBar;
import android.widget.TextView;

import com.chaquo.python.PyObject;
import com.chaquo.python.Python;

import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;

public final class MainActivity extends Activity {
    private static final int NOTIFICATION_PERMISSION_REQUEST = 1001;
    private final ExecutorService startupExecutor = Executors.newSingleThreadExecutor();
    private FrameLayout root;
    private WebView webView;
    private boolean firstStart = true;
    private boolean appVisible;
    private boolean backgroundPlanningActive;
    private int backgroundEstimatedSeconds;
    private long backgroundPlanningStartedAtMillis;

    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);
        showStartingView();
        startupExecutor.execute(() -> {
            try {
                PyObject runtime = Python.getInstance().getModule("ticket_plan_mobile.runtime");
                String url = runtime.callAttr(
                    "start", getFilesDir().getAbsolutePath()
                ).toString();
                runOnUiThread(() -> showWebView(url));
            } catch (Throwable error) {
                runOnUiThread(() -> showStartupError(error));
            }
        });
    }

    @Override
    protected void onStart() {
        super.onStart();
        appVisible = true;
        if (firstStart) {
            firstStart = false;
            return;
        }
        startupExecutor.execute(() -> {
            try {
                Python.getInstance()
                    .getModule("ticket_plan_mobile.runtime")
                    .callAttr("refresh_static");
            } catch (Throwable ignored) {
                // Keep the bundled or most recently updated static timetable.
            }
        });
    }

    @Override
    protected void onResume() {
        super.onResume();
        PlanningForegroundService.cancel(this);
    }

    @Override
    protected void onStop() {
        appVisible = false;
        if (backgroundPlanningActive) {
            PlanningForegroundService.start(this, remainingEstimatedSeconds());
        }
        super.onStop();
    }

    private int remainingEstimatedSeconds() {
        if (backgroundEstimatedSeconds <= 0 || backgroundPlanningStartedAtMillis <= 0) {
            return 0;
        }
        long elapsedSeconds = Math.max(
            0,
            (System.currentTimeMillis() - backgroundPlanningStartedAtMillis) / 1000L
        );
        return (int) Math.max(1, backgroundEstimatedSeconds - elapsedSeconds);
    }

    private void showStartingView() {
        root = new FrameLayout(this);
        root.setBackgroundColor(pageBackgroundColor());
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.R) {
            root.setOnApplyWindowInsetsListener((view, insets) -> {
                Insets safe = insets.getInsets(
                    WindowInsets.Type.statusBars() | WindowInsets.Type.displayCutout()
                );
                view.setPadding(safe.left, safe.top, safe.right, safe.bottom);
                // The WebView receives only the insets outside the area already reserved.
                return insets.inset(safe.left, safe.top, safe.right, safe.bottom);
            });
        } else {
            root.setFitsSystemWindows(true);
        }

        ProgressBar progress = new ProgressBar(this);
        FrameLayout.LayoutParams progressParams = new FrameLayout.LayoutParams(
            ViewGroup.LayoutParams.WRAP_CONTENT,
            ViewGroup.LayoutParams.WRAP_CONTENT,
            Gravity.CENTER
        );
        progressParams.bottomMargin = 70;
        root.addView(progress, progressParams);

        TextView label = new TextView(this);
        label.setText(R.string.starting);
        label.setTextColor(isDarkTheme() ? Color.rgb(237, 242, 249) : Color.rgb(18, 32, 51));
        label.setTextSize(15);
        label.setGravity(Gravity.CENTER);
        FrameLayout.LayoutParams labelParams = new FrameLayout.LayoutParams(
            ViewGroup.LayoutParams.MATCH_PARENT,
            ViewGroup.LayoutParams.WRAP_CONTENT,
            Gravity.CENTER
        );
        labelParams.topMargin = 70;
        labelParams.leftMargin = 32;
        labelParams.rightMargin = 32;
        root.addView(label, labelParams);
        setContentView(root);
    }

    private void showWebView(String url) {
        webView = new WebView(this);
        webView.setBackgroundColor(pageBackgroundColor());
        WebSettings settings = webView.getSettings();
        settings.setJavaScriptEnabled(true);
        settings.setDomStorageEnabled(true);
        settings.setAllowFileAccess(false);
        settings.setAllowContentAccess(false);
        settings.setMixedContentMode(WebSettings.MIXED_CONTENT_NEVER_ALLOW);
        settings.setUserAgentString(settings.getUserAgentString() + " TicketPlan-HyperOS/1.0.3");
        WebView.setWebContentsDebuggingEnabled(false);
        webView.addJavascriptInterface(new PlanningBridge(), "TicketPlanAndroid");
        webView.setWebViewClient(new WebViewClient() {
            @Override
            public boolean shouldOverrideUrlLoading(WebView view, WebResourceRequest request) {
                Uri target = request.getUrl();
                String host = target.getHost();
                if ("http".equals(target.getScheme())
                    && ("127.0.0.1".equals(host) || "localhost".equals(host))) {
                    return false;
                }
                if ("https".equals(target.getScheme())
                    && ("mp.weixin.qq.com".equals(host) || "news.cri.cn".equals(host))) {
                    try {
                        startActivity(new Intent(Intent.ACTION_VIEW, target));
                    } catch (ActivityNotFoundException ignored) {
                        // The local guide remains available when no browser can open the source.
                    }
                }
                return true;
            }
        });
        root.removeAllViews();
        root.addView(webView, new FrameLayout.LayoutParams(
            ViewGroup.LayoutParams.MATCH_PARENT,
            ViewGroup.LayoutParams.MATCH_PARENT
        ));
        webView.loadUrl(url);
    }

    private void requestNotificationPermissionIfNeeded() {
        if (Build.VERSION.SDK_INT >= 33
            && checkSelfPermission(Manifest.permission.POST_NOTIFICATIONS)
                != PackageManager.PERMISSION_GRANTED) {
            requestPermissions(
                new String[] {Manifest.permission.POST_NOTIFICATIONS},
                NOTIFICATION_PERMISSION_REQUEST
            );
        }
    }

    public final class PlanningBridge {
        @JavascriptInterface
        public void beginBackgroundSearch(int estimatedSeconds) {
            runOnUiThread(() -> {
                requestNotificationPermissionIfNeeded();
                if (!backgroundPlanningActive) {
                    backgroundPlanningStartedAtMillis = System.currentTimeMillis();
                }
                backgroundPlanningActive = true;
                backgroundEstimatedSeconds = Math.max(0, estimatedSeconds);
                if (appVisible) {
                    PlanningForegroundService.cancel(MainActivity.this);
                } else {
                    PlanningForegroundService.start(
                        MainActivity.this,
                        remainingEstimatedSeconds()
                    );
                }
            });
        }

        @JavascriptInterface
        public void completeBackgroundSearch(int resultCount) {
            runOnUiThread(() -> {
                backgroundPlanningActive = false;
                if (appVisible) {
                    PlanningForegroundService.cancel(MainActivity.this);
                } else {
                    PlanningForegroundService.complete(
                        MainActivity.this,
                        Math.max(0, resultCount)
                    );
                }
            });
        }

        @JavascriptInterface
        public void failBackgroundSearch(String errorMessage) {
            runOnUiThread(() -> {
                backgroundPlanningActive = false;
                if (appVisible) {
                    PlanningForegroundService.cancel(MainActivity.this);
                } else {
                    PlanningForegroundService.fail(MainActivity.this, errorMessage);
                }
            });
        }

        @JavascriptInterface
        public void cancelBackgroundSearch() {
            runOnUiThread(() -> {
                backgroundPlanningActive = false;
                PlanningForegroundService.cancel(MainActivity.this);
            });
        }
    }

    private void showStartupError(Throwable error) {
        TextView message = new TextView(this);
        message.setText("启动失败\n\n" + error.getMessage());
        message.setTextColor(isDarkTheme() ? Color.rgb(255, 180, 170) : Color.rgb(155, 63, 45));
        message.setTextSize(15);
        message.setGravity(Gravity.CENTER);
        message.setPadding(48, 48, 48, 48);
        root.removeAllViews();
        root.addView(message, new FrameLayout.LayoutParams(
            ViewGroup.LayoutParams.MATCH_PARENT,
            ViewGroup.LayoutParams.MATCH_PARENT
        ));
    }

    private boolean isDarkTheme() {
        return (getResources().getConfiguration().uiMode & Configuration.UI_MODE_NIGHT_MASK)
            == Configuration.UI_MODE_NIGHT_YES;
    }

    private int pageBackgroundColor() {
        return isDarkTheme() ? Color.rgb(17, 29, 45) : Color.rgb(248, 246, 241);
    }

    @Override
    public void onBackPressed() {
        if (webView != null && webView.canGoBack()) {
            webView.goBack();
        } else {
            super.onBackPressed();
        }
    }

    @Override
    protected void onDestroy() {
        if (webView != null) {
            webView.destroy();
        }
        startupExecutor.shutdownNow();
        super.onDestroy();
    }
}
