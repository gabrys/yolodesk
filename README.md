# yolodesk

Yolodesk is a self-hosted approval gate for AI coding agents. This repository
contains the AAP server and Web UI, the host-side agent, the Android app, and a
portable Compose deployment.

## Run with Docker Compose

On a Linux host with Docker Compose and `/dev/kvm`, build the APK once and then
start the stack. Compose builds the server image from the local source; no GHCR
login is needed:

```sh
cd yolodesk-apk
./build.sh
cd ..
docker compose -f deploy/compose.yaml up -d --build
```

The stack stores state in the `yolodesk_data` volume and binds port 8787 to
localhost only.

Do not expose port 8787 directly to the internet. Yolodesk relies on a
TLS-terminating reverse proxy for authentication: require Basic Auth for the
Web UI and `/api/agent/*`, and validate the AAP Bearer token on `/api/aap/*`.
The APK download at `/download/yolodesk.apk` and the agent use the same
authenticated service.

Machine-specific production deployment settings, such as the host data path,
domain, and reverse-proxy configuration, belong in the infrastructure
repository that deploys Yolodesk.

## Development

Run the server tests:

```sh
cd yolodesk
python3 -m unittest discover -s tests -v
```

Build the Android app with Docker:

```sh
cd yolodesk-apk
./build.sh
```

Build the server image locally after building the APK:

```sh
docker build -t yolodesk:local -f yolodesk/Dockerfile .
```

Pushes to `main` publish the `main`, `latest`, and commit-SHA image tags to
GHCR. Pushing a `vX.Y.Z` tag additionally publishes the versioned image tag.
These images are for deployments that prefer pulling from GHCR; the sample
Compose above builds locally from source. Publishing the image does not require
making its GHCR package public. GitHub Actions publishes the debug APK in the
image without requiring signing secrets. Since GitHub-hosted runners may use
different debug signing keys across builds, installing a newer APK over an
existing one may fail; uninstall the previous app first if that happens.

The default VM base image is published as a GitHub Release asset. First setup
downloads it when the configuration matches; custom configurations or a
missing release asset fall back to a local build. The VM page's **Rebuild base**
action remains available for explicitly rebuilding the image.