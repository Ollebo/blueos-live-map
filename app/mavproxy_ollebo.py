#!/usr/bin/env python
'''
Forward selected MAVLink telemetry to the Ollebo API, tagged with
mission_id (mission name), session_id (per-boot UUID), and unit
(per-vehicle sysid + auto-discovered HEARTBEAT metadata).
'''

import os
import os.path
import sys
from pymavlink import mavutil
import errno
import time
import requests
import json
import uuid


from MAVProxy.modules.lib import mp_module
from MAVProxy.modules.lib import mp_util
from MAVProxy.modules.lib import mp_settings


DEFAULT_CONFIG_PATH = '/data/ollebo.json'


def _enum_name(enum_key, value):
    try:
        return mavutil.mavlink.enums[enum_key][value].name
    except (KeyError, AttributeError):
        return value


class ollebo(mp_module.MPModule):
    def __init__(self, mpstate):
        """Initialise module"""
        super(ollebo, self).__init__(mpstate, "ollebo", "Sync Mavlink data to Ollebo.com")
        self.ollebo_settings = mp_settings.MPSettings(
            [('url', str, 'https://api.ollebo.com'),
             ('missionName', str, 'mavproxy'),
             ('missionKey', str, ''),
             ('deviceName', str, ''),
             ('GLOBAL_POSITION_INT', int, 0),
             ('GPS_RAW_INT', int, 0),
             ('HEARTBEAT', int, 0),
             ('MISSION_CURRENT', int, 0),
             ('SYS_STATUS', int, 0),
             ('ARMED', int, 0),
             ])

        self._config_path = os.getenv('OLLEBO_CONFIG_PATH', DEFAULT_CONFIG_PATH)
        self._config_mtime = None
        self._apply_config(self._load_config())

        # One session per module boot; a mission can span many sessions.
        self.sessionId = str(uuid.uuid4())

        # Per-sysid registry of vehicles seen on this MAVLink stream.
        self.units = {}

        #Sampling
        self.sample = 10

        # Mission liveness reporting.
        self._boot_ts = time.time()
        self._mavlink_connected = False
        self._last_heartbeat_ts = 0
        self._last_alive_ts = 0
        self._alive_interval = int(os.getenv('OLLEBO_ALIVE_INTERVAL', '30'))

        # Last-known drone state, merged into a single canonical "telemetry" event
        # (raw per-message MAVLink is reshaped/filtered before it reaches the map).
        self._pos = None            # [lon, lat] decimal degrees
        self._heading = None
        self._alt = None
        self._speed = None
        self._battery = None
        self._model = None
        self._batt_low_sent = False
        self._batt_low = int(os.getenv('OLLEBO_BATTERY_LOW', '20'))

        self.add_command('ollebo', self.test_connect, "Test connection to Ollebo")

        # Handshake with the API on startup: confirm the mission key is valid.
        self._validate_mission_key()

    def _load_config(self):
        '''read config file, fall back per-field to env vars'''
        file_cfg = {}
        try:
            st = os.stat(self._config_path)
            with open(self._config_path, 'r') as f:
                file_cfg = json.load(f)
            self._config_mtime = st.st_mtime
        except (OSError, ValueError):
            self._config_mtime = None

        units = file_cfg.get('units') or {}
        if not isinstance(units, dict):
            units = {}

        return {
            'url': file_cfg.get('url') or os.getenv('OLLEBO_URL', 'https://api.ollebo.com'),
            'missionKey': file_cfg.get('missionKey') or os.getenv('OLLEBO_MISSION_KEY', ''),
            'missionName': file_cfg.get('missionName') or os.getenv('OLLEBO_MISSION_NAME', 'blueos'),
            'deviceName': file_cfg.get('deviceName') or os.getenv('OLLEBO_MISSION_DEVICE_NAME', 'rpi'),
            'units': units,
        }

    def _apply_config(self, cfg):
        self.url = cfg['url']
        self.missionKey = cfg['missionKey']
        self.missionName = cfg['missionName']
        self.deviceName = cfg['deviceName']
        self.unit_names = cfg['units']

    def _maybe_reload_config(self):
        try:
            mtime = os.stat(self._config_path).st_mtime
        except OSError:
            return
        if mtime != self._config_mtime:
            self._apply_config(self._load_config())


    def update(self, state, tnow):
        '''update the threat state'''
        self.state = state

    def test_connect(self, data):
        print("Verify connections to Ollebo")
        testData = {
            "data": "test"
        }
        if self.sendDataAPI(json.dumps(testData)):
            print("Connections was succcess")
        else:
            print("Error in connection")

    def _validate_mission_key(self):
        '''On startup, ask the API whether the mission key is valid and log the reply.

        Degrades gracefully: a 404 (e.g. before the validate endpoint is deployed, or a
        genuinely bad key) just logs a warning and never crashes module load.
        '''
        if not self.missionKey:
            print("Ollebo: no mission key configured yet; skipping validation")
            return
        url = "{0}/mission/validate/{1}".format(self.url, self.missionKey)
        try:
            resp = requests.get(url, timeout=10)
        except requests.exceptions.RequestException as e:
            print("Ollebo: mission key validation unavailable: {0}".format(e))
            return
        if resp.status_code == 200:
            try:
                name = resp.json().get("name")
            except ValueError:
                name = None
            print("Ollebo: mission key valid: {0}".format(name))
        elif resp.status_code == 404:
            print("Ollebo: WARNING mission key INVALID (404)")
        else:
            print("Ollebo: mission key validation unavailable (HTTP {0})".format(resp.status_code))

    def _mission_event(self, event_type, extra=None):
        '''Envelope for a mission-level (non-vehicle) event, e.g. liveness.'''
        payload = {
            "db_insert_time": time.time(),
            "type": event_type,
            "mission_id": str(self.missionName),
            "session_id": str(self.sessionId),
            "device": str(self.deviceName),
        }
        if extra is not None:
            payload["jsonData"] = extra
        return payload

    def _drone_json(self):
        '''jsonData for a canonical drone telemetry event (matches the map's shape).'''
        jd = {
            "assetType": "drone",
            "name": str(self.deviceName) or "drone",
            "visibility": "public",
        }
        if self._model is not None:
            jd["model"] = self._model
        if self._heading is not None:
            jd["heading"] = self._heading
        if self._alt is not None:
            jd["altitude"] = self._alt
        if self._speed is not None:
            jd["speed"] = self._speed
        if self._battery is not None:
            jd["battery"] = self._battery
        return jd

    def _send_telemetry(self):
        '''Emit one clean drone telemetry event from the last-known state.'''
        if self._pos is None:
            return
        payload = {
            "db_insert_time": time.time(),
            "type": "telemetry",
            "device": str(self.deviceName),
            "geopoint": self._pos,
            "jsonData": self._drone_json(),
        }
        self.sendDataAPI(json.dumps(payload))

    def _maybe_low_battery(self):
        '''Drop a low-battery measurement marker (edge-triggered) at the drone's position.'''
        if self._battery is None or self._pos is None:
            return
        if self._battery <= self._batt_low and not self._batt_low_sent:
            self._batt_low_sent = True
            payload = {
                "db_insert_time": time.time(),
                "type": "measurement",
                "device": str(self.deviceName),
                "geopoint": self._pos,
                "data": self._battery,
                "jsonData": {
                    "kind": "battery", "measurement": "battery", "unit": "%",
                    "value": self._battery, "severity": "low",
                    "message": "Low battery {0}%".format(self._battery),
                },
            }
            self.sendDataAPI(json.dumps(payload))
        elif self._battery > self._batt_low + 5:
            self._batt_low_sent = False

    def idle_task(self):
        '''Periodically report the mission is alive and whether MAVLink is live.'''
        if not self.missionKey:
            return
        now = time.time()
        if now - self._last_alive_ts < self._alive_interval:
            return
        self._last_alive_ts = now
        link_up = self._last_heartbeat_ts > 0 and (now - self._last_heartbeat_ts) <= 5
        extra = {"mavlink_connected": link_up, "uptime_s": int(now - self._boot_ts)}
        self.sendDataAPI(json.dumps(self._mission_event("MISSION_ALIVE", extra)))

    def _unit_name(self, sysid):
        return self.unit_names.get(str(sysid)) if self.unit_names else None

    def _unit_tag(self, sysid):
        '''Unit metadata block attached to outgoing events.'''
        entry = self.units.get(sysid)
        if entry is None:
            return {"sysid": sysid, "name": self._unit_name(sysid)}
        return {
            "sysid": entry["sysid"],
            "compid": entry["compid"],
            "name": self._unit_name(sysid),
            "vehicle_type": entry["vehicle_type"],
            "autopilot": entry["autopilot"],
        }

    def _register_unit(self, m):
        '''Upsert the unit registry; emit UNIT_REGISTERED on first sight.

        Returns False if the source should be filtered out (GCS), True otherwise.
        '''
        sysid = m.get_srcSystem()
        if sysid == 255:
            return False

        compid = m.get_srcComponent()
        vehicle_type = None
        autopilot = None
        if m.get_type() == 'HEARTBEAT':
            vehicle_type = _enum_name('MAV_TYPE', m.type)
            autopilot = _enum_name('MAV_AUTOPILOT', m.autopilot)
            if vehicle_type == 'MAV_TYPE_GCS':
                # In case we registered this sysid from a pre-HEARTBEAT message, drop it.
                self.units.pop(sysid, None)
                return False

        now = time.time()
        existing = self.units.get(sysid)
        if existing is None:
            entry = {
                "sysid": sysid,
                "compid": compid,
                "vehicle_type": vehicle_type,
                "autopilot": autopilot,
                "first_seen": now,
                "last_seen": now,
            }
            self.units[sysid] = entry
            # Registry is kept internally (for names/model); UNIT_REGISTERED is not
            # forwarded — it's map noise. Drone identity rides on the telemetry event.
            return True

        existing["last_seen"] = now
        if vehicle_type is not None:
            existing["vehicle_type"] = vehicle_type
        if autopilot is not None:
            existing["autopilot"] = autopilot
        if compid is not None:
            existing["compid"] = compid
        return True

    def addContext(self, m, typeOfMessage):
        '''Build the payload envelope for a mavlink message.'''
        sysid = m.get_srcSystem()
        return {
            "db_insert_time": time.time(),
            "type": typeOfMessage,
            "mission_id": str(self.missionName),
            "session_id": str(self.sessionId),
            "device": str(self.deviceName),
            "unit": self._unit_tag(sysid),
        }

    def _geopoint(self, m):
        '''[lon, lat] in decimal degrees for the API geography(POINT) column.

        MAVLink lat/lon are int degrees * 1e7; the API builds Point(geopoint[0] geopoint[1])
        = Point(lon lat), so order is lon-first.
        '''
        return [m.lon / 1e7, m.lat / 1e7]

    def sendDataAPIOFF(self, jsonData):
        print(jsonData)


    def sendDataAPI(self, jsonData):
        newHeaders = {'Content-type': 'application/json', 'Accept': 'application/json'}
        url = "{0}/event/{1}".format(self.url, self.missionKey)
        print(jsonData)
        try:
            response = requests.put(url,
                                    data=jsonData,
                                    headers=newHeaders,
                                    timeout=10)
            print(response.status_code)

            if response.status_code == 200:
                return True
            else:
                print(response.status_code)
                return False


        except requests.exceptions.HTTPError as errh:
            print("Http Error:", errh)
            return False
        except requests.exceptions.ConnectionError as errc:
            print("Error Connecting:", errc)
            return False
        except requests.exceptions.Timeout as errt:
            print("Timeout Error:", errt)
            return False
        except requests.exceptions.RequestException as err:
            print("OOps: Something Else", err)
        return False


    def mavlink_packet(self, m):
        '''handle mavlink packets'''
        self._maybe_reload_config()
        if not self.missionKey:
            return

        if not self._register_unit(m):
            return

        mtype = m.get_type()

        # Track MAVLink liveness; announce MISSION_CONNECTED on the first vehicle heartbeat.
        if mtype == 'HEARTBEAT':
            self._last_heartbeat_ts = time.time()
            self._model = _enum_name('MAV_TYPE', getattr(m, 'type', None))
            if not self._mavlink_connected:
                self._mavlink_connected = True
                self.sendDataAPI(json.dumps(
                    self._mission_event("MISSION_CONNECTED", {"mavlink_connected": True})))
            return

        # SYS_STATUS carries battery; remember it (merged into telemetry) and flag lows.
        if mtype == 'SYS_STATUS':
            remaining = getattr(m, 'battery_remaining', -1)
            self._battery = remaining if remaining is not None and remaining >= 0 else None
            self._maybe_low_battery()
            return

        # Position -> update last-known state and emit ONE clean drone telemetry event.
        if mtype in ('GLOBAL_POSITION_INT', 'GPS_RAW_INT'):
            self._pos = self._geopoint(m)
            if mtype == 'GLOBAL_POSITION_INT':
                hdg = getattr(m, 'hdg', None)
                if hdg is not None and hdg != 65535:
                    self._heading = hdg / 100.0
                alt = getattr(m, 'relative_alt', None)
                if alt is None:
                    alt = getattr(m, 'alt', None)
                if alt is not None:
                    self._alt = round(alt / 1000.0, 1)
                vx = getattr(m, 'vx', 0) or 0
                vy = getattr(m, 'vy', 0) or 0
                self._speed = round(((vx * vx + vy * vy) ** 0.5) / 100.0, 1)
            else:  # GPS_RAW_INT — only fill heading/speed if GLOBAL_POSITION_INT hasn't
                cog = getattr(m, 'cog', None)
                if self._heading is None and cog is not None and cog != 65535:
                    self._heading = cog / 100.0
                vel = getattr(m, 'vel', None)
                if self._speed is None and vel is not None and vel != 65535:
                    self._speed = round(vel / 100.0, 1)

            # Sample the combined position stream so we don't flood the map.
            self.ollebo_settings.GLOBAL_POSITION_INT = self.ollebo_settings.GLOBAL_POSITION_INT + 1
            if self.ollebo_settings.GLOBAL_POSITION_INT >= self.sample:
                self.ollebo_settings.GLOBAL_POSITION_INT = 0
                self._send_telemetry()
            return

        # Everything else (MISSION_CURRENT, per-message HEARTBEAT telemetry, etc.) is map
        # noise and intentionally dropped. Mission liveness rides on MISSION_ALIVE (idle_task).


def init(mpstate):
    '''initialise module'''
    return ollebo(mpstate)
