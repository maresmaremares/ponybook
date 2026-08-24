package com.bookvoice.app;

import android.app.Notification;
import android.app.NotificationChannel;
import android.app.NotificationManager;
import android.app.PendingIntent;
import android.app.Service;
import android.content.Context;
import android.content.Intent;
import android.net.wifi.WifiManager;
import android.os.Build;
import android.os.IBinder;
import android.os.PowerManager;

/**
 * Foreground media service. It plays no audio itself — the WebView does —
 * it exists to keep the process alive with the screen off (partial wakelock
 * + wifi lock) and to put play/pause/next/prev buttons in the notification,
 * which it forwards into the web app as JavaScript calls.
 */
public class PlaybackService extends Service {
    static final String CHANNEL = "playback";
    static final int NOTE_ID = 1;
    static final String ACT_TOGGLE = "bv.toggle";
    static final String ACT_NEXT = "bv.next";
    static final String ACT_PREV = "bv.prev";

    private static boolean lastPlaying = false;

    private PowerManager.WakeLock wakeLock;
    private WifiManager.WifiLock wifiLock;

    @Override
    public void onCreate() {
        super.onCreate();
        PowerManager pm = (PowerManager) getSystemService(POWER_SERVICE);
        wakeLock = pm.newWakeLock(PowerManager.PARTIAL_WAKE_LOCK, "bookvoice:play");
        wakeLock.acquire();
        WifiManager wm = (WifiManager)
            getApplicationContext().getSystemService(WIFI_SERVICE);
        wifiLock = wm.createWifiLock(WifiManager.WIFI_MODE_FULL_HIGH_PERF,
                                     "bookvoice:wifi");
        wifiLock.acquire();

        NotificationManager nm = getSystemService(NotificationManager.class);
        if (Build.VERSION.SDK_INT >= 26
                && nm.getNotificationChannel(CHANNEL) == null) {
            NotificationChannel ch = new NotificationChannel(
                CHANNEL, "Playback", NotificationManager.IMPORTANCE_LOW);
            ch.setShowBadge(false);
            nm.createNotificationChannel(ch);
        }
    }

    @Override
    public int onStartCommand(Intent intent, int flags, int startId) {
        String action = intent != null ? intent.getAction() : null;
        if (ACT_TOGGLE.equals(action)) js("togglePlay()");
        else if (ACT_NEXT.equals(action)) js("seek(S.cursor+1)");
        else if (ACT_PREV.equals(action)) js("seek(S.cursor-1)");
        startForeground(NOTE_ID, buildNote(lastPlaying));
        return START_STICKY;
    }

    private void js(final String code) {
        final android.webkit.WebView wv = MainActivity.webView;
        if (wv != null) {
            wv.post(new Runnable() {
                @Override
                public void run() {
                    wv.evaluateJavascript(code, null);
                }
            });
        }
    }

    private PendingIntent pi(String action) {
        Intent i = new Intent(this, PlaybackService.class).setAction(action);
        return PendingIntent.getService(this, action.hashCode(), i,
            PendingIntent.FLAG_UPDATE_CURRENT | PendingIntent.FLAG_IMMUTABLE);
    }

    private Notification buildNote(boolean playing) {
        Notification.Builder b = Build.VERSION.SDK_INT >= 26
            ? new Notification.Builder(this, CHANNEL)
            : new Notification.Builder(this);
        Intent open = new Intent(this, MainActivity.class);
        b.setContentTitle("Ponybook")
         .setContentText(playing ? "Reading aloud" : "Paused")
         .setSmallIcon(android.R.drawable.ic_media_play)
         .setOngoing(true)
         .setContentIntent(PendingIntent.getActivity(this, 0, open,
             PendingIntent.FLAG_UPDATE_CURRENT | PendingIntent.FLAG_IMMUTABLE))
         .addAction(new Notification.Action.Builder(
             android.R.drawable.ic_media_previous, "Prev", pi(ACT_PREV)).build())
         .addAction(new Notification.Action.Builder(
             playing ? android.R.drawable.ic_media_pause
                     : android.R.drawable.ic_media_play,
             playing ? "Pause" : "Play", pi(ACT_TOGGLE)).build())
         .addAction(new Notification.Action.Builder(
             android.R.drawable.ic_media_next, "Next", pi(ACT_NEXT)).build())
         .setStyle(new Notification.MediaStyle().setShowActionsInCompactView(0, 1, 2));
        return b.build();
    }

    static void updateState(Context ctx, boolean playing) {
        lastPlaying = playing;
        NotificationManager nm = ctx.getSystemService(NotificationManager.class);
        Intent i = new Intent(ctx, PlaybackService.class);
        // Rebuild the notification through the running service.
        if (Build.VERSION.SDK_INT >= 26) ctx.startForegroundService(i);
        else ctx.startService(i);
    }

    @Override
    public IBinder onBind(Intent intent) { return null; }

    @Override
    public void onDestroy() {
        if (wakeLock != null && wakeLock.isHeld()) wakeLock.release();
        if (wifiLock != null && wifiLock.isHeld()) wifiLock.release();
        stopForeground(true);
        super.onDestroy();
    }
}
