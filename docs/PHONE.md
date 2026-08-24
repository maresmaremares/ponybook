# Phone setup

Two ways to use Ponybook on a phone. Both are thin clients: the server
does the work, the phone streams line-by-line audio (with an on-device
cache for re-listens).

## Option A — Android app (APK)

The web app's library page has a **"Get the Android app"** link (the APK
is also at `bookvoice/web/static/Ponybook.apk` in the repo). Compared to
the browser it adds: playback that survives the screen turning off
(foreground media service + wake/wifi locks), lock-screen media buttons,
and it keeps playing across folds/rotations.

1. On the phone, download the APK and open it. Android warns about
   unknown sources — the app is self-signed (a standard debug signature),
   allow the install.
2. First launch shows the setup screen. Enter your server's address:
   `http://<your computer's LAN IP>:8765`
   - Find the IP on the server: `hostname -I` (Linux) or `ipconfig`
     (Windows). It usually looks like `192.168.x.x`.
3. Tap **Test connection**, then **Connect**. The app remembers it.

The app's UI loads from your server, so app updates arrive automatically —
you only ever reinstall the APK when the native shell itself changes.

If the server can't be reached the setup screen returns by itself; the
bundled **Help** page (works offline) walks through everything.

## Option B — Install the web app (PWA)

Open `http://<server>:8765` in the phone browser and use "Add to Home
screen". Note: full PWA installation (service worker, offline shell)
requires HTTPS; over plain LAN HTTP you still get a working app in the
browser, just without install polish. The APK avoids the whole issue.

## Listening away from home (optional)

Ponybook has no authentication, so do NOT port-forward it to the
internet. Instead put your phone and server on a private VPN and use the
VPN address in the app:

- **Tailscale** (easiest): install on both devices, log into the same
  tailnet, then use `http://<server's tailscale IP>:8765` in the app.
  With Tailscale's HTTPS certificates (`tailscale serve`) you can also
  front the app with a real certificate and get the full PWA experience.
- **WireGuard**: same idea, self-hosted.

Everything else (position sync, continue point, casting) follows your
account-less library automatically — every device sees the same books at
the same position.

## Troubleshooting

- **Test fails from the phone, works on the server** — firewall on the
  server is blocking port 8765 for LAN clients.
- **Audio stops when the screen locks (browser)** — that's the browser
  throttling; use the APK for screen-off listening.
- **Old UI after an update** — the app self-refreshes when idle; force it
  by reopening.
