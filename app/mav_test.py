#!/usr/bin/env python3
"""
Send UDP MAVLink test packets to the Ollebo mavproxy and (optionally) verify the
proxy forwarded them to the Ollebo API.

Exercises every message type the ollebo module handles: HEARTBEAT (which also
triggers UNIT_REGISTERED + MISSION_CONNECTED), GPS_RAW_INT, GLOBAL_POSITION_INT,
MISSION_CURRENT and SYS_STATUS. The proxy samples 1-in-10 per type, so we send a
dozen of each to guarantee at least one forward.

Examples:
  # Stream a simulated flight at the deployed proxy and verify it landed in prod:
  python3 mav_test.py --verify --key 6f737b8c-f2ff-4e67-b7ee-abf29a2d7373

  # Demo only against a local `docker run` proxy:
  python3 mav_test.py --host 127.0.0.1 --port 14550

Needs pymavlink for sending (the ghcr.io/ollebo/mavproxy image already has it);
verification uses only the standard library.
"""
import argparse
import json
import sys
import time
import urllib.request

from pymavlink import mavutil

# Message types the proxy forwards, plus the events the first heartbeat triggers.
TELEMETRY_TYPES = ["HEARTBEAT", "GPS_RAW_INT", "GLOBAL_POSITION_INT", "MISSION_CURRENT", "SYS_STATUS"]
EXPECTED_TYPES = ["MISSION_CONNECTED", "UNIT_REGISTERED"] + TELEMETRY_TYPES

# Base point the simulated flight drifts around (Enkullen-ish); lat/lon in degrees.
BASE_LAT = 59.3293
BASE_LON = 18.0686


def _send_heartbeat(mav):
    mav.mav.heartbeat_send(
        mavutil.mavlink.MAV_TYPE_QUADROTOR,
        mavutil.mavlink.MAV_AUTOPILOT_ARDUPILOTMEGA,
        mavutil.mavlink.MAV_MODE_FLAG_SAFETY_ARMED,
        0,
        mavutil.mavlink.MAV_STATE_ACTIVE,
    )


def _send_gps_raw_int(mav, i):
    lat = int((BASE_LAT + i * 1e-5) * 1e7)
    lon = int((BASE_LON + i * 1e-5) * 1e7)
    mav.mav.gps_raw_int_send(
        int(time.time() * 1e6) & 0xFFFFFFFFFFFFFFFF,  # time_usec
        mavutil.mavlink.GPS_FIX_TYPE_3D_FIX,          # fix_type
        lat, lon, 100000,                              # lat, lon, alt(mm)
        121, 200,                                      # eph, epv
        500, 0,                                        # vel(cm/s), cog(cdeg)
        12,                                            # satellites_visible
    )


def _send_global_position_int(mav, i):
    lat = int((BASE_LAT + i * 1e-5) * 1e7)
    lon = int((BASE_LON + i * 1e-5) * 1e7)
    mav.mav.global_position_int_send(
        int(time.time() * 1000) & 0xFFFFFFFF,  # time_boot_ms
        lat, lon, 100000, 50000,                # lat, lon, alt(mm), relative_alt(mm)
        100, 0, -50,                            # vx, vy, vz (cm/s)
        45 * 100,                               # hdg (cdeg)
    )


def _send_mission_current(mav, i):
    # MISSION_CURRENT's field set varies by pymavlink/dialect version. The module reads
    # mission_mode + mission_state, so try the richest signature first and fall back.
    seq = i % 5
    state = getattr(mavutil.mavlink, "MISSION_STATE_ACTIVE", 1)
    for kwargs in (
        dict(seq=seq, total=5, mission_state=state, mission_mode=1),
        dict(seq=seq, mission_state=state, mission_mode=1),
        dict(seq=seq),
    ):
        try:
            mav.mav.mission_current_send(**kwargs)
            return
        except TypeError:
            continue
    mav.mav.mission_current_send(seq)


def _send_sys_status(mav, i):
    remaining = max(5, 95 - i)  # drain the battery a little each round
    mav.mav.sys_status_send(
        0, 0, 0,            # sensors present/enabled/health bitmasks
        500,                # load (0.1%)
        12500, 1500, remaining,  # voltage_battery(mV), current_battery(cA), battery_remaining(%)
        0,                  # drop_rate_comm
        0, 0, 0, 0, 0, 0,   # errors_comm, errors_count1..4, (errors_count4)
    )


SENDERS = {
    "HEARTBEAT": lambda mav, i: _send_heartbeat(mav),
    "GPS_RAW_INT": _send_gps_raw_int,
    "GLOBAL_POSITION_INT": _send_global_position_int,
    "MISSION_CURRENT": _send_mission_current,
    "SYS_STATUS": _send_sys_status,
}


def send(args):
    target = "udpout:{0}:{1}".format(args.host, args.port)
    print("Connecting to {0} as sysid={1} compid={2}".format(target, args.sysid, args.compid))
    mav = mavutil.mavlink_connection(target, source_system=args.sysid, source_component=args.compid)

    # First heartbeat establishes the link -> UNIT_REGISTERED + MISSION_CONNECTED.
    _send_heartbeat(mav)
    time.sleep(0.2)

    types = args.types or TELEMETRY_TYPES
    sent = {t: 0 for t in types}
    skipped = set()
    delay = 1.0 / args.rate if args.rate > 0 else 0

    print("Sending {0} of each type: {1}".format(args.per_type, ", ".join(types)))
    for i in range(args.per_type):
        for t in types:
            if t in skipped:
                continue
            try:
                SENDERS[t](mav, i)
                sent[t] += 1
            except Exception as e:  # dialect mismatch etc. -- skip just this type
                skipped.add(t)
                print("  WARN: skipping {0}: {1}".format(t, e))
            if delay:
                time.sleep(delay)

    print("\nSent summary:")
    for t in types:
        print("  {0:<20} {1}".format(t, sent[t]))
    if skipped:
        print("  (skipped: {0})".format(", ".join(sorted(skipped))))
    return [t for t in types if t not in skipped]


def verify(args, sent_types):
    url = "{0}/event/{1}/recent?minutes={2}".format(args.api_url.rstrip("/"), args.key, args.minutes)
    print("\nWaiting {0}s, then verifying via {1}".format(args.settle, url))
    time.sleep(args.settle)
    try:
        with urllib.request.urlopen(url, timeout=15) as resp:
            rows = json.loads(resp.read().decode("utf-8"))
    except Exception as e:
        print("VERIFY ERROR: could not read recent events: {0}".format(e))
        return 1

    counts = {}
    for r in rows:
        t = r.get("type")
        counts[t] = counts.get(t, 0) + 1

    # Required: every telemetry data type we actually sent -- these forward on every run.
    required = [t for t in TELEMETRY_TYPES if t in sent_types]
    print("\nReceived in API (last {0} min): {1} rows".format(args.minutes, len(rows)))
    print("Data types:")
    ok = True
    for t in required:
        n = counts.get(t, 0)
        print("  [{0}] {1:<20} {2}".format("PASS" if n else "FAIL", t, n))
        if not n:
            ok = False

    # Informational: these fire once per proxy boot / first sighting of a sysid, so a 0
    # just means the proxy already saw this vehicle this boot -- not a failure.
    print("Connection events (once per proxy boot / sysid):")
    for t in ("MISSION_CONNECTED", "UNIT_REGISTERED"):
        n = counts.get(t, 0)
        note = "" if n else "  (already connected this boot -- restart proxy or use a new --sysid to see it)"
        print("  [{0}] {1:<20} {2}{3}".format("seen" if n else "  - ", t, n, note))
    if counts.get("MISSION_ALIVE"):
        print("  [seen] {0:<20} {1}  (emitted by the proxy itself, not this test)".format("MISSION_ALIVE", counts["MISSION_ALIVE"]))

    print("\n{0}".format("ALL SENT DATA TYPES RECEIVED" if ok else "MISSING DATA TYPES -- check proxy logs / mission key"))
    return 0 if ok else 1


def main():
    p = argparse.ArgumentParser(description="Send MAVLink test packets to the Ollebo mavproxy.")
    p.add_argument("--host", default="127.0.0.1", help="extension host (default: 127.0.0.1)")
    p.add_argument("--port", type=int, default=14570, help="extension MAVLink UDP port (default: 14570)")
    p.add_argument("--sysid", type=int, default=1, help="source system id (must not be 255)")
    p.add_argument("--compid", type=int, default=1, help="source component id")
    p.add_argument("--per-type", type=int, default=12, help="messages per type (>=10 to clear sampling)")
    p.add_argument("--rate", type=float, default=10.0, help="messages per second (0 = as fast as possible)")
    p.add_argument("--types", nargs="*", choices=TELEMETRY_TYPES, help="subset of types to send (default: all)")
    p.add_argument("--verify", action="store_true", help="after sending, check the API received them")
    p.add_argument("--api-url", default="https://api.ollebo.com", help="Ollebo API base URL")
    p.add_argument("--key", help="mission key (required with --verify)")
    p.add_argument("--minutes", type=int, default=5, help="verify window in minutes")
    p.add_argument("--settle", type=float, default=3.0, help="seconds to wait before verifying")
    args = p.parse_args()

    if args.sysid == 255:
        p.error("--sysid 255 is the GCS id and is filtered by the proxy; use 1")
    if args.verify and not args.key:
        p.error("--verify requires --key")

    sent_types = send(args)
    if args.verify:
        sys.exit(verify(args, sent_types))


if __name__ == "__main__":
    main()
