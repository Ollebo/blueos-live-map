# Live Map for BlueOS

A BlueOS extension that sends your vehicle's position and camera video to a live web
map. People you share the mission with can follow the vehicle in a browser, with no app
and no ground station.

It works with any MAVLink vehicle that BlueOS runs: ArduPilot or PX4 drones, rovers,
boats and ROVs.

## What it does

- **Telemetry.** It receives MAVLink from BlueOS's router and forwards position, heading,
  altitude, speed and battery to the map. It samples the stream, so it doesn't use much
  bandwidth on a cellular link.
- **Several vehicles.** Each MAVLink system ID shows up as its own unit, and you can give
  each one a name.
- **Camera video (optional).** It copies a BlueOS camera stream (RTSP) to the mission's
  video ingest without re-encoding, so the Pi's CPU stays free. ffmpeg is restarted
  automatically if the link drops.
- **No manual MAVLink setup.** One button adds the MAVLink endpoint in BlueOS.

The map side is [Ollebo](https://www.ollebo.com) (EU) or [Northamlin](https://northamlin.com)
(US), one platform with a server in each region. You need an account and a mission key.

## Install

1. In BlueOS, open **Extensions**, find **Live Map** and press **Install**.
   (Before the store listing is live, use **Installed > +** with the image
   `DOCKERHUB_USER/blueos-live-map:latest`, and copy the permissions from the `Dockerfile`.)
2. Open **Live Map** from the sidebar.
3. Pick the server (EU or US) and paste the mission key from the mission page of your
   account. Press **Test connection**, then **Save**.
4. Under **MAVLink from BlueOS**, press **Add MAVLink endpoint**. The extension asks
   BlueOS to send MAVLink to `127.0.0.1:14570` over UDP. You can also add it by hand
   under **Autopilot > MAVLink Endpoints** as a *UDP Client* to `127.0.0.1:14570`.
5. To share video: under **Forward a BlueOS camera**, pick a stream, tick
   **Forward this stream to the map** and press **Save**.

## Ports and files

| What | Where |
|---|---|
| Setup page | port 8080 in the container, mapped to a free port on the host; BlueOS opens it from the sidebar |
| MAVLink in | UDP 14570, bound to `127.0.0.1` on the host only |
| Settings | `/usr/blueos/extensions/live-map/ollebo.json` on the host |

The extension talks to BlueOS through `host.docker.internal`:

- `/ardupilot-manager/v1.0/endpoints/` to check for and add the MAVLink endpoint;
- `/mavlink-camera-manager/streams` to list the cameras.

## Development

```bash
docker build -t blueos-live-map:dev .
docker run --rm -p 8080:8080 -p 127.0.0.1:14570:14570/udp \
  --add-host host.docker.internal:host-gateway blueos-live-map:dev

# send test MAVLink (position, heartbeat, battery) from another shell
docker run --rm --network host --entrypoint python3 blueos-live-map:dev \
  /opt/live-map/mav_test.py --host 127.0.0.1 --port 14570
```

Releases: push a tag like `v0.1.0`. GitHub Actions then builds `linux/amd64`,
`linux/arm64` and `linux/arm/v7`, and pushes them to Docker Hub. BlueOS reads the version
from the image label, which the build sets from the tag.

## License

GPL-3.0, because the telemetry part runs as a [MAVProxy](https://github.com/ArduPilot/MAVProxy)
module.
