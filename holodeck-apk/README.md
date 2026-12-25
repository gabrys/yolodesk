# Yolodesk Android app

A native Android app that wraps the [Yolodesk](../holodeck/README.md) Web UI in a
WebView. On first launch, enter the Yolodesk URL, username and password.
The app checks the connection and saves the settings on the device. Use the
HTTP Basic Auth credentials for the server that serves the Web UI. The same
connection settings are used for notifications.

The app uses the `com.github.gabrys.yolodesk` application ID and can be
installed alongside Holodeck. Saved passwords are encrypted with an AES-GCM key
generated and held by Android Keystore. Remote servers must use HTTPS; HTTP is
allowed only for localhost.

## Building

```sh
./build.sh          # release (debug key unless signing env vars are set) -> dist/yolodesk.apk
./build.sh debug    # debug
```

The build runs in Docker (`Dockerfile`: JDK 17, Android SDK 34, Gradle 8.7).
For signed releases, set `YOLODESK_SIGNING_KEYSTORE`,
`YOLODESK_SIGNING_KEYSTORE_PASSWORD`, `YOLODESK_SIGNING_KEY_ALIAS`, and
`YOLODESK_SIGNING_KEY_PASSWORD`. The keystore file must be inside this project
directory and `YOLODESK_SIGNING_KEYSTORE` must use its `/project/...` path
inside the build container. Keep the keystore private and stable between
releases.

## Files

| Path | What it is |
|---|---|
| `app/src/main/java/pl/lastlook/holodeck/` | App code (WebView, Holodeck client, notifications) |
| `app/src/main/assets/holodeck_placeholder.html` | Loading screen shown before the connection is up |
| `app/src/main/res/` | Icons, theme, strings |
