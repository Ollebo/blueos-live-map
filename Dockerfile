FROM python:3.11-slim-bookworm

# Set from the git tag in CI; BlueOS expects LABEL version to match the image tag.
ARG VERSION=0.1.0

# ffmpeg forwards a camera stream; gcc/libxml2 are only needed when a wheel is
# missing for the board's architecture (pymavlink, lxml on armv7).
RUN apt-get update && \
    apt-get install -y --no-install-recommends ffmpeg && \
    rm -rf /var/lib/apt/lists/*

RUN apt-get update && \
    apt-get install -y --no-install-recommends gcc libc6-dev libxml2-dev libxslt1-dev && \
    pip install --no-cache-dir --extra-index-url https://www.piwheels.org/simple \
        requests Flask MAVProxy future lxml && \
    apt-get purge -y gcc libc6-dev libxml2-dev libxslt1-dev && apt-get autoremove -y && \
    rm -rf /var/lib/apt/lists/*

COPY app/ /tmp/app/
RUN MODDIR="$(python3 -c 'import MAVProxy, os; print(os.path.join(os.path.dirname(MAVProxy.__file__), "modules"))')" && \
    cp /tmp/app/mavproxy_ollebo.py /tmp/app/config_server.py "$MODDIR/" && \
    cp -r /tmp/app/templates "$MODDIR/" && \
    mkdir -p /opt/live-map && cp /tmp/app/mav_test.py /opt/live-map/ && \
    rm -rf /tmp/app

COPY entrypoint.sh /entrypoint.sh

ENV OLLEBO_CONFIG_PATH=/data/ollebo.json \
    OLLEBO_UI_PORT=8080 \
    MAVLINK_PORT=14570 \
    BLUEOS_HOST=http://host.docker.internal \
    EXTENSION_VERSION=${VERSION} \
    OLLEBO_MISSION_NAME=blueos \
    OLLEBO_MISSION_DEVICE_NAME=blueos

EXPOSE 8080/tcp
EXPOSE 14570/udp

LABEL version="${VERSION}"
LABEL permissions='\
{\
  "ExposedPorts": {\
    "8080/tcp": {},\
    "14570/udp": {}\
  },\
  "HostConfig": {\
    "Binds": [\
      "/usr/blueos/extensions/live-map:/data"\
    ],\
    "ExtraHosts": [\
      "host.docker.internal:host-gateway"\
    ],\
    "PortBindings": {\
      "8080/tcp": [{"HostPort": ""}],\
      "14570/udp": [{"HostIp": "127.0.0.1", "HostPort": "14570"}]\
    }\
  }\
}'
LABEL authors='[\
  {"name": "Ollebo", "email": "hello@ollebo.com"}\
]'
LABEL company='{\
  "about": "Live web maps for drones, rovers and boats",\
  "name": "Ollebo",\
  "email": "hello@ollebo.com"\
}'
LABEL readme="https://raw.githubusercontent.com/Ollebo/blueos-live-map/{tag}/README.md"
LABEL links='{\
  "source": "https://github.com/Ollebo/blueos-live-map",\
  "website": "https://www.ollebo.com",\
  "documentation": "https://github.com/Ollebo/blueos-live-map#readme"\
}'
LABEL type="tool"
LABEL tags='["mapping", "telemetry", "video", "data-collection"]'
LABEL requirements="core >= 1.1"

CMD ["/entrypoint.sh"]
