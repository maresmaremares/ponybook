package com.bookvoice.app;

import android.annotation.SuppressLint;
import android.app.Activity;
import android.content.Intent;
import android.content.SharedPreferences;
import android.graphics.Color;
import android.os.Build;
import android.os.Bundle;
import android.os.Handler;
import android.os.Looper;
import android.text.InputType;
import android.view.View;
import android.view.ViewGroup;
import android.webkit.JavascriptInterface;
import android.webkit.WebResourceError;
import android.webkit.WebResourceRequest;
import android.webkit.WebSettings;
import android.webkit.WebView;
import android.webkit.WebViewClient;
import android.widget.Button;
import android.widget.EditText;
import android.widget.LinearLayout;
import android.widget.ScrollView;
import android.widget.TextView;

import java.net.HttpURLConnection;
import java.net.URL;

/**
 * Thin WebView shell. All UI and logic load from your Ponybook server; this
 * activity only handles first-run setup (server URL + connection test) and
 * keeps playback alive in the background via PlaybackService.
 */
public class MainActivity extends Activity {
    static WebView webView;  // the PlaybackService drives it via evaluateJavascript

    private SharedPreferences prefs;
    private final Handler ui = new Handler(Looper.getMainLooper());

    @SuppressLint("SetJavaScriptEnabled")
    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);
        prefs = getSharedPreferences("bookvoice", MODE_PRIVATE);

        webView = new WebView(this);
        WebSettings s = webView.getSettings();
        s.setJavaScriptEnabled(true);
        s.setDomStorageEnabled(true);
        s.setMediaPlaybackRequiresUserGesture(false);
        s.setBuiltInZoomControls(false);
        s.setAllowFileAccess(true);  // the bundled offline help page (android_asset)
        webView.addJavascriptInterface(new Bridge(), "AndroidBridge");
        webView.setWebViewClient(new WebViewClient() {
            @Override
            public void onReceivedError(WebView v, WebResourceRequest req,
                                        WebResourceError err) {
                if (req.isForMainFrame()
                        && !String.valueOf(req.getUrl()).startsWith("file:")) {
                    showSetup("Could not reach the server. Check the URL "
                              + "and that your phone is on the same network.");
                }
            }
        });

        if (Build.VERSION.SDK_INT >= 33
                && checkSelfPermission(android.Manifest.permission.POST_NOTIFICATIONS)
                   != android.content.pm.PackageManager.PERMISSION_GRANTED) {
            requestPermissions(
                new String[]{android.Manifest.permission.POST_NOTIFICATIONS}, 1);
        }

        String url = prefs.getString("url", null);
        if (savedInstanceState != null) {
            // The system recreated us (rare with our configChanges set):
            // restore the page instead of restarting from scratch.
            showWeb();
            webView.restoreState(savedInstanceState);
        } else if (url == null) {
            showSetup(null);
        } else {
            showWeb();
            webView.loadUrl(url);
        }

        Intent svc = new Intent(this, PlaybackService.class);
        if (Build.VERSION.SDK_INT >= 26) startForegroundService(svc);
        else startService(svc);
    }

    private void showWeb() {
        if (webView.getParent() instanceof ViewGroup)
            ((ViewGroup) webView.getParent()).removeView(webView);
        setContentView(webView);
    }

    /** First-run / connection-failure screen: URL + test + help. */
    private void showSetup(String problem) {
        final int pad = (int) (16 * getResources().getDisplayMetrics().density);
        LinearLayout col = new LinearLayout(this);
        col.setOrientation(LinearLayout.VERTICAL);
        col.setPadding(pad, pad * 2, pad, pad);
        col.setBackgroundColor(Color.parseColor("#14151a"));

        TextView title = new TextView(this);
        title.setText("Ponybook");
        title.setTextSize(28);
        title.setTextColor(Color.parseColor("#f6c945"));
        col.addView(title);

        TextView blurb = new TextView(this);
        blurb.setText("Ponybook runs on a computer on your network and this "
                + "app connects to it.\n\nEnter the address of your Ponybook "
                + "server below — usually your computer's local IP and "
                + "port 8765. See Help for a step-by-step guide.");
        blurb.setTextColor(Color.parseColor("#d8d5cd"));
        blurb.setPadding(0, pad, 0, pad);
        col.addView(blurb);

        if (problem != null) {
            TextView err = new TextView(this);
            err.setText(problem);
            err.setTextColor(Color.parseColor("#e06c60"));
            err.setPadding(0, 0, 0, pad);
            col.addView(err);
        }

        final EditText input = new EditText(this);
        input.setInputType(InputType.TYPE_TEXT_VARIATION_URI);
        input.setHint("http://192.168.x.x:8765");
        input.setTextColor(Color.parseColor("#d8d5cd"));
        input.setHintTextColor(Color.parseColor("#8b8fa0"));
        String saved = prefs.getString("url", null);
        if (saved != null) input.setText(saved);
        col.addView(input);

        final TextView status = new TextView(this);
        status.setTextColor(Color.parseColor("#8b8fa0"));
        status.setPadding(0, pad / 2, 0, pad / 2);
        col.addView(status);

        LinearLayout row = new LinearLayout(this);
        row.setOrientation(LinearLayout.HORIZONTAL);

        Button test = new Button(this);
        test.setText("Test connection");
        test.setOnClickListener(new View.OnClickListener() {
            @Override
            public void onClick(View v) {
                final String url = normalize(input.getText().toString());
                if (url == null) { status.setText("Enter a URL first."); return; }
                status.setText("Testing…");
                new Thread(new Runnable() {
                    @Override
                    public void run() {
                        final String verdict = probe(url);
                        ui.post(new Runnable() {
                            @Override
                            public void run() { status.setText(verdict); }
                        });
                    }
                }).start();
            }
        });
        row.addView(test);

        Button connect = new Button(this);
        connect.setText("Connect");
        connect.setOnClickListener(new View.OnClickListener() {
            @Override
            public void onClick(View v) {
                String url = normalize(input.getText().toString());
                if (url == null) { status.setText("Enter a URL first."); return; }
                prefs.edit().putString("url", url).apply();
                showWeb();
                webView.loadUrl(url);
            }
        });
        row.addView(connect);

        Button help = new Button(this);
        help.setText("Help");
        help.setOnClickListener(new View.OnClickListener() {
            @Override
            public void onClick(View v) {
                showWeb();
                webView.loadUrl("file:///android_asset/help.html");
            }
        });
        row.addView(help);
        col.addView(row);

        ScrollView sc = new ScrollView(this);
        sc.setFillViewport(true);
        sc.addView(col, new ViewGroup.LayoutParams(
            ViewGroup.LayoutParams.MATCH_PARENT,
            ViewGroup.LayoutParams.WRAP_CONTENT));
        setContentView(sc);
    }

    private static String normalize(String url) {
        url = url == null ? "" : url.trim();
        if (url.isEmpty()) return null;
        if (!url.startsWith("http")) url = "http://" + url;
        return url;
    }

    /** GET <url>/api/health off the UI thread; returns a one-line verdict. */
    private static String probe(String url) {
        try {
            HttpURLConnection c = (HttpURLConnection)
                new URL(url + "/api/health").openConnection();
            c.setConnectTimeout(4000);
            c.setReadTimeout(4000);
            int code = c.getResponseCode();
            c.disconnect();
            return code == 200 ? "✓ Server found — tap Connect!"
                               : "Server answered HTTP " + code
                                 + " — is that a Ponybook server?";
        } catch (Exception e) {
            return "✗ No answer: " + e.getClass().getSimpleName()
                   + ". Check the address and network.";
        }
    }

    @Override
    protected void onSaveInstanceState(Bundle outState) {
        super.onSaveInstanceState(outState);
        if (webView != null) webView.saveState(outState);
    }

    @Override
    public void onBackPressed() {
        // From the offline help page, back returns to setup (the help page
        // is only reachable from the setup screen).
        if (webView != null && webView.getParent() != null
                && String.valueOf(webView.getUrl()).startsWith("file:")) {
            showSetup(null);
            return;
        }
        // Keep the app (and the audio) alive; back just leaves the screen.
        moveTaskToBack(true);
    }

    @Override
    protected void onDestroy() {
        if (webView != null) {
            webView.destroy();
            webView = null;
        }
        stopService(new Intent(this, PlaybackService.class));
        super.onDestroy();
    }

    class Bridge {
        @JavascriptInterface
        public void onPlayState(final boolean playing) {
            PlaybackService.updateState(MainActivity.this, playing);
        }
    }
}
