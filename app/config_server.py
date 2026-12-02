#!/usr/bin/env python3
'''Configurator web UI for the ollebo MAVProxy module.

Reads / writes a JSON config file (default /data/ollebo.json) that the
ollebo MAVProxy module consumes. Includes a Test button that PUTs a
small probe payload to {url}/event/{missionKey} so the operator can
validate the mission key before saving.

Also runs the boot handshake ({url}/mission/{missionKey}/hello), which mints a
live-video stream for the mission and hands back the RTSP endpoint the operator
points the drone's camera at.
'''

import json
import os
import os.path
import shutil
import subprocess
import tempfile
import threading
import time

from urllib.parse import quote, urlsplit, urlunsplit

import requests
from flask import Flask, jsonify, render_template, request


CONFIG_PATH = os.getenv('OLLEBO_CONFIG_PATH', '/data/ollebo.json')
UI_PORT = int(os.getenv('OLLEBO_UI_PORT', '8080'))
VERSION = os.getenv('EXTENSION_VERSION', '0.1.0')

# BlueOS integration. The extension runs in its own container; BlueOS services are
# reached through nginx on the host (host.docker.internal is set in the Dockerfile's
# permissions label). The MAVLink router sends to MAVLINK_PORT on the host loopback,
# which Docker forwards into this container.
BLUEOS_HOST = os.getenv('BLUEOS_HOST', 'http://host.docker.internal')
MAVLINK_PORT = int(os.getenv('MAVLINK_PORT', '14570'))
ENDPOINT_NAME = 'Live map extension'
ENDPOINT_OWNER = 'ollebo-live-map'

DEFAULTS = {
    'url': os.getenv('OLLEBO_URL', 'https://api.ollebo.com'),
    'missionKey': os.getenv('OLLEBO_MISSION_KEY', ''),
    'missionName': os.getenv('OLLEBO_MISSION_NAME', 'blueos'),
    'deviceName': os.getenv('OLLEBO_MISSION_DEVICE_NAME', 'blueos'),
    'units': {},
    'videoSource': '',
    'forwardVideo': False,
}

app = Flask(__name__)


def read_config():
    try:
        with open(CONFIG_PATH, 'r') as f:
            cfg = json.load(f)
    except (OSError, ValueError):
        cfg = {}

    merged = dict(DEFAULTS)
    for k in ('url', 'missionKey', 'missionName', 'deviceName'):
        if cfg.get(k):
            merged[k] = cfg[k]
    units = cfg.get('units')
    merged['units'] = units if isinstance(units, dict) else {}
    merged['videoSource'] = cfg.get('videoSource') or ''
    merged['forwardVideo'] = bool(cfg.get('forwardVideo'))
    video = cfg.get('video')
    merged['video'] = video if isinstance(video, dict) else None
    merged['status'] = cfg.get('status', 'unconfigured' if not merged['missionKey'] else 'unknown')
    merged['lastTestAt'] = cfg.get('lastTestAt')
    merged['lastTestError'] = cfg.get('lastTestError')
    return merged


def write_config(cfg):
    directory = os.path.dirname(CONFIG_PATH) or '.'
    os.makedirs(directory, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix='.ollebo.', dir=directory)
    try:
        with os.fdopen(fd, 'w') as f:
            json.dump(cfg, f, indent=2)
        os.replace(tmp_path, CONFIG_PATH)
    except Exception:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def store_video(view):
    '''Persist just the video block, leaving the saved settings untouched.'''
    try:
        with open(CONFIG_PATH, 'r') as f:
            cfg = json.load(f)
    except (OSError, ValueError):
        cfg = {}
    cfg['video'] = view
    write_config(cfg)


def probe(url, mission_key):
    '''PUT a test payload to {url}/event/{missionKey}. Mirrors sendDataAPI.'''
    if not url or not mission_key:
        return False, None, 'url and missionKey are required'
    endpoint = '{0}/event/{1}'.format(url.rstrip('/'), mission_key)
    headers = {'Content-type': 'application/json', 'Accept': 'application/json'}
    try:
        resp = requests.put(endpoint, data=json.dumps({'data': 'test'}),
                            headers=headers, timeout=10)
        if resp.status_code == 200:
            return True, 200, None
        return False, resp.status_code, 'HTTP {0}'.format(resp.status_code)
    except requests.exceptions.ConnectionError as e:
        return False, None, 'Connection error: {0}'.format(e)
    except requests.exceptions.Timeout as e:
        return False, None, 'Timeout: {0}'.format(e)
    except requests.exceptions.HTTPError as e:
        return False, None, 'HTTP error: {0}'.format(e)
    except requests.exceptions.RequestException as e:
        return False, None, 'Request error: {0}'.format(e)


def hello(url, mission_key, device_name=None):
    '''GET {url}/mission/{missionKey}/hello — the boot handshake.

    Each call registers a fresh video stream for the mission, so it is only
    made on demand (button / first save), never on page load.
    '''
    if not url or not mission_key:
        return None, 'url and missionKey are required'
    endpoint = '{0}/mission/{1}/hello'.format(url.rstrip('/'), mission_key)
    params = {'device': device_name} if device_name else None
    try:
        resp = requests.get(endpoint, params=params, timeout=15)
    except requests.exceptions.ConnectionError as e:
        return None, 'Connection error: {0}'.format(e)
    except requests.exceptions.Timeout as e:
        return None, 'Timeout: {0}'.format(e)
    except requests.exceptions.RequestException as e:
        return None, 'Request error: {0}'.format(e)
    if resp.status_code == 404:
        return None, 'Mission not found — check the mission key'
    if resp.status_code != 200:
        return None, 'HTTP {0}'.format(resp.status_code)
    try:
        return resp.json(), None
    except ValueError:
        return None, 'Handshake returned a non-JSON body'


def with_credentials(url, username, password):
    '''rtsps://host/id -> rtsps://user:pass@host/id, the form encoders paste.'''
    if not url or not username or not password:
        return url
    parts = urlsplit(url)
    netloc = '{0}:{1}@{2}'.format(quote(username, safe=''), quote(password, safe=''),
                                  parts.netloc)
    return urlunsplit((parts.scheme, netloc, parts.path, parts.query, parts.fragment))


def video_view(video, mission_key):
    '''Flatten the handshake's video block into what the page shows the operator.'''
    if not isinstance(video, dict):
        return None
    publish = video.get('publish') or {}
    playback = video.get('playback') or {}
    username = publish.get('username')
    password = publish.get('password')
    secure_url = publish.get('rtsps_url')
    plain_url = publish.get('rtsp_url')
    if not secure_url and not plain_url:
        return None
    return {
        'missionKey': mission_key,
        'streamId': video.get('stream_id'),
        'deviceName': video.get('device_name'),
        'publishUrl': with_credentials(secure_url or plain_url, username, password),
        'publishUrlPlain': with_credentials(plain_url, username, password) if plain_url else None,
        'serverUrl': secure_url or plain_url,
        'username': username,
        'password': password,
        'hls': playback.get('hls'),
        'webrtc': playback.get('webrtc'),
        'fetchedAt': time.time(),
    }


def fetch_video(payload):
    '''Run the handshake and persist the resulting stream. Returns (view, error).'''
    data, error = hello(payload['url'], payload['missionKey'], payload['deviceName'])
    if error:
        return None, error
    view = video_view(data.get('video'), payload['missionKey'])
    if not view:
        return None, 'The API returned no video stream for this mission'
    try:
        store_video(view)
    except OSError as e:
        return view, 'Stream created but could not be saved: {0}'.format(e)
    return view, None


def form_payload():
    body = request.get_json(silent=True) or {}
    units_in = body.get('units')
    units = {}
    if isinstance(units_in, dict):
        for sysid, name in units_in.items():
            sysid_str = str(sysid).strip()
            name_str = (name or '').strip() if isinstance(name, str) else ''
            if sysid_str and name_str:
                units[sysid_str] = name_str
    return {
        'url': (body.get('url') or '').strip(),
        'missionKey': (body.get('missionKey') or '').strip(),
        'missionName': (body.get('missionName') or '').strip(),
        'deviceName': (body.get('deviceName') or '').strip(),
        'units': units,
        'videoSource': (body.get('videoSource') or '').strip(),
        'forwardVideo': bool(body.get('forwardVideo')),
    }


@app.route('/')
def index():
    return render_template('index.html', config=read_config())


@app.route('/config', methods=['GET'])
def get_config():
    return jsonify(read_config())


@app.route('/test', methods=['POST'])
def test():
    payload = form_payload()
    ok, status_code, error = probe(payload['url'], payload['missionKey'])
    return jsonify({'ok': ok, 'status_code': status_code, 'error': error})


@app.route('/video', methods=['POST'])
def video():
    payload = form_payload()
    view, error = fetch_video(payload)
    forwarder.wake()
    return jsonify({'ok': bool(view) and not error, 'error': error, 'video': view})


@app.route('/save', methods=['POST'])
def save():
    payload = form_payload()
    ok, status_code, error = probe(payload['url'], payload['missionKey'])
    video_cfg = read_config()['video']
    if video_cfg and video_cfg.get('missionKey') != payload['missionKey']:
        video_cfg = None
    cfg = {
        'url': payload['url'],
        'missionKey': payload['missionKey'],
        'missionName': payload['missionName'] or DEFAULTS['missionName'],
        'deviceName': payload['deviceName'] or DEFAULTS['deviceName'],
        'units': payload['units'],
        'videoSource': payload['videoSource'],
        'forwardVideo': payload['forwardVideo'],
        'status': 'connected' if ok else 'error',
        'lastTestAt': time.time(),
        'lastTestError': error,
        'video': video_cfg,
    }
    try:
        write_config(cfg)
    except OSError as e:
        return jsonify({'ok': False, 'error': 'Could not write config: {0}'.format(e)}), 500
    # First good save also claims a video stream, so the operator gets the RTSP
    # endpoint without a second click. Best-effort: video never blocks a save.
    if ok and not video_cfg:
        view, _ = fetch_video(payload)
        if view:
            cfg['video'] = view
    forwarder.wake()
    return jsonify({'ok': ok, 'status_code': status_code, 'error': error, 'config': cfg})


# --- BlueOS -------------------------------------------------------------------

@app.route('/register_service')
def register_service():
    '''BlueOS polls this to put the extension in its sidebar.'''
    return jsonify({
        'name': 'Live Map',
        'description': 'Send telemetry and camera video from this vehicle to a live web map.',
        'icon': 'mdi-map-marker-radius',
        'company': 'Ollebo',
        'version': VERSION,
        'new_page': False,
        'webpage': 'https://github.com/Ollebo/blueos-live-map',
        'api': '',
    })


def our_endpoint():
    return {
        'name': ENDPOINT_NAME,
        'owner': ENDPOINT_OWNER,
        'connection_type': 'udpout',
        'place': '127.0.0.1',
        'argument': MAVLINK_PORT,
        'persistent': True,
        'protected': False,
        'enabled': True,
    }


ENDPOINTS_URL = '{0}/ardupilot-manager/v1.0/endpoints/'.format(BLUEOS_HOST)


@app.route('/blueos/endpoint', methods=['GET'])
def endpoint_status():
    '''Is the MAVLink router already sending to this extension?'''
    try:
        resp = requests.get(ENDPOINTS_URL, timeout=5)
        resp.raise_for_status()
        endpoints = resp.json()
    except (requests.exceptions.RequestException, ValueError) as e:
        return jsonify({'reachable': False, 'exists': False, 'error': str(e), 'port': MAVLINK_PORT})
    exists = any(
        isinstance(ep, dict)
        and ep.get('connection_type') == 'udpout'
        and ep.get('argument') == MAVLINK_PORT
        and ep.get('place') in ('127.0.0.1', 'localhost')
        for ep in endpoints)
    return jsonify({'reachable': True, 'exists': exists, 'error': None, 'port': MAVLINK_PORT})


@app.route('/blueos/endpoint', methods=['POST'])
def endpoint_create():
    '''Add a UDP client endpoint in BlueOS that sends MAVLink to this extension.'''
    try:
        resp = requests.post(ENDPOINTS_URL, json=[our_endpoint()], timeout=10)
    except requests.exceptions.RequestException as e:
        return jsonify({'ok': False, 'error': 'BlueOS not reachable: {0}'.format(e)})
    if resp.status_code in (200, 201):
        return jsonify({'ok': True, 'error': None})
    return jsonify({'ok': False, 'error': 'BlueOS said HTTP {0}: {1}'.format(
        resp.status_code, resp.text[:300])})


def find_rtsp(node, found):
    if isinstance(node, str):
        if node.startswith('rtsp://') and node not in found:
            found.append(node)
    elif isinstance(node, dict):
        for value in node.values():
            find_rtsp(value, found)
    elif isinstance(node, list):
        for value in node:
            find_rtsp(value, found)
    return found


@app.route('/blueos/streams', methods=['GET'])
def blueos_streams():
    '''RTSP streams that BlueOS's camera manager is serving, best-effort.'''
    try:
        resp = requests.get('{0}/mavlink-camera-manager/streams'.format(BLUEOS_HOST), timeout=5)
        resp.raise_for_status()
        streams = find_rtsp(resp.json(), [])
    except (requests.exceptions.RequestException, ValueError) as e:
        return jsonify({'streams': [], 'error': str(e)})
    # The camera manager reports its own LAN address; inside this container the
    # host is reached through host.docker.internal instead.
    host = urlsplit(BLUEOS_HOST).hostname
    local = [urlunsplit(('rtsp', '{0}:{1}'.format(host, urlsplit(s).port or 8554),
                         urlsplit(s).path, urlsplit(s).query, '')) for s in streams]
    return jsonify({'streams': [{'url': s, 'local': l} for s, l in zip(streams, local)],
                    'error': None})


@app.route('/video/status', methods=['GET'])
def video_status():
    return jsonify(forwarder.status())


class VideoForwarder(object):
    '''Keeps one ffmpeg running that copies the chosen camera stream to the
    mission's publish URL. Restarts it with a back-off when it exits.'''

    def __init__(self):
        self._proc = None
        self._args = None
        self._state = 'off'
        self._error = None
        self._started_at = None
        self._event = threading.Event()
        self._lock = threading.Lock()

    def wake(self):
        self._event.set()

    def status(self):
        with self._lock:
            return {'state': self._state, 'error': self._error, 'since': self._started_at,
                    'ffmpeg': bool(shutil.which('ffmpeg'))}

    def _wanted(self):
        cfg = read_config()
        video = cfg.get('video') or {}
        if not cfg.get('forwardVideo') or not cfg.get('videoSource'):
            return None
        target = video.get('publishUrl')
        if not target:
            return None
        return ['ffmpeg', '-hide_banner', '-loglevel', 'error',
                '-rtsp_transport', 'tcp', '-i', cfg['videoSource'],
                '-c', 'copy', '-an',
                '-f', 'rtsp', '-rtsp_transport', 'tcp', target]

    def _stop(self):
        if self._proc and self._proc.poll() is None:
            self._proc.terminate()
            try:
                self._proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self._proc.kill()
        self._proc = None

    def run(self):
        backoff = 2
        while True:
            args = self._wanted()
            running = self._proc is not None and self._proc.poll() is None
            if args != self._args or (args and not running):
                if self._proc is not None and self._proc.poll() is not None and args == self._args:
                    err = (self._proc.stderr.read() or b'').decode('utf-8', 'replace')[-300:]
                    with self._lock:
                        self._state, self._error = 'retrying', err.strip() or 'ffmpeg exited'
                    self._event.wait(backoff)
                    self._event.clear()
                    backoff = min(backoff * 2, 60)
                self._stop()
                self._args = args
                if args:
                    if not shutil.which('ffmpeg'):
                        with self._lock:
                            self._state, self._error = 'error', 'ffmpeg is not installed'
                    else:
                        self._proc = subprocess.Popen(args, stdout=subprocess.DEVNULL,
                                                      stderr=subprocess.PIPE)
                        with self._lock:
                            self._state, self._started_at = 'running', time.time()
                else:
                    with self._lock:
                        self._state, self._error = 'off', None
            elif running and self._started_at and time.time() - self._started_at > 15:
                # Up for a while: the last failure is history.
                backoff = 2
                with self._lock:
                    self._error = None
            self._event.wait(5)
            self._event.clear()


forwarder = VideoForwarder()


if __name__ == '__main__':
    threading.Thread(target=forwarder.run, daemon=True).start()
    app.run(host='0.0.0.0', port=UI_PORT)
