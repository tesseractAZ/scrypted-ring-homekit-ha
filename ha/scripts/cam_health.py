#!/usr/bin/env python3
"""Camera-health watchdog probe (Ring -> Scrypted single engine). v3

Actively fetches each of the 9 Scrypted webhook snapshot URLs on :11080 and
reports honest per-camera liveness AND degradation.

Why NOT /api/camera_proxy: it returns HTTP 200 + a STALE cached JPEG when the
upstream camera is dead, so it can't detect failure. The :11080 webhook is
honest: valid->200 fresh JPEG, bad token->401, bad/dead device->error.

Detects (v3 hardening, after the <cam_3> wedge the old logic missed):
  - down   : hard failure (non-200 / tiny) for DOWN_AFTER consecutive probes.
  - frozen : BYTE-IDENTICAL JPEG for FREEZE_PROBES consecutive probes.
             HONEST NAMING (corrected): this is a STALE SNAPSHOT, not proof of a
             wedged camera. On a snapshot timeout the webhook serves Scrypted's
             CACHED last-good JPEG - HTTP 200, full size - so the probe scores it
             a success and only the identical hash betrays it. The tier therefore
             measures "the snapshot request is timing out and we are being served
             cache", which is inherently bursty and rotates across cameras (it
             falls hardest on the BUSIEST ones). Treat it as a snapshot-pipeline
             signal, not as a per-camera hardware verdict. A probe slower than
             SLOW_SECS that returns a DIFFERENT frame mid-streak (a timed-out
             request served a cache that changed since the last probe) carries
             the streak instead of resetting it; see TIMED-OUT RE-FRAME.
  - slow   : takePicture latency > SLOW_SECS for SLOW_AFTER consecutive probes
             (degraded / near-timeout). NOTE the probe fires all 9 cameras
             concurrently, so a healthy camera can transiently spike to 4-7s from
             contention; SLOW_SECS sits ABOVE that band so only a genuinely-stalled
             source (the wedge ran ~10s / near the 15s timeout) trips it. FREEZE is
             the primary wedge catcher; SLOW is a conservative near-death backstop.

Emits ONE JSON object to stdout (parsed by the command_line sensor), and leaves
each good frame in SPOOL_DIR for cam_vision.py (see SHARED FRAMES).
"""
import json, hashlib, os, statistics, time, urllib.request, urllib.error
from concurrent.futures import ThreadPoolExecutor

# Scrypted's HTTP port on THIS host: Core and the Scrypted app both run on the host network,
# so loopback survives a change of the host's LAN address (as on 2026-11-13). A Scrypted on
# another machine needs that machine's address here instead.
HOST = "127.0.0.1:11080"
CAMS = [
    ("<cam_1>", "<device_id_1>", "<webhook_token>"),
    ("<cam_2>", "<device_id_2>", "<webhook_token>"),
    ("<cam_3>", "<device_id_3>", "<webhook_token>"),
    ("<cam_4>", "<device_id_4>", "<webhook_token>"),
    ("<cam_5>", "<device_id_5>", "<webhook_token>"),
    ("<cam_6>", "<device_id_6>", "<webhook_token>"),
    ("<cam_7>", "<device_id_7>", "<webhook_token>"),
    ("<cam_8>", "<device_id_8>", "<webhook_token>"),
    ("<cam_9>", "<device_id_9>", "<webhook_token>"),
]
STATE = "/config/.cam_health_state.json"
MIN_BYTES = 2000        # smaller => error placeholder, not a real frame
DOWN_AFTER = 2          # consecutive hard-fails before 'down'
FREEZE_PROBES = 5       # identical JPEG for this many consecutive probes => frozen (~10 min);
                        # up to FREEZE_CARRY_MAX of them may be a changed frame on a slow
                        # probe (see TIMED-OUT RE-FRAME)
SLOW_SECS = 9.0         # >this = degraded/near-timeout. Above the 4-7s concurrent-probe
                        # contention band so healthy cameras aren't false-flagged.
SLOW_AFTER = 2          # ...for this many consecutive probes (tolerate one-off spikes)
TIMEOUT = 15
# TIMED-OUT RE-FRAME (2026-12-01). On 2026-11-28 one camera served cached frames
# for about an hour. Mid-stall, a probe that hit Scrypted's 10 s snapshot timeout
# (10.1 s) returned a DIFFERENT cached frame, which reset the identical-frame
# streak; the next probes were fast and identical but under FREEZE_PROBES, so the
# camera left the degraded tier for 6 min, the 30-min degraded hold restarted, and
# the page came 50 min after the first stale frame instead of 40. A probe slower
# than SLOW_SECS that changes the hash in the middle of a streak is therefore
# counted as one more cached frame instead of a reset. Two bounds keep a camera
# that really is producing new frames, only slowly, from being held stale:
#   - a carry needs a streak in progress (the previous probe repeated its
#     predecessor), so a slow camera with a new frame on every probe never
#     carries, and a second change in a row ends the streak;
#   - at most FREEZE_CARRY_MAX carries per streak. With 2, a camera that shows a
#     new frame at least once every FREEZE_PROBES probes stays frozen for at most
#     2 x FREEZE_PROBES probes (20 min) on carries, under the 30-min degraded
#     hold, so carries alone cannot page it; 3 would allow exactly 30 min.
# A third condition keeps the premise true: fewer than DOWN_AFTER misses since
# the last good probe. A miss keeps the streak, so once a camera has been
# reported down its streak dates from before the outage and the first new frame
# after it is new content, not one more cached frame. A single miss inside the
# tolerance still carries (the camera never left for the down tier).
# The fleet tier is unchanged: stale_count counts only frames identical to their
# previous probe. The state keys "carries" and "carried" are written only while
# non-zero, so a fleet without carries writes the same state as before.
FREEZE_CARRY_MAX = 2
HOLD_GAP_S = 200     # the scan is 120 s: a later run follows a gap
BOOT_ID = "/proc/sys/kernel/random/boot_id"   # changes at every host boot
# HELD ON A MISS (2026-12-09). The first failed probe of a camera already in a
# degraded tier leaves it in that tier; only a good probe takes it out. A failed
# probe says nothing about recovery, yet it used to empty frozen_count: on
# 2026-12-08 a camera stale for 23 h answered one probe with HTTP 500 while a
# Scrypted plugin updated itself, the 30-min degraded hold restarted, and the
# phone was paged again at night for the fault it had already paged. The hold
# ends where the down tier begins (DOWN_AFTER), so a held camera is never also
# down, and a camera in no tier still reads pending on its first miss. Only a
# miss on the run after the previous one is held, within HOLD_GAP_S and on the same
# host boot (BOOT_ID; a reboot can be shorter than the gap): after a reboot or any
# gap in the polls, Home Assistant's start-up check is what pages a standing
# fault, and a tier latched by a held miss there would page it a second time
# through the re-armed degraded trigger. fleet_stale
# is not held: it reads one cycle by design, so a cycle of misses inside a
# fleet-wide stall still restarts its 5-min hold.
# FLEET-STALE LABEL (2026-12-01). The fleet-stale summary names which of the two
# measured signatures the cycle matches. Over 9.6 days (2026-11-21 to 12-01) there
# were 9 single-cycle readings, none longer than one probe: 4 had all 9 frames
# identical at 10.08-10.17 s (Scrypted's 10 s snapshot timeout serving its cache;
# two coincided with drops of the host's Ethernet link), 5 had 5-8 of 9 identical
# frames answered in under 1 s. A median latency of the identical-frame probes at
# or above FLEET_STALE_TIMEOUT_SECS reads "snapshot timeouts, served cache", below
# it "fast identical frames". 9 s matches SLOW_SECS: above the contention band,
# below the 10 s timeout.
FLEET_STALE_TIMEOUT_SECS = 9.0
# SHARED FRAMES (2026-10-14). cam_vision.py analyses the frame this probe just
# fetched instead of requesting its own. Every takePicture request makes the
# Scrypted webhook plugin log a ~25-line request dump, and with two probers that
# was the largest writer in the host journal (measured 2026-10-13: 540 dumps/h,
# about 14k of Scrypted's 14-23k entries/h; HAOS caps the journal at 500 MB, so
# the noisiest writer sets every service's retention). Frames go to tmpfs, not
# /config, so they cost no disk writes. Each is written to a temp name and
# renamed, so a reader never sees half a frame, and its mtime is the time it was
# fetched; the CYCLE marker is written once all nine probes are done. Best
# effort: a spool failure never changes this sensor's result, and cam_vision.py
# fetches for itself when the marker goes stale.
SPOOL_DIR = "/dev/shm/cam_snap"
SPOOL_CYCLE = SPOOL_DIR + "/CYCLE"
# HEARTBEAT. Home Assistant rewrites last_updated only when the state or an
# attribute CHANGES, and a healthy fleet emits a byte-identical payload for hours
# - so a sensor whose update loop has STOPPED is indistinguishable from one that
# is simply steady, and every dead-man in this stack triggers on
# unavailable/unknown/-1 without ever looking at age. Measured 2026-09-11:
# sensor.camera_health had gone 37 minutes without writing a recorder row while
# perfectly healthy. Publishing a bucketed clock makes staleness observable;
# bucketing costs one extra row per bucket rather than one per poll (this sensor
# wrote ~139 rows/day against 720 polls, and stays ~144 with the heartbeat).
# Consumed by binary_sensor.camera_monitor_stalled.
HEARTBEAT_BUCKET_S = 600
FLEET_STALE_MIN = 5     # majority of cams identical-to-previous-probe => fleet-stale reading;
                        # a fleet-level wedge only when held 5 min (see FLEET-STALE LABEL)
FLEET_MISS_MIN = 5      # majority of cams failing THIS cycle => fleet-level outage,
                        # reported immediately instead of waiting out DOWN_AFTER


# A SECOND CAMERA'S FAULT. camera_health_alert pages a tier on the edge of its
# fleet count (down_count > 0 held DOWN_HOLD_S; frozen_count or slow_count > 0
# held DEGRADED_HOLD_S), so a camera that joins a tier while another camera is
# already latched in it moved no edge and was never paged. Each camera's entry
# time into a tier and each tier's episode start (the poll its camera list last
# went from empty to non-empty) are kept in STATE, and <tier>_late lists the
# cameras held in the tier for the hold that joined at least one hold after the
# episode began, i.e. after the count edge's own page went out (a camera that
# joined earlier is in that page's summary). The automation pages each camera
# added to a _late list. The holds match the automation's `for:` holds.
DOWN_HOLD_S = 480
DEGRADED_HOLD_S = 1800


def tier_late(st, key, members, now, hold):
    """Update per-camera entry times and the episode start for one tier in
    STATE; return the sorted late cameras (see A SECOND CAMERA'S FAULT)."""
    tiers = st.setdefault("_tiers", {})
    prev = tiers.get(key)
    if not isinstance(prev, dict):
        # No record (first run of this version, or lost state): an episode already
        # running had its page before this poll, so its cameras count as old and
        # only a camera joining from now on can be late.
        prev = {"since": {c: 0.0 for c in members}, "ep": 0.0 if members else None}
    since = prev.get("since") if isinstance(prev.get("since"), dict) else {}
    since = {c: float(since[c]) if isinstance(since.get(c), (int, float)) else now
             for c in members}
    ep = prev.get("ep") if members else None
    if members and not isinstance(ep, (int, float)):
        ep = now
    tiers[key] = dict(prev, since=since, ep=ep)
    return sorted(c for c, t in since.items() if now - t >= hold and t >= ep + hold)


def spool_write(path, data, mode):
    try:
        os.makedirs(SPOOL_DIR, mode=0o700, exist_ok=True)
        tmp = "%s/.%s.tmp" % (SPOOL_DIR, os.path.basename(path))
        with open(tmp, mode) as f:
            f.write(data)
        os.replace(tmp, path)
    except Exception:
        pass


def probe(cam):
    name, cid, token = cam
    url = f"http://{HOST}/endpoint/@scrypted/webhook/public/{cid}/{token}/takePicture"
    t0 = time.time()
    try:
        with urllib.request.urlopen(urllib.request.Request(url), timeout=TIMEOUT) as r:
            body = r.read()
            status = r.status
    except urllib.error.HTTPError as e:
        return name, e.code, 0, "", time.time() - t0
    except Exception:
        return name, 0, 0, "", time.time() - t0
    latency = time.time() - t0          # before the spool write: SLOW measures the camera
    if status == 200 and len(body) >= MIN_BYTES:
        spool_write("%s/%s.jpg" % (SPOOL_DIR, name), body, "wb")
    return name, status, len(body), hashlib.sha256(body).hexdigest(), latency


def main():
    try:
        st = json.load(open(STATE))
    except Exception:
        st = {}
    ran = st.get("_ran") if isinstance(st, dict) else None
    try:
        with open(BOOT_ID) as fh:
            boot = fh.read().strip() or None
    except Exception:  # noqa: BLE001 - no boot id: no miss is held
        boot = None
    recent = (isinstance(ran, (int, float)) and not isinstance(ran, bool)
              and 0 <= time.time() - ran <= HOLD_GAP_S
              and boot is not None and st.get("_boot") == boot)   # HELD ON A MISS

    with ThreadPoolExecutor(max_workers=9) as ex:
        results = list(ex.map(probe, CAMS))
    spool_write(SPOOL_CYCLE, "%.3f\n" % time.time(), "w")

    down, frozen, slow, detail, healthy = [], [], [], {}, 0
    stale_now = 0   # cams whose frame is byte-identical to the PREVIOUS probe
    stale_lat = []  # ...and those probes' latencies (FLEET-STALE LABEL)
    miss_now = 0    # cams whose probe failed THIS cycle, before DOWN_AFTER tolerance
    pending = 0     # first miss of the DOWN_AFTER tolerance: not alerted, NOT healthy
                    # (a camera already degraded stays so instead: HELD ON A MISS)
    for name, code, nbytes, h, latency in results:
        prev = st.get(name, {})
        if code == 200 and nbytes >= MIN_BYTES and h:
            # success: track the freeze streak (same hash, or a carried slow
            # re-frame) + slow streak
            identical = h == prev.get("hash")
            carries = prev.get("carries", 0)
            # TIMED-OUT RE-FRAME: a changed frame on a slow probe mid-streak
            carry = (not identical and latency > SLOW_SECS and prev.get("same", 0) > 0
                     and not prev.get("carried") and carries < FREEZE_CARRY_MAX
                     and prev.get("fails", 0) < DOWN_AFTER)
            if identical or carry:
                same = prev.get("same", 0) + 1
                carries += carry
            else:
                same, carries = 0, 0
            if identical:
                stale_now += 1
                stale_lat.append(latency)
            slowc = prev.get("slowc", 0) + 1 if latency > SLOW_SECS else 0
            st[name] = {"hash": h, "same": same, "fails": 0, "slowc": slowc}
            if carries:
                st[name]["carries"] = carries
            if carry:
                st[name]["carried"] = True
            if same >= FREEZE_PROBES:
                frozen.append(name)
                detail[name] = (f"stale snapshot ({same + 1} identical frames - cached)" if not carries
                                else f"stale snapshot ({same + 1} frames - cached, {carries} changed"
                                     f" on a probe over {SLOW_SECS:g}s)")
            elif slowc >= SLOW_AFTER:
                slow.append(name)
                detail[name] = f"slow ({latency:.1f}s x{slowc})"
            else:
                healthy += 1
                detail[name] = "ok" if latency < 1 else f"ok ({int(latency * 1000)}ms)"
        else:
            # hard failure: consecutive-miss tolerance; keep prior hash/streak
            miss_now += 1
            fails = prev.get("fails", 0) + 1
            # HELD ON A MISS: the tier the last good probe left it in, if any
            held = recent and fails < DOWN_AFTER and (
                "frozen" if prev.get("same", 0) >= FREEZE_PROBES
                else "slow" if prev.get("slowc", 0) >= SLOW_AFTER else None)
            st[name] = {**prev, "fails": fails,
                        "slowc": prev.get("slowc", 0) if held else 0}
            reason = f"down({code or 'timeout'})" if code != 200 else f"tiny({nbytes}b)"
            if fails >= DOWN_AFTER:
                down.append(name)
                detail[name] = f"{reason} x{fails}"
            elif held:
                (frozen if held == "frozen" else slow).append(name)
                detail[name] = (f"{'stale snapshot' if held == 'frozen' else 'slow'}"
                                f" (held: this probe missed, {code or 'timeout'})")
            else:
                # First miss of the tolerance window. Previously counted healthy,
                # which published '9/9 OK' during a 9/9 probe blackout (6 recorder
                # samples read 'FLEET-MISS: 9/9 probes failed | 9/9 OK'). A missed
                # probe is pending, not healthy.
                pending += 1
                detail[name] = f"miss({code or 'timeout'})"

    t_run = time.time()
    st["_ran"], st["_boot"] = t_run, boot
    down_late = tier_late(st, "down", down, t_run, DOWN_HOLD_S)
    degraded_late = tier_late(st, "degraded", frozen + slow, t_run, DEGRADED_HOLD_S)

    try:
        json.dump(st, open(STATE, "w"))
    except Exception:
        pass

    n_down, n_frozen, n_slow = len(down), len(frozen), len(slow)
    all_down = n_down == len(CAMS)
    # Fleet-stale: at least FLEET_STALE_MIN cameras returned a frame identical to
    # their previous probe in this cycle (all_stale: every camera did). A
    # single-cycle reading is NOT rare: about one a day was measured (see
    # FLEET-STALE LABEL), and healthy cameras do repeat a frame on a fast probe.
    # The automation's 5-min hold is what keeps those readings from paging.
    all_stale = stale_now == len(CAMS)
    fleet_stale = stale_now >= FLEET_STALE_MIN
    fleet_miss = miss_now >= FLEET_MISS_MIN
    if all_down:
        summary = "ALL 9 cameras OFFLINE (Ring/Scrypted outage?)"
    elif down or frozen or slow:
        parts = []
        if down:
            parts.append(f"{n_down} down: " + ", ".join(down))
        if frozen:
            parts.append(f"{n_frozen} stale-snapshot: " + ", ".join(frozen))
        if slow:
            parts.append(f"{n_slow} slow: " + ", ".join(slow))
        summary = " | ".join(parts)
    else:
        summary = "%d/%d OK" % (healthy, len(CAMS))
        if pending:
            summary += " | %d pending (missed this probe, within tolerance)" % pending
    if fleet_miss:
        summary = "FLEET-MISS: %d/%d probes failed this cycle | " % (miss_now, len(CAMS)) + summary
    if fleet_stale:
        med = statistics.median(stale_lat)
        kind = ("snapshot timeouts, served cache" if med >= FLEET_STALE_TIMEOUT_SECS
                else "fast identical frames")
        summary = "FLEET-STALE: %d/%d frames identical to last probe (%s, median %.2fs) | " % (
            stale_now, len(CAMS), kind, med) + summary

    print(json.dumps({
        "healthy": healthy, "down_count": n_down, "frozen_count": n_frozen, "slow_count": n_slow,
        "down": down, "frozen": frozen, "slow": slow, "all_down": all_down,
        "down_late": down_late, "degraded_late": degraded_late,
        "stale_count": stale_now, "all_stale": all_stale, "fleet_stale": fleet_stale,
        "miss_count": miss_now, "fleet_miss": fleet_miss, "pending": pending,
        "summary": summary, "detail": detail,
        "updated_at": int(time.time() // HEARTBEAT_BUCKET_S) * HEARTBEAT_BUCKET_S,
    }))


try:
    main()
except Exception as e:
    # The error path must emit the SAME key set as the success path. Omitting a
    # key does not make it null - json_attributes is an allowlist and a missing
    # key simply vanishes, so `state_attr(...)|int(0)` reads 0, i.e. "no fault",
    # which is the reassuring direction from a script that has just failed.
    print(json.dumps({"healthy": -1, "down_count": 0, "frozen_count": 0, "slow_count": 0,
                      "down": [], "frozen": [], "slow": [], "all_down": False,
                      "down_late": None, "degraded_late": None,
                      "stale_count": 0, "all_stale": False, "fleet_stale": False,
                      "miss_count": 0, "fleet_miss": False, "pending": 0,
                      "summary": f"probe script error: {e}", "detail": {},
                      "updated_at": int(time.time() // HEARTBEAT_BUCKET_S) * HEARTBEAT_BUCKET_S}))
