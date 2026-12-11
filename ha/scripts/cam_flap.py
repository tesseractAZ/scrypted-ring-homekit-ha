#!/usr/bin/env python3
"""Camera stream-fault monitor (v2).

v1 counted "restarting prebuffer" — a string that stopped occurring entirely
once prebuffer was disabled fleet-wide, leaving the sensor pinned at 0.0 and
structurally incapable of firing. It reported "no faults" when it meant
"not measuring". This version counts signals that actually occur now:

  RECORDING FAILURES (per camera, the user-facing harm — a lost/truncated
  HKSV clip):   "[Cam] motion recording error ..."
                a clip the hub closed with TIMEOUT (code 6, below) that ended
                WITHOUT that line: the hub gave up on its data (see LOST CLIPS).
                A clip that did both counts once.
                "[Cam] motion recording closed (error code: N)"
                (RESTORED 2026-08-27. It had been retired on the claim that this
                build "never emits" the parenthetical - that claim was FALSE:
                25 such lines appeared in a single 23h window, concentrated on
                one camera whose HKSV clips were arriving effectively empty. A
                hard-zeroed counter reads as "checked, none found", which is the
                exact anti-pattern the v2 rewrite existed to remove. The lumped
                count stays OUT of the alert metric - code 3 also covers a
                benign max-duration cancel - but it is counted, published, and
                surfaced in the summary so a camera failing this way is visible.
                Of the codes, only a TIMEOUT enters the metric, as the clip it
                lost, above.)
                Error-coded closes are also published split by reason - hub
                TIMEOUT (6), CANCELLED (3), other - because the lumped count
                cannot tell a stalled stream from a benign clip end (see HKSV
                CLOSE REASONS).
  STREAM FAULTS (fleet-wide; these lines carry no camera bracket):
                "timeout waiting for data, killing parser session"
                "rebroadcast error", "rtsp read loop exited",
                "camera_rsp_timeout", "camera_unexpected_close"
  VIDEO STALLS  (per camera, informational): an on-demand session whose video
                stopped part-way, counted ONCE per session however many lines it
                printed (see MID-SESSION VIDEO STALLS). The episode count does not
                page; the clips the hub closed with TIMEOUT do, as recording
                failures above.

Window clock: the log API's ?verbose=true form prefixes real timestamps, so
the span is measured, not inferred. (v1 estimated it from probe cadence and
ran ~11% long because HA's own dashboard snapshot pulls inflated the count.)

Probe shortfall: every camera should appear in the snapshot-probe stream about
equally often. A camera materially below the fleet median is quietly failing to
complete probes — a signal no other monitor carries. (The count includes HA's
own dashboard pulls as well as watchdog probes: the user-agent that would
separate them sits ~13 lines away in a block that interleaves under concurrent
probing, so per-line attribution is unreliable. The relative comparison across
cameras is what matters. Compare against EXPECTED CYCLES (span / probe
interval), NOT the fleet median: the median is inflated by dashboard pulls that
are unevenly distributed, which would make a correctly-probed camera look
short.)

NOTE: Range MUST use a negative skip (entries=:-N:N) for the live tail;
entries=:0:N returns the OLDEST frozen slice.
"""
import calendar
import http.client
import json
import os
import re
import socket
import time
import sys
import urllib.error
import urllib.request
from datetime import datetime, timedelta

ADDON = "<scrypted_addon_slug>"
LINES = 60000
WINDOW_MIN = 360.0      # rate window is bounded by TIME, not by LINES: the 60k-line
                        # span was observed anywhere from ~85 to ~727 min depending
                        # on engine chattiness (~85%% of it is our own probe traffic),
                        # so identical error counts published rates differing ~8.6x.
                        # Lines older than this are dropped before counting. A slice
                        # that reaches less far is filled from REC_STATE.
MIN_SPAN_MIN = 10.0     # below this the rates are too noisy to publish
ALERT_HR = 2.0          # per-camera recording failures/hour -> flagged
MIN_EVENTS = 3          # ...and at least this many absolute failures
PROBE_INTERVAL_MIN = 2.0  # scan_interval of ONE probing sensor, in minutes
PROBERS = 1               # ...and this many sensors probe the SAME nine webhook
                          # endpoints on that interval. Since 2026-10-14 only
                          # cam_health.yaml does: cam_vision.py analyses the
                          # frames cam_health.py leaves in /dev/shm/cam_snap and
                          # requests its own only while that spool is stale, so
                          # its fallback can only ADD probes. The factor was 2
                          # while both probed (measured 2026-08-30: 34,807
                          # takePicture requests in 62.7 h = 2.06x a single
                          # prober, probe_counts 362 against an `expected` of
                          # 180); leaving it out then halved the denominator, so
                          # a camera had to lose 63% of its probes to trip the
                          # shortfall rather than the intended 25%. A dying
                          # cam_vision no longer shows here at all: its own
                          # dead-man (camera_vision_monitor_down) covers it.
PROBE_SHORTFALL = 0.75    # camera probed < this fraction of EXPECTED cycles

ALERT_HR_OVERRIDES = {}  # e.g. "<chronic_cam>": 6.0

CAMS = {
    "<Scrypted Camera Name 1>": "<cam_1>",
    "<Scrypted Camera Name 2>": "<cam_2>",
    "<Scrypted Camera Name 3>": "<cam_3>",
    "<Scrypted Camera Name 4>": "<cam_4>",
    "<Scrypted Camera Name 5>": "<cam_5>",
    "<Scrypted Camera Name 6>": "<cam_6>",
    "<Scrypted Camera Name 7>": "<cam_7>",
    "<Scrypted Camera Name 8>": "<cam_8>",
    "<Scrypted Camera Name 9>": "<cam_9>",
}
DEVICE_IDS = {  # scrypted device id -> short name, for probe accounting
    "<device_id_1>": "<cam_1>", "<device_id_2>": "<cam_2>", "<device_id_3>": "<cam_3>",
    "<device_id_4>": "<cam_4>", "<device_id_5>": "<cam_5>", "<device_id_6>": "<cam_6>",
    "<device_id_7>": "<cam_7>", "<device_id_8>": "<cam_8>", "<device_id_9>": "<cam_9>",
}

# UNDECRYPTABLE PUSH MESSAGES. Each one can be a LOST motion or doorbell event:
# the Ring plugin learns of motion only from these cloud pushes (ring-client-api
# builds onMotionDetected from push notifications alone). The earlier "no motion
# lost" checks matched the engine's logged motion detections against HA; a push
# that fails to decrypt never becomes a detection, so they could not see it. On
# 2026-10-28 the fleet went silent for 3.8 h while this rate rose to 16/h. The
# cause was the plugin's push receiver reading FCM's newer
# "dh=KEY; p256ecdsa=SIG" crypto-key header with slice(3) (dgreif/ring#1709).
# A local patch of the plugin stopped it that day, and Ring plugin 0.0.147 parses
# the header; re-authenticating never helped. Rate is also confounded by push
# VOLUME (which tracks motion), so normalise before calling a trend.
#
# WHAT 0 MEANS SINCE 0.0.147. That plugin's receiver logs the swallowed line
# below at debug, and the engine log carries no debug (no heartbeat line in 26 h,
# 2026-11-04), so a swallowed failure leaves nothing to count and only a rethrown
# one shows. A rate of 0 does not clear the push path: the fleet drop, partial
# loss and staleness checks judge what actually arrived. The swallowed shape stays
# in PUSH_DECRYPT for a plugin that prints it.
#
# ONE COUNT PER FAILURE, whichever shape the engine prints. The push receiver
# either swallows a decrypt failure or rethrows it, never both, so one failure
# never prints both shapes. Checked in the copy bundled into the Ring plugin
# 0.0.145 (2026-10-28, logged with warn) and 0.0.147 (2026-11-04, logged at
# debug): the three reasons below are swallowed, anything else is rethrown.
#   swallowed  "Message dropped as it could not be decrypted: <reason>" - ONE
#              line, no stack, for the reasons it expects ("crypto-key is
#              missing", "salt is missing", "Unsupported state or unable to
#              authenticate data"). 1 in the 3-day engine log to 2026-10-03,
#              which the ECDH-only match missed.
#   rethrown   a Node error DUMP (console.error of the Error): a header that
#              names the code ("Error [ERR_CRYPTO_ECDH_INVALID_PUBLIC_KEY]:
#              Public key is not valid for specified curve"), indented "    at"
#              frames, the property line "  code: 'ERR_CRYPTO_ECDH_INVALID_PUBLIC_KEY'"
#              and "}" - the code TWICE for one failure. ECDH.computeSecret
#              prints this shape for an invalid public key on Node 20 (source)
#              and Node 26 (reproduced). August: ~1.6 matching lines/h; bursts
#              on 2026-10-14/15 and 2026-10-28 (up to 16/h, until a local patch
#              of the plugin). 0.0.147 adds two rethrown reasons, "crypto-key
#              header is missing dh parameter" and "encryption header is missing
#              salt parameter" (the header is there, its value is not). Neither
#              text is on the swallow list and neither error has a code, so the
#              dump's header is the one line that names the failure.
# A failure is counted at its FIRST matching line. A later matching line of the
# same failure is skipped when either
#   - it is an indented or brace line (PUSH_DUMP_CONT_RE) of a dump already
#     counted, which also covers a nested "[cause]" line and the head of the
#     slice: lines that open the slice inside a dump (the 60,000-entry fetch
#     or the 360-min trim cut its header off) belong to a failure that began
#     before the window, as the old rule also treated them; or
#   - it is the "  code: 'ERR_CRYPTO_ECDH_INVALID_PUBLIC_KEY'" line of a header
#     counted within the last PUSH_CODE_LINES lines, even when a foreign line
#     (another stream's output, a blank, a Scrypted RPC "<plugin>:host" line)
#     broke the dump between them. The previous rule skipped every "code:"
#     line, which was immune to that but counted ZERO for a dump whose header
#     did not name the code; that dump now counts once, at its code line.
# In the 3-day log to 2026-10-03, all 473 Node error dumps (uncaughtException
# EPIPE/ECONNRESET) ran from header to "code:" line without a foreign line.
PUSH_DECRYPT = ("ERR_CRYPTO_ECDH_INVALID_PUBLIC_KEY",
                "Message dropped as it could not be decrypted",
                "crypto-key header is missing dh parameter",
                "encryption header is missing salt parameter")
PUSH_DUMP_CONT_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}\.\d+ \S* [\w.-]+(?:\[\d+\])?: (?:\s|[{}\]],?\s*$)")
# A Node dump is header + 10 frames + code line (~12 lines); 40 leaves room for
# a foreign 15-line request dump landing inside it.
PUSH_CODE_LINES = 40

STREAM_FAULTS = (
    "timeout waiting for data, killing parser session",
    "rebroadcast error",
    "rtsp read loop exited",
    "camera_rsp_timeout",
    "camera_unexpected_close",
)
TS_RE = re.compile(r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})\.\d+ ")
# JOURNAL STAMPS (2026-10-26). The Supervisor formats each journal entry's time
# when it serves the log, so the form belongs to the running Supervisor, not to
# the entry: a naive UTC stamp before 2026.10.3; a naive stamp in the host time
# zone from 2026.10.3 (#7372: the host zone is now synced from Core); host time
# WITH its UTC offset from 2026.10.4 ('2026-10-26 08:38:28.750-07:00', #7397).
# Read as UTC, the 2026.10.3 form put every line 7 h in the past on a UTC-7 host,
# and the offset form matches no stamp pattern at all. Every line is therefore
# rewritten to the naive UTC form as it is read (stamp_utc), and the rest of the
# script keeps one format. CAMFLAP_STAMP_ZONE (utc, local or an IANA zone) overrides the
# Supervisor-derived reading.
_STAMP_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2}) (\d{2}):(\d{2}):(\d{2})(\.\d+)?(Z|[+-]\d{2}:?\d{2})?(?= )")
_STAMP_CACHE = {}


class StampFormUnknown(RuntimeError):
    """A naive stamp whose reading cannot be determined: fail closed, never guess."""


# SUPERVISOR ACCESS (2026-12-05). The Supervisor (2026.10.5 or later) serves its API to
# Home Assistant (2026.4 or later) on a Unix socket, its path in SUPERVISOR_SOCKET, and
# knows the caller by the socket it arrived on: no token is read there. The older way,
# http://supervisor with Home Assistant's own SUPERVISOR_TOKEN, still answers, raises a
# repair from Home Assistant 2026.12 on, and its support ends with Home Assistant
# 2027.6.0. The rule is Home Assistant's own (hassio/handler.py): the socket whenever
# SUPERVISOR_SOCKET is set, the token only where no socket is offered (an older
# Supervisor or Home Assistant, or a Home Assistant container not re-created since the
# Supervisor began to offer one). A socket that is offered and fails is an error and
# never a reason to try the token: the token is what is ending.
class _UnixConnection(http.client.HTTPConnection):
    """HTTP over a Unix socket; the host name only fills the Host header."""

    def __init__(self, host, unix_path=None, **kwargs):
        http.client.HTTPConnection.__init__(self, host, **kwargs)
        self._unix_path = unix_path

    def connect(self):
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            if self.timeout is not socket._GLOBAL_DEFAULT_TIMEOUT:
                sock.settimeout(self.timeout)
            sock.connect(self._unix_path)
        except BaseException:
            sock.close()
            raise
        self.sock = sock


class _UnixHandler(urllib.request.HTTPHandler):
    def __init__(self, unix_path):
        urllib.request.HTTPHandler.__init__(self)
        self._unix_path = unix_path

    def http_open(self, req):
        return self.do_open(_UnixConnection, req, unix_path=self._unix_path)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """On the socket the connection itself is the identity, so a redirect is never
    followed: a 3xx answer is an HTTPError like any other error status (a ValueError
    when its Location cannot be parsed)."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def supervisor_open(path, token=None, headers=None, timeout=10):
    """Open GET <path> on the Supervisor API and return the response; the caller closes
    it. Either transport gives the same response type, headers and line iteration, and
    raises urllib.error.HTTPError on an error status. `timeout` is per socket operation;
    `token` is used only where no socket is offered."""
    headers = dict(headers or {})
    unix_path = os.environ.get("SUPERVISOR_SOCKET")
    if unix_path:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect(),
                                             _UnixHandler(unix_path))
        try:
            return opener.open(urllib.request.Request("http://localhost" + path, headers=headers), timeout=timeout)
        except urllib.error.HTTPError:
            raise
        except urllib.error.URLError as exc:
            # A failed connect carries a file-style reason ("No such file or directory"):
            # name the socket, so the error does not read as a fault of this script's own files.
            raise urllib.error.URLError("Supervisor socket %s: %s" % (unix_path, exc.reason)) from exc
    headers["Authorization"] = "Bearer " + (token or "")
    return urllib.request.urlopen(urllib.request.Request("http://supervisor" + path, headers=headers),
                                  timeout=timeout)


def stamp_zone(token, default_utc=False):
    """(naive_is_local, tzinfo or None, note) for this run's stamps. naive_is_local is
    None when the Supervisor's version could not be read: a stamp that carries its own
    offset is still exact, a naive one raises StampFormUnknown (a wrong guess would
    shift every line by the host offset, duplicate door trips and fake a resync)."""
    forced = os.environ.get("CAMFLAP_STAMP_ZONE") or ("utc" if default_utc else "")
    if forced:
        if forced == "utc":
            return False, None, None
        if forced == "local":
            return True, None, None
        try:
            from zoneinfo import ZoneInfo
            return True, ZoneInfo(forced), None
        except Exception as exc:  # noqa: BLE001
            return True, None, "stamp zone %r unusable (%s): local time" % (forced, type(exc).__name__)

    def get(path):
        with supervisor_open(path, token, timeout=10) as resp:
            return json.loads(resp.read().decode("utf-8"))["data"]
    try:
        ver = tuple(int(x) for x in re.findall(r"\d+", str(get("/supervisor/info")["version"]))[:3])
    except Exception as exc:  # noqa: BLE001
        return None, None, "journal stamp form unknown (%s); set %s_STAMP_ZONE" % (type(exc).__name__, "CAMFLAP")
    if ver < (2026, 10, 3):
        return False, None, None
    try:
        from zoneinfo import ZoneInfo
        return True, ZoneInfo(str(get("/host/info")["timezone"])), None
    except Exception as exc:  # noqa: BLE001
        return True, None, "host time zone unknown (%s): stamps read in local time" % type(exc).__name__


def _naive_epoch(y, mo, d, h, mi, s, tz):
    if tz is not None:
        return datetime(y, mo, d, h, mi, s, tzinfo=tz).timestamp()
    return time.mktime((y, mo, d, h, mi, s, 0, 0, -1))


def stamp_utc(line, zone):
    """line with its journal stamp rewritten to naive UTC, fraction kept."""
    m = _STAMP_RE.match(line)
    if not m:
        return line
    if not m.group(8):
        if zone[0] is None:
            raise StampFormUnknown(zone[2] or "journal stamp form unknown")
        if not zone[0]:
            return line
    key = (line[:19], m.group(8))
    utc = _STAMP_CACHE.get(key)
    if utc is None:
        y, mo, d, h, mi, s = (int(m.group(i)) for i in range(1, 7))
        off = m.group(8)
        if off:
            e = calendar.timegm((y, mo, d, h, mi, s, 0, 0, 0))
            if off != "Z":
                dd = off[1:].replace(":", "")
                sec = int(dd[:2]) * 3600 + int(dd[2:4]) * 60
                e -= sec if off[0] == "+" else -sec
        else:
            e = _naive_epoch(y, mo, d, h, mi, s, zone[1])
        if len(_STAMP_CACHE) > 20000:
            _STAMP_CACHE.clear()
        utc = _STAMP_CACHE[key] = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(e))
    return utc + (m.group(7) or "") + line[m.end():]


def local_naive(utc_text, zone):
    """'YYYY-MM-DD HH:MM:SS[.f]' UTC -> the same instant as a naive host-local
    stamp, or None (used only to recognise records written in 2026.10.3's form)."""
    try:
        e = calendar.timegm(time.strptime(utc_text[:19], "%Y-%m-%d %H:%M:%S"))
        if zone[1] is not None:
            t = datetime.fromtimestamp(e, zone[1]).strftime("%Y-%m-%d %H:%M:%S")
        else:
            t = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(e))
        return t + utc_text[19:]
    except Exception:  # noqa: BLE001
        return None
_ZONE = (False, None, None)   # set in main() (see JOURNAL STAMPS)
# ---------------------------------------------------------------------------
# DOOR CONTACTS. The Ring door/contact sensors reach this engine but are NOT
# published to Home Assistant - there is no binary_sensor for any of them, so
# the recorder has never seen one and no monitor here could use them. They are
# the only signal in the stack INDEPENDENT of the camera event path: a door
# physically opened, whatever the cameras did or did not report.
#
# The first release deliberately did not adjudicate single cameras: the add-on
# log alone retains ~2.3 days, too little to fit a per-camera expectation. Two
# later changes made a per-camera test possible without fitting any rate.
# DOOR_CAMERA (below) holds owner-confirmed door -> covering-camera pairs, which
# turns "did this door's own camera fire?" into a direct question, and DOOR_STATE
# keeps every judged trip so the record outlives the log rotation. judge_doors
# and update_rolling document the rules; the rolling FAILING set drives
# camera_door_coverage_alert.
#
# The fleet-level statistic is unchanged: a door opening that produced no camera
# motion anywhere (an orphan). Expected value ~0 (measured 1 of 26 openings over
# 2.3 days), and unlike the fleet dead-man - which must wait 6 hours of total
# silence - it is an immediate, physically grounded check that the detection path
# as a whole is alive. It is still published WITHOUT an alert threshold: 26
# openings is far too thin to fit one, and inventing a bar from noise is how this
# project has gone wrong before.
# Name classes are deliberately wider than the current roster. The first version
# accepted [A-Za-z ] only, which meant a device renamed to contain a digit,
# hyphen, apostrophe, period or ampersand would stop matching with NO error - and
# in the motion case that is not a quiet degradation but an actively WRONG
# result: MOTION_RE feeds the pool that decides whether a door opening was
# witnessed, so a camera dropping out of the pool MANUFACTURES orphans on every
# door in the house and reads as a fleet-wide detection failure. A name the
# script does not recognise is now counted and named in the SUMMARY rather than
# silently discarded, so the failure announces itself. It is deliberately not a
# new attribute: that would need a json_attributes entry and a full HA restart.
DOOR_RE = re.compile(r" i ([A-Za-z][\w '&.\-]*?) entryOpen: true\s*$")
MOTION_RE = re.compile(r": ([A-Za-z][\w '&.\-]*?) onMotionDetected\s*$")
DOOR_MOTION_WINDOW_S = 180.0
DOOR_TRIP_S = 300.0   # repeat openings of one door inside this are ONE trip
# Door evidence is judged only where the log slice holds its whole evidence
# window (see judge_doors). DOOR_STATE keeps every judged trip's verdict so a
# camera's door record spans days instead of one 6-hour slice. That is the only
# way to see a camera that still fires now and then but misses its own door
# every time: motion staleness resets on each stray event, so it never trips.
DOOR_STATE = "/config/.cam_flap_door_state.json"
# DOOR FEED. Every door-coverage verdict needs door openings, and they come from one
# source: the door contacts' "entryOpen: true" lines. When that source stops (the
# contacts were removed, re-paired elsewhere, or their hub left the account), the
# record stops gaining trips, door_coverage_failing empties as its trips age out and
# the check reads healthy while judging nothing. Measured 2026-11-11..18: the last
# door opening was at 11-11 23:57Z, the alarm-side devices then left the engine at the
# 11-13 01:31Z discovery, and the door-coverage binary read "off" the whole time.
# door_feed says whether openings still arrive (see door_feed_state):
#   live     an opening within DOOR_FEED_SILENT_H
#   silent   none for DOOR_FEED_SILENT_H, watched by the record itself for that long
#   unknown  the record has not watched that long yet: a new or rebuilt record, or
#            one whose monitor stopped running for a while. Watching starts at the
#            first sample's start, so the first one counts its whole slice (up to 6 h)
# The door-coverage binary is unavailable, not "off", whenever the feed is not live.
# Its card closers need "off" too, so a door-coverage card that is open when the feed
# stops stays open until openings resume: an unjudged check is not a clear one.
# A display truth, not an alert: a house left empty is a silent feed too, and the
# check cannot judge doors either way. Measured 10-15..11-11 over 332 openings: gap
# median 0.1 h, p99 12.6 h, longest 14.7 h (overnight).
DOOR_FEED_SILENT_H = 24.0   # 1.6x the longest gap measured; a quiet day away reads silent too
FEED_UNKNOWN = {"state": "unknown", "last_open": None, "silent_h": None, "watched_h": None}
# A SECOND FLAPPING CAMERA. camera_flap_alert pages on binary_sensor.cameras_flapping
# turning on (held FLAP_HOLD_S), so a camera that starts flapping while another
# already is moved no edge and was never paged. FLAP_STATE keeps each flapping
# camera's first flapping poll and the episode start (the poll the flapping list
# last went from empty to non-empty); flapping_late lists the cameras flapping
# for the hold that started at least one hold after the episode began, i.e.
# after the binary's own page (a camera that started earlier is in that page's
# summary). An error run leaves FLAP_STATE alone.
FLAP_STATE = os.environ.get("CAMFLAP_FLAP_STATE", "/config/.cam_flap_flapping_state.json")
FLAP_HOLD_S = 1200
# FIXED RATE WINDOW (2026-11-07). WINDOW_MIN caps the slice but cannot fill it: at
# the evening peak (41,500 entries/h, 2026-11-06) LINES reaches back about 85 min,
# so a camera's rate had a denominator that moved with engine chatter. 3 errors
# read 1.8/h over 100 min and 0.5/h over 360 min, and a steady 2.1/h crossed the
# threshold as a fourth error entered or left the slice. Fetching 360 min at that
# peak would take about 250,000 lines every poll, against 8.4 s for 60,000.
# REC_STATE holds each recording error of the window and the span the record has
# observed; each slice overwrites the part it covers, so an error counts once
# however many polls see it. When a slice starts past the record's end the time
# between was not observed, so the record restarts at the slice: the window is
# then the real observed span and never shorter than the slice. The same holds
# for a record that holds no lost-clip verdicts (see LOST CLIPS). A slice that was
# trimmed reached past the cutoff, so it observed the whole window, even if the
# journal was silent for part of it. The rate therefore falls off over up to 6 h
# after a burst. Only the recording failures moved: the recording errors
# ("events") and, since 2026-12-06, the clips the hub closed with TIMEOUT that
# logged none ("stalls", with the record's last recordings in "tail" - see LOST
# CLIPS), which share the record's span. Probes, stream faults and closes
# stay on the slice, and so does the push tier on purpose: at 16/h its 5/h bar
# takes 31 min on a 100-min slice and 112 min on 360, and that page is the early
# warning for lost motion. The summary names the slice when the two differ.
REC_STATE = os.environ.get("CAMFLAP_REC_STATE", "/config/.cam_flap_rec_state.json")
DOOR_ROLLING_D = 7.0          # the per-camera door record covers this many days
# A camera is FAILING its door when, over DOOR_ROLLING_D, it has at least
# DOOR_FAIL_MIN_TRIPS judged trips, saw no more than DOOR_FAIL_MAX_SAW_FRAC of
# them, and at least DOOR_FAIL_MIN_MISSED were corroborated misses (other cameras
# saw activity around the opening). A trip nobody saw is not a miss, but it is
# still a trip the camera did not see, so it counts toward DOOR_FAIL_MIN_TRIPS and
# the seen fraction. At the working covering cameras none of 19 trips went unseen
# by the whole fleet, so an opening nobody saw at a door is itself unusual.
# Measured with full context over the engine log 2026-09-12 17:54 -> 09-14 21:17
# UTC: covering cameras that work saw 8/9, 9/9 and 1/1 of their trips; the
# failing one saw 0/4 with 2 corroborated misses. Even for a camera that sees
# only 79 % of its trips, a run this bad has a 0.2 % chance at 4 trips and 0.8 %
# at 5, before the missed-count rule is applied.
DOOR_FAIL_MIN_TRIPS = 4
DOOR_FAIL_MAX_SAW_FRAC = 0.2
DOOR_FAIL_MIN_MISSED = 2
# RUN RULE. The fraction rule above cannot see an outage while healthy days are
# still in the 7-day window: a camera that saw 15 trips and then went dark sat at
# 15/29 (52 %) through 11 corroborated misses over 3.5 days and never failed. A
# camera therefore also FAILS when its last DOOR_RUN_MIN_MISSED judged trips that
# were not "unseen" or "weak" were all corroborated misses, i.e. that many in a
# row since it last saw its door. Replayed 2026-09-14..30 with the edge guard: the
# longest run at a working camera was 2; the two real outages ran 6 and 11.
DOOR_RUN_MIN_MISSED = 4
# WEAK CORROBORATION. A miss is "corroborated" when another camera fired within
# DOOR_MOTION_WINDOW_S of the opening - but a camera that fires in half of all
# evening minutes corroborates nothing. cam_motion.py publishes each camera's
# chance of firing in such a window, per UTC hour of day, in MOTION_STATE. A miss
# is strong only if at least one corroborating camera's chance at that hour is at
# most CORR_MAX_CHANCE; otherwise it is recorded as "weak". Weak misses do NOT
# extend the run rule above, but they still count in the fraction rule exactly as
# before, so the new rules can only ADD detections to the old one, never delay
# one. The class is decided ONCE per trip, the first time fresh rates exist, and
# stored with the trip: re-deciding it every poll from rates that drift across
# the bar let a failing camera drop out of the set and re-enter it, dismissing
# and re-paging its card. Measured 7 days to 2026-09-30, active days
# only: the three south cameras peak at 7-10 %, the doorbell at 20 %, the busiest
# camera reaches 54 %. If the rates are missing or older than
# BACKGROUND_MAX_AGE_S, a miss not yet classified counts as strong and stays
# unclassified until fresh rates exist (a class already decided is kept) - the
# rule can only remove evidence, so it is never applied blind.
MOTION_STATE = "/config/.cam_motion_state.json"   # written by cam_motion.py
BACKGROUND_MAX_AGE_S = 3 * 3600.0
CORR_MAX_CHANCE = 0.20

# ---------------------------------------------------------------------------
# CORROBORATED MISS - the strongest per-camera evidence available here, and the
# only signal in this stack that convicts a single camera from ONE event.
#
# The orphan count above asks "did ANY camera fire?", which is a FLEET question
# and therefore structurally blind to a single camera failing. That blindness was
# demonstrated, not theorised: on 2026-09-11 at 06:49 local a person came in
# through one patio door and walked the length of the property; three downstream
# cameras fired in sequence over the next two minutes and the camera covering
# that door reported nothing at all - in Scrypted as well as in Home Assistant.
# Because a different camera fired 125 s later, inside the 180 s window, the
# opening counted as WITNESSED and the orphan metric stayed at zero. Every other
# instrument missed it too: staleness was 48 h from tripping, the co-firing test
# had lost its fitted rate, and frame differencing registered no change.
#
# A corroborated miss asks the per-camera question instead: this door opened, the
# fleet DID witness activity around it, and yet the camera that covers this door
# did not fire. It needs no historical rate and no baseline - one instance is
# meaningful - which is exactly why it works where the statistical tests have run
# out of data.
#
# The mapping is OWNER KNOWLEDGE and cannot be derived from a 2.3-day log, so it
# is published empty (a commented template); every pair must be confirmed by the
# person who knows the property. A wrong pair manufactures accusations against a healthy camera.
# Read a miss as evidence, not proof: someone can legitimately leave by a door
# and walk out of that camera's view. A COUNT that grows while its peers stay at
# zero is the signal.
DOOR_CAMERA = {
    # "<door contact name>": "<covering_camera_stem>",
}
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
# Probes are counted by DEVICE ID. The token segment is the live journal's
# lower-case hex webhook token or <HEX>, the marker the engine-log archive
# (cam_logarchive.py) writes in its place, so a review reusing this parser on
# the archive gets the same per-camera counts as production. (Hex-only matched
# 0 of 26,890 archived takePicture lines: every camera read unprobed.) Nothing
# else counts: the engine logs the url BEFORE it rejects a bad token with 401,
# so a prober left with a placeholder ("<webhook_token>") or a failed lookup
# ("None", "undefined") must stay visible in probe_shortfall.
PROBE_RE = re.compile(r"public/(\d+)/(?:[a-f0-9]+|<HEX>)/takePicture")

# ---------------------------------------------------------------------------
# HKSV CLOSE REASONS. "motion recording closed (error code: N)" is the HomeKit
# plugin's closeRecordingStream() log line (scrypted plugins/homekit/src/types/
# camera.ts prints "(error code: N)" only when reason > 0), and N is HAP-NodeJS's
# HDSProtocolSpecificErrorReason (src/lib/datastream/DataStreamServer.ts; the same
# values from v0.11.0 through v2.1.3 - the floor of the ^2.1.3 range the plugin
# declares - to master): 0 NORMAL, 1 NOT_ALLOWED, 2 BUSY, 3 CANCELLED,
# 4 UNSUPPORTED, 5 UNEXPECTED_FAILURE, 6 TIMEOUT, 7 BAD_DATA, 8 PROTOCOL_ERROR,
# 9 INVALID_CONFIGURATION. The lumped count mixes two different things:
#   3 CANCELLED  the end of a clip. RecordingManagement.ts closes a recording with
#                it itself 12 s after the delegate's generator stops without an
#                end-of-stream fragment (kickOffCloseTimeout, 12000 ms). Measured
#                10-01..10-03: all 16 landed exactly 12.0 s after the clip's last
#                fragment - 12 at the ~192 s maximum clip length, 4 after a
#                "motion recording error" that already counts as one.
#   6 TIMEOUT    the HOME HUB gave up waiting for data. HAP-NodeJS never closes
#                with it on its own (only NOT_ALLOWED, CANCELLED and
#                UNEXPECTED_FAILURE, or an HDSProtocolError's reason, which the
#                plugin's recording code never raises), so it can only be the
#                hub's DATA_SEND CLOSE (handleDataSendClose). Measured: all 3 landed
#                16-17 s after a last fragment, 1-4 fragments into the clip - a
#                stream that stopped. Every one sat in the stall below. Each
#                TIMEOUT clip that logged no recording error counts as a lost
#                clip (see LOST CLIPS).
#   5 UNEXPECTED_FAILURE  (filed in closed_other, like every code but 3 and 6)
#                the plugin's generator threw BEFORE its fragment loop - stream or
#                ffmpeg setup (camera-recording.ts) - or the hub sent it. The loop
#                itself catches every error and logs "motion recording error", so
#                those clips end CANCELLED 12 s later instead. A setup failure is
#                not mid-session, so it is never stall evidence. None 10-01..10-03.
# closed_with_error keeps the lumped count, unchanged; closed_timeout,
# closed_cancelled and closed_other split it and always sum to it per camera.
CLOSE_CODE_RE = re.compile(r"motion recording closed \(error code: (\d+)\)")
CLOSE_TIMEOUT = 6
CLOSE_CANCELLED = 3

# ---------------------------------------------------------------------------
# MID-SESSION VIDEO STALLS. Measured 2026-10-03 02:32-02:38 UTC on one camera:
# an on-demand session delivered four fragments of a recording and then no more
# video. The hub closed that recording, and the two that joined the same session,
# with TIMEOUT; every ffmpeg that opened the stream meanwhile (four snapshots, two
# recordings) failed with "Could not find codec parameters ... (Video: h264,
# none): unspecified size"; the snapshot path reported "ffmpeg input to image
# conversion failed with exit code: 234" and served a cached picture; and the
# session ran on for six minutes until its last consumer left. Two clips were
# lost and one cut short. Published, it read "error-coded closes: <cam>=3" - the
# same clause five benign max-duration closes produced that afternoon.
#
# One EPISODE = one on-demand session of a camera (STALL_SESSION_START to
# STALL_SESSION_END, bracketed with that camera) holding any stall evidence for
# that camera. Evidence:
#   - a TIMEOUT close, wherever it lands, once the camera's video had gone quiet:
#     its last "motion fragment #N sent" line at least STALL_SILENCE_S earlier, or
#     none in the window. The hub had a recording open and gave up on its data;
#     the silence is what makes that the camera's stall and not a hub- or
#     HDS-link timeout with video still flowing (closed_timeout counts both).
#     Measured: the 3 TIMEOUTs followed 16.2, 16.6 and 16.9 s of fragment
#     silence; every CANCELLED sat 12.0 s after its last fragment; a healthy
#     clip's fragments run 2.2 s apart (median, 4.8 s at p99), and its one 15.8 s
#     gap (10-02) drew no close. One that lands after its session's end marker
#     still belongs to that session - a recording can outlive the session's last
#     ffmpeg by seconds. (On 10-30..12-04 no TIMEOUT came with its own clip's
#     video still flowing, yet this camera-wide clock called 7 of 167 flowing -
#     an older clip's late fragment, or data resuming milliseconds before the
#     close - so the episode count can miss a stall. LOST CLIPS counts the clips
#     by the close alone.)
#   - an "unspecified size" or "exit code: 234" line bracketed with the camera,
#     WHILE its session is up. After the end marker it is a snapshot racing the
#     teardown, not a stall: measured 10-03 14:21:02, 0.1 s after a healthy
#     session ended ("session terminated before socket connected"), the same two
#     lines from one snapshot.
#   The bare "[rtsp @ 0x..]" / "[out#0/image2 @ ..]" ffmpeg lines are continuation
#   lines of the snapshot ffmpeg's multi-line output, whose first line - the
#   bracketed command echo - names the camera. Each is followed within 0-3 ms by
#   that ffmpeg's bracketed "exit code: 234" RPCResultError line, which is what is
#   read. The recording ffmpeg's "unspecified size" line is bracketed only when it
#   opens a stderr chunk (both 10-03 ones did); when it does not, the session's
#   TIMEOUT close still marks it.
# The slice head can open inside a session. Evidence seen before a camera's first
# marker is held until that marker says where it was (an end marker: inside; a
# start marker: outside). With no marker at all it counts: a stall spanning the
# whole window is the worst case, not a reason to read zero.
# A session that stalls, recovers and stalls again counts once. A snapshot that
# raced a session's FIRST keyframe would read as a stall; none of the 756
# sessions on 10-01..10-03 did that. A TIMEOUT that lands after the camera's NEXT
# start marker is keyed to that next session (two episodes if the first also had
# evidence). That needs the next session to start before the TIMEOUT lands: at
# most ~17 s after the end marker (the hub gives up 16-17 s after the last
# fragment), ~7 s after the usual idle end (752 of 756 sessions ended 10 s after
# their last consumer left; 4 ended at once, when the upstream closed). The
# shortest end-to-next-start gap on 10-01..10-03 was 18.4 s (749 gaps).
# 10-01 and 10-02 printed none of these lines; 10-03 holds exactly the one
# episode.
#
# THE EPISODE COUNT IS INFORMATIONAL; THE CLIPS A STALL COSTS ARE NOT. One
# six-minute episode in three days, which cleared by itself, is no basis for a
# threshold on episodes (see DOOR CONTACTS on inventing a bar from noise), so
# video_stalls does not page. It was first kept out of the alert entirely on the
# premise that every stalled recording also ends in a "motion recording error"
# (3 of 3 on 10-03), which the alert counts. That premise is false: of the 167
# TIMEOUT closes on 10-30..12-04, 151 closed a clip that never logged one (146 of
# the 160 that were stall evidence by the rule above), and one camera lost 24-28
# clips a day that way on 11-13..15 with no page. Each such clip now counts once
# among its camera's recording failures (see LOST CLIPS), whatever the camera's
# fragment clock read: that clock is the episode rule's alone.
STALL_SESSION_START = "WebRTC prebuffer session started"
STALL_SESSION_END = "WebRTC prebuffer session ended"
STALL_FFMPEG = ("unspecified size", "exit code: 234")
# A TIMEOUT close is stall evidence only this many seconds after its camera's last
# fragment line (see the TIMEOUT evidence above): above a healthy clip's fragment
# spacing, well under the 16.2-16.9 s after which the hub gave up.
STALL_FRAGMENT = " motion fragment #"
STALL_SILENCE_S = 10
# video_stall_times keeps the latest this many episodes; video_stalls stays exact.
# Home Assistant's recorder stores NONE of an entity's attributes once their JSON
# passes 16 KiB (MAX_STATE_ATTRS_BYTES; this payload runs ~2.5 KiB), which would
# blank the recorded history of every attribute here, so a camera that stalls in
# every session must not be able to grow the list without bound.
STALL_TIMES_MAX = 20

# ---------------------------------------------------------------------------
# LOST CLIPS (2026-12-06). The alert metric counts lost or truncated clips: each
# "motion recording error", plus each clip the hub closed with TIMEOUT (6) whose
# generator never logged one. A clip that did both counts once, through its
# error. No other close code counts: CANCELLED (3) also ends a healthy clip at its
# maximum length, and the lumped closed_with_error stays context. The unit is
# unchanged - one lost or truncated clip - so ALERT_HR, MIN_EVENTS and the 6 h
# window keep their meaning; a clip the hub gave up on without an error line was
# simply not seen before. The window record keeps these clips in "stalls" (see
# FIXED RATE WINDOW); `counts` (and so `rates`) is recording_errors plus them.
#
# A TIMEOUT is the hub's own verdict that the clip's data stopped (see HKSV CLOSE
# REASONS), so the close alone is the evidence; the camera-wide fragment clock of
# the episode rule above is not used here. Measured on the engine-log archive
# 2026-10-30..12-04, giving each "motion fragment #N sent" line to the generator
# whose count it continues, and a line two counts fit to the older generator (4
# of the 137,679 fragment lines then fit none; 11 if it goes to the open one):
# 163 of the 167 TIMEOUT closes came 10 s or more after their own clip's last
# fragment (or its start), and in the other 4 the clip's data resumed 9-20 ms
# before the close after a 16.0-16.6 s gap (162 read so either way). The
# camera-wide clock called 7 of the 167 "fragments still flowing": those 4, and 3
# where an OLDER clip's fragment, sent after its own close, had reset it.
# Of the 167, 16 logged an error: 13 on one camera, in 4 bursts where the stream
# stayed dead until the clip's maximum length and the plugin's cleanup threw
# (151-172 s after the close), and 3 within 2.4 s of it (one 2 ms before it).
# 151 did not: 110, 32, 7, 1 and 1 on five cameras (the plugin's generator
# returns without logging when data reaches it after the close).
# Counting per stall episode instead - an episode only if its camera logged no
# error within it plus a slack - would count 96 of the 140 episodes with such a
# close, and drop clips whose camera's error belonged to ANOTHER clip.
#
# The lines carry no recording id, so a clip is identified by order. Measured on
# the same archive (8,594 recordings, 9 cameras):
#   - "motion recording started" opens the camera's ONE recording stream. With
#     the 4 recordings an engine restart cut off set aside (they never log a
#     close or a finish), no start ever found the camera's previous stream still
#     open, so a close belongs to the camera's latest start.
#   - An engine restart logs CLIP_RESTART once per camera (126 such lines); each
#     of the 4 cut-off recordings was still open at its camera's. There the
#     camera's open recordings are dropped. A later end line of the same camera
#     came 187 s after one of them started, so age alone (CLIP_LIFE_S, below,
#     kept as the backstop) would have paired it with the cut-off recording.
#   - The plugin's fragment generator ends with one "motion recording finished";
#     when it failed, its "motion recording error" comes first and the finished
#     line is the camera's very next line, within 1 ms (94 of 94). So an error
#     ends its generator, and the finished line right after it is the same end.
#   - Generators overlap (after a TIMEOUT one can wait up to 172 s for data) but
#     end in the order their recordings started. Paired so, all 223 CANCELLED
#     closes land exactly 12.0 s after their own generator's end (HAP's close
#     timeout); of the other 8,366 closes, 8,364 land before their generator's
#     end and 2 at most 0.14 s after it. That pairing cannot order two generators
#     that end milliseconds apart, so the order was also checked by fragment
#     number: of the 44 TIMEOUT clips with no error whose generator ended while a
#     younger one was open, the fragment line right before that end continues
#     only the clip's own count in 15, fits both clips in 14 and is no fragment
#     in 3. In the other 12 it continues the clip's own count or only the
#     younger's, depending on which clip an earlier line that both counts fitted
#     is given to. So the numbers fit this order but do not prove it. Nor did any
#     error come at an older clip's maximum length after a younger clip had
#     finished - the one order that would count a clip twice here.
#   - A generator ends within 192 s of its start (measured maximum; the plugin's
#     clips run at most 180 s, then its pipes close 10 s later).
#
# A clip counts as soon as its TIMEOUT close is seen: it is lost either way, and
# an error that ends its generator later replaces it. At the slice head a
# generator that started before the slice can still be running, and its end
# would be read as a later clip's; the longest chain of overlapping generators
# measured was 372 s (one camera, all four of its bursts). So the recordings are
# read from the slice's first line, before the 6 h trim (the 60,000-line slice
# reaches back past the window on most polls, and those lines are the context),
# and a slice judges only the clips closed at least STALL_GUARD_S after the
# first line it read; earlier ones keep the verdict REC_STATE holds. A verdict is
# final only once its poll saw CLIP_LIFE_S past the close (the generator had
# ended), so the guard never reaches past CLIP_LIFE_S before the record's end.
# A slice that starts that late - a short journal after missed polls - first
# reads the record's "tail": the recordings of its last CLIP_TAIL_S, from
# "tail_from" on. The clips closed in the record's last CLIP_LIFE_S are then
# judged again with STALL_GUARD_S of context, the error that ends one inside the
# slice included. A new record, one after a hole, or one written before this
# change (or by the older script after a rollback) holds no verdicts and no
# tail, and the slice then judges from its first line. The clips before that
# line were not judged, so the record's span restarts there too, as after a hole
# (see FIXED RATE WINDOW): a slice that reached back past the 6 h cutoff loses
# nothing, and a shorter one starts a shorter window that grows back to 6 h.
CLIP_RESTART = " prebuffer sessions starting in "   # per camera, at an engine start
CLIP_LIFE_S = 240      # a generator not ended this long after its start never will
STALL_GUARD_S = 600    # head context a slice needs to judge a clip's close
CLIP_TAIL_S = STALL_GUARD_S + CLIP_LIFE_S   # the record's tail: its last recordings
CLIP_KINDS = ("s", "t", "c", "e", "f", "r")  # clip_events kinds


# ---------------------------------------------------------------------------
# NOT RECORDING (2026-12-09). Every failure above is a failure of a recording that
# was made, so a home hub that asks for none reads as a perfect 0.0/h. On
# 2026-12-08 02:45 UTC HomeKit stopped recording every camera; motion still
# reached Scrypted and Home Assistant, and this sensor said "no recording errors"
# for a day. So each motion onset is also matched with a recording.
#
# A motion is recorded when its camera logs any line of a recording's life
# (clip_events: started, closed, error, finished) from REC_BEFORE_S before the
# onset - one is already running, at most 192 s long - to REC_AFTER_S after it.
# The hub starts one within 2 s (p99). Measured on the engine-log archive: 1 of
# the 9,620 onsets from 2026-10-30 to the outage went unrecorded, and all 245 of
# the 24 h after it. Any one recording ends a run, so before the outage no run of
# unrecorded motions was longer than 1.
#
# A camera is NOT RECORDING after NOREC_MIN unrecorded motions in a row that span at
# least NOREC_HOLD_S, so a hub or an engine that restarts in less cannot raise it
# on its own (it can complete a run that an earlier unrecorded motion opened, with
# no recording since). A whole-home OUTAGE is the same test on the motions of all
# cameras together, at least two of them, since any camera last began a recording:
# the busy cameras show it long before each quiet one would on its own. A camera
# whose own run is older than that recording is out by itself and is no evidence
# of an outage. Only a "started" line ends a run or proves the hub alive; the
# other lines of a recording can belong to one that began before the hub went.
#
# An outage ends when two cameras have begun recordings again (one that misses a
# motion afterwards no longer counts). Each camera whose run began in it is then
# WAITING: its unrecorded motions may be the outage's alone, and one camera
# recording says nothing about another. Its run is closed, so its next unrecorded
# motions start a new one, judged like any camera's (as part of a relapse of the
# whole home, too); only its own recording clears it. Waiting cameras keep the
# verdict on (recording_gap.waiting) without a page, so a recovery is not
# announced before each camera has shown it; one still out is paged by its new run.
# A new outage needs a camera that an ended outage did not leave waiting: two whose
# unrecorded motions fell in it and that stayed dead would otherwise read as the
# whole home at night, when no working camera has motion to record. A dead camera
# with no motion during the outage never waited, so it still counts.
#
# Only a recording clears: no motion, a poll that fails, or an engine that logs
# nothing leaves the runs in NOREC_STATE as they were. A motion is judged once,
# when the log has run REC_AFTER_S past it. After a hole in the log (a slice that
# starts past the last motion judged) judging resumes REC_BEFORE_S into the slice,
# where a recording already running would show.
NOREC_STATE = os.environ.get("CAMFLAP_NOREC_STATE", "/config/.cam_flap_norec_state.json")
NOREC_MIN = 3
NOREC_HOLD_S = 1800
REC_BEFORE_S = 240
REC_AFTER_S = 60


_TS_FMT = "%Y-%m-%d %H:%M:%S"


def _utc(t):
    """Engine-log timestamps are UTC. calendar.timegm, never
    datetime.timestamp(), which applies the container's local offset to a naive
    value and would shift every stored verdict against time.time()."""
    return calendar.timegm(time.strptime(t, _TS_FMT))


def judge_doors(door_events, cam_motion, win_start, win_end):
    """Judge door openings and trips against camera motion within
    DOOR_MOTION_WINDOW_S - but only those whose whole evidence window lies inside
    the log slice [win_start, win_end]; everything else is deferred.

    Without that guard both edges manufactured verdicts. Measured 2026-09-14: 3 of
    the 10 distinct misses recorded since the detector shipped were artifacts. At
    the leading edge the covering camera had fired seconds BEFORE the door and
    that motion line had already scrolled out of the slice (-46 s, -8 s); at the
    trailing edge the door was judged before the camera's later line existed
    (+72 s). The slice start is usually set by the 60,000-line fetch rather than
    the time trim, and the log arrives in probe bursts, so exposure scales with log
    VOLUME between the two lines, not with the seconds between them. The same gap
    produced false orphans and briefly turned real misses into orphans.

    A trip also needs DOOR_TRIP_S of look-back inside the slice, because whether
    an opening STARTS a trip depends on the opening before it: once that earlier
    opening scrolls out, a re-opening would be judged as a new trip and inflate the
    denominator. Both bounds are strict because the first and last seconds of the
    slice can be partial (timestamps are whole seconds). Deferral drops nothing: overlapping samples judge every event
    with full context unless the sensor stops running for hours.

    Rules kept from earlier releases: repeat openings of one door inside
    DOOR_TRIP_S are one TRIP (an edge transition is not a physical event);
    orphan_times are [time, door] pairs so they stay attributable after the log
    rotates; motion maps through CAMS because the log carries display names while
    DOOR_CAMERA holds entity stems.
    """
    W = DOOR_MOTION_WINDOW_S
    lead = max(W, DOOR_TRIP_S)
    motion = []
    for t, c in cam_motion:
        try:
            motion.append((_utc(t), CAMS.get(c)))
        except Exception:  # noqa: BLE001
            pass
    openings = []
    for t, name in door_events:
        try:
            openings.append((t, _utc(t), name))
        except Exception:  # noqa: BLE001
            pass
    res = {"doors": {}, "orphan_by_name": {}, "orphan_times": [], "deferred": 0, "trips": []}
    for t, te, name in openings:
        if not (te - W > win_start and te + W < win_end):
            res["deferred"] += 1
            continue
        res["doors"][name] = res["doors"].get(name, 0) + 1
        if not any(abs(mt - te) <= W for mt, _ in motion):
            res["orphan_by_name"][name] = res["orphan_by_name"].get(name, 0) + 1
            res["orphan_times"].append([t, name])
    last_open = {}
    for t, te, name in openings:
        head = not (name in last_open and te - last_open[name] <= DOOR_TRIP_S)
        last_open[name] = te
        if not head or not (te - lead > win_start and te + W < win_end):
            continue
        cam = DOOR_CAMERA.get(name)
        near = sorted({c for mt, c in motion if c and abs(mt - te) <= W})
        if cam is None:
            verdict = None
        elif cam in near:
            verdict = "saw"
        elif near:
            verdict = "missed"
        else:
            verdict = "unseen"
        res["trips"].append([t, name, cam, near, verdict])
    return res


def _finite(x):
    return (isinstance(x, (int, float)) and not isinstance(x, bool)
            and x == x and abs(x) != float("inf"))


def close_kind(ln):
    """'timeout', 'cancelled' or 'other' for an error-coded close line (see HKSV
    CLOSE REASONS). A code that does not parse is 'other', so the three always
    sum to closed_with_error."""
    m = CLOSE_CODE_RE.search(ln)
    code = int(m.group(1)) if m else None
    if code == CLOSE_TIMEOUT:
        return "timeout"
    if code == CLOSE_CANCELLED:
        return "cancelled"
    return "other"


def stall_note(spans, key, t0, t1=None):
    """Widen spans[key] = [first, last] to cover stall evidence t0..t1. Times are
    "YYYY-MM-DD HH:MM:SS" strings (lexicographic) or None for an unstamped line."""
    t1 = t0 if t1 is None else t1
    span = spans.setdefault(key, [t0, t1])
    if t0 is not None and (span[0] is None or t0 < span[0]):
        span[0] = t0
    if t1 is not None and (span[1] is None or t1 > span[1]):
        span[1] = t1


def load_background(now):
    """{camera: [24 chance-of-firing values by UTC hour]} from cam_motion, or None."""
    try:
        with open(MOTION_STATE) as fh:
            bg = (json.load(fh) or {}).get("background") or {}
        if not _finite(bg.get("computed_at")) or now - float(bg["computed_at"]) > BACKGROUND_MAX_AGE_S:
            return None
        if bg.get("hour_basis") != "utc" or not isinstance(bg.get("p"), dict):
            return None
        if float(bg.get("window_s", -1)) != DOOR_MOTION_WINDOW_S:
            return None   # rates for a different window would mean something else
        return bg["p"]
    except Exception:  # noqa: BLE001 - no rates = old behaviour, never a failure
        return None


def corroboration_is_strong(near, te, background):
    """True if at least one corroborating camera rarely fires by chance at that hour.

    A camera without a rate for that hour counts as strong: unknown chance must not
    discard evidence."""
    if background is None or not isinstance(near, list):
        return True
    hour = int(te // 3600) % 24
    for c in near:
        if not isinstance(c, str):
            return True
        rates = background.get(c)
        try:
            p = rates[hour] if isinstance(rates, list) and len(rates) == 24 else None
        except Exception:  # noqa: BLE001
            p = None
        if p is None or not _finite(p) or p <= CORR_MAX_CHANCE:
            return True
    return False


def door_feed_state(silent_h, watched_h):
    """Classify the door feed (see DOOR FEED) as "live", "silent" or "unknown".

    silent_h   hours since the newest door opening the record has seen (any door,
               paired with a camera or not), or None if it has seen none. Never
               negative: a stamp ahead of the clock reads 0.
    watched_h  hours the record has been looking for openings (since feed_since):
               how long a silence it could have seen.

    Whatever is not "live" makes the door-coverage binary unavailable, so this
    decides when the stack stops claiming the doors are covered.
    """
    # One opening proves the feed delivers, so it is live again at once - the first
    # opening after a silence (or from a new contact) needs no warm-up.
    if silent_h is not None and silent_h < DOOR_FEED_SILENT_H:
        return "live"
    # Silent only once the record has itself watched long enough to have seen an
    # opening; a record that started looking recently cannot call the feed dead.
    return "silent" if watched_h >= DOOR_FEED_SILENT_H else "unknown"


def feed_since_epoch(state, now, start=None):
    """When this record started looking for openings. A stored value is kept; a missing
    or bad one starts at this sample's start (it sees openings from there), else now."""
    fs = state.get("feed_since")
    if _finite(fs) and 0 < fs <= now + 60:
        return fs
    return start if _finite(start) and 0 < start <= now else now


def update_rolling(trips, now, covered_from=None, latest_open=None):
    """Merge newly judged trips into DOOR_STATE; return (rolling, failing, note, feed).

    latest_open is the epoch of this slice's newest door opening (any door), or
    None. The record keeps the newest opening it has ever seen as last_open, and
    feed is the published door_feed: {"state", "last_open", "silent_h",
    "watched_h"} from door_feed_state. A record that cannot be evaluated reports
    the feed as "unknown", never "live".

    covered_from is the earliest time this sample could judge a trip. The record
    keeps the earliest such time it has ever seen, so the published "days" says
    how much history the counts really span - never a flat DOOR_ROLLING_D that a
    fresh or rebuilt record has not earned. failing_since stamps the poll at which
    a camera first entered the failing set; the alert pushes only for a stamp
    that is fresh and newer than its own previous run.

    Each trip is stored once, keyed by (time, door); the edge guard means the
    first judgement already had full context, so later samples add nothing new.

    The record is evidence, not a dependency, so nothing here may fail the sensor
    - but nothing may fail SILENTLY either. A missing file is a fresh start. An
    unreadable one is set aside as .corrupt-<ts> and the record restarts - which
    does drop a failing camera out of the set - so the loss is reported in `note`
    on every poll until the lost history has aged out of DOOR_ROLLING_D. A
    record that cannot be written is also reported: its stamps would otherwise be
    re-minted every poll. Stored values are type-checked one trip at a time, so a
    hand-edited or damaged entry costs that entry, not the whole record."""
    note = None
    restarted_at = None
    try:
        with open(DOOR_STATE) as fh:
            state = json.load(fh)
        if not isinstance(state, dict):
            raise ValueError("door record is not a JSON object")
    except FileNotFoundError:
        state = {}
    except Exception:  # noqa: BLE001
        state = {}
        restarted_at = int(now)
        try:
            os.replace(DOOR_STATE, "%s.corrupt-%d" % (DOOR_STATE, int(now)))
        except Exception:  # noqa: BLE001
            pass
    try:
        known = state.get("trips") if isinstance(state.get("trips"), dict) else {}
        prev_since = state.get("failing_since") if isinstance(state.get("failing_since"), dict) else {}
        since = state.get("covered_from")
        if not _finite(since):
            since = None
        if _finite(covered_from):
            since = covered_from if since is None else min(since, covered_from)
        horizon = now - DOOR_ROLLING_D * 86400
        if restarted_at is None:
            ra = state.get("restarted_at")
            if _finite(ra) and horizon < ra <= now + 60:
                restarted_at = int(ra)
        if restarted_at is not None:
            note = ("door record unreadable at %s, restarted %.1f h ago - older history (and any "
                    "failing camera) lost; see .corrupt-%d" % (
                        time.strftime("%Y-%m-%d %H:%MZ", time.gmtime(restarted_at)),
                        max(0.0, now - restarted_at) / 3600.0, restarted_at))
        kept = {}
        for k, v in known.items():
            try:
                if (isinstance(v, dict) and isinstance(v.get("cam"), str)
                        and v.get("v") in ("saw", "missed", "unseen")
                        and _utc(k.split("|", 1)[0]) >= horizon):
                    kept[k] = v
            except Exception:  # noqa: BLE001
                pass
        for t, name, cam, near, verdict in trips:
            if cam is None or verdict not in ("saw", "missed", "unseen"):
                continue
            key = "%s|%s" % (t, name)
            try:
                if key not in kept and _utc(t) >= horizon:
                    # a trip first judged under 2026.10.3's host-time stamp: re-key, never count twice
                    lt = local_naive(t, _ZONE) if _ZONE[0] else None
                    lk = "%s|%s" % (lt, name) if lt else None
                    if lk and lk != key and lk in kept and not kept[lk].get("u"):
                        kept[key] = dict(kept.pop(lk), u=1)
                    else:
                        kept[key] = {"cam": cam, "v": verdict, "near": near, "u": 1}
            except Exception:  # noqa: BLE001
                pass
        days = round(max(0.0, now - max(since if since is not None else now, horizon)) / 86400.0, 1)
        # Door feed (see DOOR FEED), from the record's OWN bookkeeping only: last_open is
        # the newest opening of any door it has seen, and watched_h how long it has been
        # looking. Kept trips do not seed it: they hold paired doors only, so "no opening
        # for N h" taken from them can be false. Its own guard: a fault here costs the
        # feed verdict ("unknown" plus a note), never the trip record.
        last_open, feed_since = None, None
        try:
            lo = state.get("last_open")
            last_open = lo if _finite(lo) and 0 < lo <= now + 60 else None
            if _finite(latest_open) and latest_open > 0:
                lo = min(latest_open, now)    # a stamp ahead of the clock counts as now
                last_open = lo if last_open is None else max(last_open, lo)
            feed_since = feed_since_epoch(state, now, covered_from)
            # A gap in the looking (the monitor did not run, or every poll failed): this
            # sample starts after the last poll, so openings in between were never seen.
            # Watching starts again at this sample.
            ca = state.get("computed_at")
            if _finite(ca) and _finite(covered_from) and ca < covered_from - 60:
                feed_since = max(feed_since, min(covered_from, now))
            watched_h = (now - feed_since) / 3600.0
            silent_h = max(0.0, now - last_open) / 3600.0 if last_open is not None else None
            fstate = door_feed_state(silent_h, watched_h)
            if fstate not in ("live", "silent", "unknown"):
                raise ValueError("door_feed_state returned %r" % (fstate,))
            # Whole hours, floored: a published figure never reaches the threshold
            # before the state does.
            feed = {"state": fstate,
                    "last_open": time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(last_open)) if last_open is not None else None,
                    "silent_h": int(silent_h) if silent_h is not None else None,
                    "watched_h": int(watched_h)}
        except Exception as exc:  # noqa: BLE001
            feed = dict(FEED_UNKNOWN)
            note = (note + "; " if note else "") + "door feed not evaluated (%s)" % exc
        rolling = {c: {"trips": 0, "saw": 0, "missed": 0, "weak": 0, "unseen": 0, "run": 0,
                       "days": days, "last_saw": None, "last_trip": None,
                       "failing_since_ts": None}
                   for c in sorted(set(DOOR_CAMERA.values()))}
        background = load_background(now)
        # Keys start with the trip time, so sorted() is chronological - which the
        # run rule depends on. Weak/strong is decided once per trip (see WEAK
        # CORROBORATION) and persisted in the trip entry, so the record is stable.
        for k in sorted(kept):
            v = kept[k]
            r = rolling.get(v["cam"])
            if r is None:
                continue
            t = k.split("|", 1)[0]
            verdict = v["v"]
            if verdict == "missed":
                if not isinstance(v.get("weak"), bool) and background is not None:
                    v["weak"] = not corroboration_is_strong(v.get("near"), _utc(t), background)
                if v.get("weak") is True:
                    verdict = "weak"
            r["trips"] += 1
            r[verdict] += 1
            r["last_trip"] = t
            if verdict == "saw":
                r["last_saw"] = t
                r["run"] = 0
            elif verdict == "missed":
                r["run"] += 1
        failing = sorted(c for c, r in rolling.items()
                         if (r["trips"] >= DOOR_FAIL_MIN_TRIPS
                             and r["saw"] <= int(DOOR_FAIL_MAX_SAW_FRAC * r["trips"])
                             and r["missed"] + r["weak"] >= DOOR_FAIL_MIN_MISSED)
                         or r["run"] >= DOOR_RUN_MIN_MISSED)
        failing_since = {}
        for c in failing:
            ts = prev_since.get(c)
            failing_since[c] = int(ts) if _finite(ts) and 0 < ts <= now + 60 else int(now)
            rolling[c]["failing_since_ts"] = failing_since[c]
    except Exception:  # noqa: BLE001 - last resort for a shape not foreseen
        return {}, [], "door record could not be evaluated", dict(FEED_UNKNOWN)
    tmp = "%s.tmp.%d" % (DOOR_STATE, os.getpid())
    try:
        with open(tmp, "w") as fh:
            json.dump({"trips": kept, "rolling": rolling, "failing": failing,
                       "failing_since": failing_since, "covered_from": since,
                       "rolling_days": days, "restarted_at": restarted_at,
                       "last_open": last_open, "feed_since": feed_since, "feed": feed,
                       "computed_at": int(now)}, fh)
        os.replace(tmp, DOOR_STATE)
    except Exception:  # noqa: BLE001
        note = (note + "; " if note else "") + "door record not persisting"
        try:
            os.remove(tmp)
        except Exception:  # noqa: BLE001
            pass
    return rolling, failing, note, feed


def flapping_late(members, now, path=None):
    """Update FLAP_STATE for this poll's flapping list; return the late cameras."""
    path = path or FLAP_STATE
    try:
        with open(path) as fh:
            prev = json.load(fh)
    except Exception:  # noqa: BLE001 - no state: see below
        prev = None
    if not isinstance(prev, dict):
        # No record (first run of this version, or lost state): an episode already
        # running had its page before this poll, so its cameras count as old and
        # only a camera that starts flapping from now on can be late.
        prev = {"since": {c: 0.0 for c in members}, "ep": 0.0 if members else None}
    since = prev.get("since") if isinstance(prev.get("since"), dict) else {}
    since = {c: float(since[c]) if isinstance(since.get(c), (int, float)) else now
             for c in members}
    ep = prev.get("ep") if members else None
    if members and not isinstance(ep, (int, float)):
        ep = now
    tmp = "%s.tmp.%d" % (path, os.getpid())
    try:
        with open(tmp, "w") as fh:
            json.dump({"since": since, "ep": ep}, fh)
        os.replace(tmp, path)
    except Exception:  # noqa: BLE001 - a lost write costs at most one late page
        try:
            os.remove(tmp)
        except Exception:  # noqa: BLE001
            pass
    return sorted(c for c, t in since.items() if now - t >= FLAP_HOLD_S and t >= ep + FLAP_HOLD_S)


def clip_events(lines):
    """The recording lifecycle lines of a slice as (stamp, camera, kind), in journal
    order (see LOST CLIPS). kind: "s" started, "t" closed with TIMEOUT, "c" any
    other close, "e" a recording error, "f" finished, "r" the camera's engine
    restart. stamp is None on a line that carries none."""
    out = []
    for ln in lines:
        if " motion recording " in ln:
            if " motion recording started" in ln:
                kind = "s"
            elif " motion recording closed" in ln:
                kind = "t" if close_kind(ln) == "timeout" else "c"
            elif " motion recording error" in ln:
                kind = "e"
            elif " motion recording finished" in ln:
                kind = "f"
            else:   # "starting", always the line right before its "started"
                continue
        elif CLIP_RESTART in ln:
            kind = "r"
        else:
            continue
        for label, name in CAMS.items():
            if ("[%s]" % label) in ln:
                tsm = TS_RE.match(ln)
                out.append((tsm.group(1) if tsm else None, name, kind))
                break
    return out


def judge_clips(evs):
    """(close stamp, camera) of each clip the hub closed with TIMEOUT whose
    generator did not end in a recording error, in journal order. evs are
    clip_events (see LOST CLIPS)."""
    closed, stream, gens, erred = [], {}, {}, {}
    for t, cam, kind in evs:
        if kind == "r":   # an engine restart cut the camera's recordings off
            stream.pop(cam, None)
            gens.pop(cam, None)
            erred.pop(cam, None)
            continue
        after_error = erred.pop(cam, False)
        if kind == "s":
            clip = {"t": t, "close": None, "err": False}
            stream[cam] = clip
            gens.setdefault(cam, []).append(clip)
        elif kind in ("t", "c"):
            clip = stream.pop(cam, None)   # a close belongs to the camera's latest start
            if kind == "t":
                if clip is None:   # its stream opened before the slice
                    clip = {"t": t, "close": None, "err": False}
                    gens.setdefault(cam, []).append(clip)
                clip["close"] = t
                closed.append((clip, cam))
        elif kind == "e" or not after_error:
            # An error ends its generator; the "finished" line right after it is
            # that same end, so only a finished line no error came just before
            # ends one by itself.
            q = gens.get(cam) or []
            # a generator this old ended unlogged (an engine restart cut it off)
            while q and q[0]["t"] and t and _utc(t) - _utc(q[0]["t"]) > CLIP_LIFE_S:
                q.pop(0)
            if q:   # generators end in the order their recordings started
                q.pop(0)["err"] = kind == "e"
            if kind == "e":
                erred[cam] = True
    return [(c["close"], cam) for c, cam in closed if c["close"] and not c["err"]]


def clip_window(rec, evs, start, end):
    """The lost clips the record and the slice know of, and the record's new tail
    (see LOST CLIPS).

    rec is REC_STATE as read (anything unusable is no record), evs the slice's
    clip_events, start and end its first and last stamps, all in the naive UTC
    form. Returns (held, stalls, tail_from, tail): held is False when rec gave no
    usable verdicts, so nothing is known of the clips before the slice; stalls the
    lost clips, sorted; and the recordings of the last CLIP_TAIL_S with the stamp
    they reach back from."""
    form = "%Y-%m-%d %H:%M:%S"

    def at(t, s=0):
        return (datetime.strptime(t, form) + timedelta(seconds=s)).strftime(form)

    head, pre = start, []
    try:
        have, reached = at(rec["from"]), at(rec["to"])
        if reached < start:
            raise ValueError("a hole: what came before the slice is unknown")
        if not isinstance(rec["stalls"], list):   # a record from before LOST CLIPS
            raise TypeError("stalls")
        verdicts = []
        for t, c in rec["stalls"]:
            if not isinstance(c, str):
                raise TypeError("stalls")
            verdicts.append((at(t), c))
        try:   # the record's last recordings, where they reach back before the slice
            if not isinstance(rec["tail"], list):
                raise TypeError("tail")
            tail = []
            for t, c, k in rec["tail"]:
                if not isinstance(c, str) or k not in CLIP_KINDS:
                    raise TypeError("tail")
                tail.append((at(t), c, k))
            if at(rec["tail_from"]) < start:
                head, pre = at(rec["tail_from"]), [e for e in tail if e[0] < start]
        except Exception:  # noqa: BLE001 - no usable tail: judged from the slice's head
            head, pre = start, []
        guard = max(head, min(at(head, STALL_GUARD_S), at(reached, -CLIP_LIFE_S)))
        kept = [(t, c) for t, c in verdicts if t < guard]
    except Exception:  # noqa: BLE001 - no usable record: the slice judges from its head
        head, pre, have, guard, kept = start, [], None, start, []
    read = pre + evs
    own = [e for e in judge_clips(read) if e[0] >= guard or (have is not None and e[0] < have)]
    cut = at(end, -CLIP_TAIL_S)
    return (have is not None, sorted(kept + own), max(head, cut),
            [[t, c, k] for t, c, k in read if t is not None and t >= cut])


def recording_window(events, start, end, path=None, clips=None):
    """Merge this slice's recording errors into REC_STATE; return (events, minutes).

    events are (stamp, camera) pairs from the slice, start and end its first and
    last stamps, all in the naive UTC form, which sorts as time. minutes is the
    span the returned events cover (see FIXED RATE WINDOW).

    clips, when given, are the slice's clip_events from its first line (before any
    trim). The window's lost clips then go to the record's "stalls", and its last
    recordings to "tail" and "tail_from" (see LOST CLIPS); (events, minutes,
    stalls) is then returned."""
    path = path or REC_STATE
    form = "%Y-%m-%d %H:%M:%S"
    last = datetime.strptime(end, form)
    held = None
    try:
        with open(path) as fh:
            prev = held = json.load(fh)
        seen = {t for t, _ in events}     # stamps are whole seconds: an error in the
        kept = [(t, c) for t, c in prev["events"]   # head's second may precede the head
                if t < start or (t == start and t not in seen)]
        covered, reached = prev["from"], prev["to"]
        datetime.strptime(covered, form), datetime.strptime(reached, form)
    except Exception:  # noqa: BLE001 - no usable record: the slice is all that was seen
        kept, covered, reached = [], start, start
    if reached < start or covered > start:   # a hole, or the slice reaches further back
        kept, covered = [], start
    stalls = None
    if clips is not None:
        judged, stalls, tail_from, tail = clip_window(held, clips, start, end)
        if not judged and covered < start:
            # The record holds no verdicts (written before LOST CLIPS or by a
            # rolled-back script, or malformed): the clips before the slice were
            # not judged, so that time counts as unobserved and the record
            # restarts at the slice, as after a hole.
            kept, covered = [], start
    cutoff = (last - timedelta(minutes=WINDOW_MIN)).strftime(form)
    merged = [e for e in kept + sorted(events) if e[0] >= cutoff]
    covered = max(covered, cutoff)
    record = {"from": covered, "to": end, "events": merged}
    if stalls is not None:
        stalls = [e for e in stalls if e[0] >= covered]
        record.update(stalls=stalls, tail_from=tail_from, tail=tail)
    tmp = "%s.tmp.%d" % (path, os.getpid())
    try:
        with open(tmp, "w") as fh:
            json.dump(record, fh)
        os.replace(tmp, path)
    except Exception:  # noqa: BLE001 - the next slice overlaps this one, so it costs nothing
        try:
            os.remove(tmp)
        except Exception:  # noqa: BLE001
            pass
    minutes = (last - datetime.strptime(covered, form)).total_seconds() / 60.0
    return (merged, minutes) if stalls is None else (merged, minutes, stalls)


def motion_events(lines):
    """(stamp, camera) of each motion onset of a known camera, in journal order."""
    out = []
    for ln in lines:
        mm = MOTION_RE.search(ln) if "onMotionDetected" in ln else None
        tsm = TS_RE.match(ln) if mm else None
        if tsm and mm.group(1).strip() in CAMS:
            out.append((tsm.group(1), CAMS[mm.group(1).strip()]))
    return out


def _lost(runs):
    """Whether these runs [n, first, last] together are enough unrecorded motions."""
    return (sum(r[0] for r in runs) >= NOREC_MIN
            and max(r[2] for r in runs) - min(r[1] for r in runs) >= NOREC_HOLD_S)


def _norec_load(path):
    """NOREC_STATE as (to, heard, runs, out, wait); raises if it is not usable."""
    with open(path) as fh:
        p = json.load(fh)
    names, out = set(CAMS.values()), p["out"]
    if not _finite(p["to"]) or not (p["heard"] is None or _finite(p["heard"])):
        raise ValueError("norec state")
    runs = {c: [int(r[0]), int(r[1]), int(r[2])] for c, r in p["runs"].items() if c in names}
    if any(len(p["runs"][c]) != 3 or r[0] < 1 or r[1] > r[2] for c, r in runs.items()):
        raise ValueError("norec state")
    if out is not None:
        out = dict({k: {c for c in out[k] if c in names}
                    for k in ("cams", "back")},
                   since=int(out["since"]), motions=int(out["motions"]))
    return p["to"], p["heard"], runs, out, {c for c in p["wait"] if c in names}


def not_recording(motions, clips, start, end, path=None):
    """Match the slice's motions with its recordings and update NOREC_STATE (see
    NOT RECORDING); return (cameras not recording, gap).

    motions are motion_events and clips clip_events of the slice from its first
    line, start and end its first and last stamps, all naive UTC. gap is {"fleet":
    the whole-home outage {"since" (epoch of its first unrecorded motion),
    "motions"} or None, "cams": the same for each camera out on its own,
    "waiting": the cameras an ended outage left unconfirmed}."""
    path = path or NOREC_STATE
    done, heard, runs, out, wait = None, None, {}, None, set()
    upto = _utc(end) - REC_AFTER_S
    since = _utc(start) + REC_BEFORE_S
    try:
        done, heard, runs, out, wait = _norec_load(path)
        if done > upto + NOREC_HOLD_S:   # from a clock that ran ahead
            done, heard, runs, out, wait = None, None, {}, None, set()
    except Exception:  # noqa: BLE001 - no usable state: the slice is all that is known
        pass
    if done is not None:
        since = max(since, done)
    rec = {}                       # camera -> its recording lines' times
    began = []                     # (time, camera) of each recording's "started"
    for t, c, k in clips:
        if t is not None and k != "r":
            rec.setdefault(c, []).append(_utc(t))
            if k == "s":
                began.append((_utc(t), c))
    evs = [(t, 0, c) for t, c in began if since < t <= upto]
    for t, c in motions:
        t = _utc(t)
        if since < t <= upto and not any(t - REC_BEFORE_S <= x <= t + REC_AFTER_S
                                         for x in rec.get(c, ())):
            evs.append((t, 1, c))

    for t, missed, c in sorted(evs):
        if not missed:
            heard = t
            runs.pop(c, None)
            wait.discard(c)
            if out is not None:
                out["back"].add(c)
                if len(out["back"]) >= 2:
                    for k in [k for k, r in runs.items() if r[1] >= out["since"]]:
                        wait.add(k)
                        del runs[k]
                    out = None
            continue
        r = runs.setdefault(c, [0, t, t])
        r[0], r[2] = r[0] + 1, t
        if out is not None:
            out["motions"] += 1
            out["cams"].add(c)
            out["back"].discard(c)
            continue
        own = {k: r for k, r in runs.items() if heard is None or r[1] >= heard}
        if len(own) >= 2 and set(own) - wait and _lost(own.values()):
            out = {"since": min(r[1] for r in own.values()),
                   "motions": sum(r[0] for r in own.values()),
                   "cams": set(own), "back": set()}

    tmp = "%s.tmp.%d" % (path, os.getpid())
    try:
        with open(tmp, "w") as fh:
            json.dump({"to": max(since, upto), "heard": heard, "runs": runs,
                       "out": out and {k: sorted(v) if isinstance(v, set) else v
                                       for k, v in out.items()},
                       "wait": sorted(wait)}, fh)
        os.replace(tmp, path)
    except Exception:  # noqa: BLE001 - the next slice overlaps this one
        try:
            os.remove(tmp)
        except Exception:  # noqa: BLE001
            pass

    alone = {c: {"since": r[1], "motions": r[0]} for c, r in sorted(runs.items())
             if _lost([r]) and (out is None or r[1] < out["since"])}
    nr = set(alone) | (out["cams"] - out["back"] if out else set())
    return (sorted(nr),
            {"fleet": out and {"since": out["since"], "motions": out["motions"]},
             "cams": alone, "waiting": sorted(wait - nr)})


def emit(payload):
    base = {
        "span_min": None, "window_min": None, "rates": None, "counts": None,
        "recording_errors": None, "closed_with_error": None, "stream_errors": None,
        "push_undecryptable": None, "push_undecryptable_rate": None,
        "push_drops": None, "push_drop_rate": None,   # legacy aliases, same value
        "probe_counts": None, "probe_shortfall": [],
        "flapping": [], "flap_count": 0, "flapping_late": None,
        "worst": None, "worst_rate": -1, "updated_at": None,
        "door_openings": None, "door_orphans": None, "door_orphan_rate": None,
        "doors": None, "door_orphans_by_door": None, "door_orphan_times": None,
        "door_missed_by_cam": None, "door_miss_times": None,
        "door_cover_stats": None,
        "door_deferred": None, "door_rolling": None, "door_coverage_failing": None,
        "door_feed": None,
        "closed_timeout": None, "closed_cancelled": None, "closed_other": None,
        "video_stalls": None, "video_stall_times": None,
        "not_recording": None, "recording_gap": None,
        "summary": "", "error": None,
    }
    base.update(payload)
    print(json.dumps(base))
    sys.exit(0)


def fail(msg):
    emit({"summary": "error: " + msg, "error": msg})


def main():
    token = os.environ.get("SUPERVISOR_TOKEN")
    if not token and not os.environ.get("SUPERVISOR_SOCKET"):
        fail("no Supervisor access: SUPERVISOR_SOCKET and SUPERVISOR_TOKEN are both unset")

    global _ZONE
    _ZONE = stamp_zone(token)     # before the fetch: the version that serves the response
    try:
        with supervisor_open("/addons/%s/logs?verbose=true" % ADDON, token,
                             headers={"Range": "entries=:-%d:%d" % (LINES, LINES)},
                             timeout=45) as resp:
            raw = resp.read()
    except Exception as exc:  # noqa: BLE001
        fail("log fetch: %s" % exc)
    try:
        lines = [stamp_utc(ln, _ZONE) for ln in raw.decode("utf-8", "replace").splitlines()]
    except StampFormUnknown as exc:
        fail(str(exc))
    del raw

    # --- real wall-clock span from the verbose timestamps ---
    stamps = []
    for ln in lines:
        m = TS_RE.match(ln)
        if m:
            stamps.append(m.group(1))
            break
    for ln in reversed(lines):
        m = TS_RE.match(ln)
        if m:
            stamps.append(m.group(1))
            break
    if len(stamps) < 2:
        fail("no verbose timestamps in log (is ?verbose=true supported?)")
    try:
        t0 = datetime.strptime(stamps[0], "%Y-%m-%d %H:%M:%S")
        t1 = datetime.strptime(stamps[1], "%Y-%m-%d %H:%M:%S")
    except Exception as exc:  # noqa: BLE001
        fail("timestamp parse: %s" % exc)
    span_min = (t1 - t0).total_seconds() / 60.0
    if span_min < MIN_SPAN_MIN:
        fail("span too short (%.1f min) - log just rotated?" % span_min)
    # Read before the trim below: the recordings before the window are the context
    # its first clips are judged with (see LOST CLIPS).
    clips = clip_events(lines)
    # Before the trim too: a run of unrecorded motions can outlast the window.
    unrecorded, gap = not_recording(motion_events(lines), clips, stamps[0], stamps[1])
    if span_min > WINDOW_MIN:
        # keep only the last WINDOW_MIN minutes (timestamps are lexicographic)
        cutoff = (t1 - timedelta(minutes=WINDOW_MIN)).strftime("%Y-%m-%d %H:%M:%S")
        kept, past = [], False
        for ln in lines:
            m = TS_RE.match(ln)
            if m:
                past = m.group(1) >= cutoff
            if past:
                kept.append(ln)
        lines = kept
        span_min = WINDOW_MIN

    rec = {n: 0 for n in CAMS.values()}
    rec_events = []      # [(ts_string, camera)]: this slice's recording errors
    closed_err = {n: 0 for n in CAMS.values()}  # context tier, NOT the alert metric
    probes = {n: 0 for n in DEVICE_IDS.values()}
    stream_errors = 0
    push_undecryptable = 0
    push_open = True     # inside the dump of a push failure already counted; True at
                         # the slice head, which may open mid-dump (header cut off)
    push_code_left = 0   # lines left in which a counted header's code line may land
    door_events = []     # [(ts_string, door_name)]
    cam_motion = []      # [(ts_string, camera_name)]
    unknown_motion = {}  # camera names seen in the log but absent from CAMS
    closed_by = {k: {n: 0 for n in CAMS.values()} for k in ("timeout", "cancelled", "other")}
    stall_in = {}        # camera -> True inside a session, False after its end marker;
                         # absent until the camera's first marker (slice head: unknown)
    stall_sess = {}      # camera -> session ordinal; 0 = the one (if any) open at the head
    stall_head = {}      # camera -> [first, last] evidence held until its first marker
    stall_eps = {}       # (camera, session) -> [first, last] evidence times: ONE episode each
    stall_frag = {}      # camera -> time of its latest "motion fragment #N sent" line

    for ln in lines:
        # Door and motion lines are their own shapes and are collected BEFORE
        # the fault chain below; they must not disturb its if/elif ordering.
        # The suffix test is a necessary condition for DOOR_RE (it ends
        # ' entryOpen: true\s*$'); without it the lazy name class, which takes
        # spaces, went quadratic on a line full of ' i '.
        dm = DOOR_RE.search(ln) if ln.rstrip().endswith(" entryOpen: true") else None
        if dm:
            tsm = TS_RE.match(ln)
            if tsm:
                door_events.append((tsm.group(1), dm.group(1).strip()))
        else:
            mm = MOTION_RE.search(ln)
            if mm:
                nm = mm.group(1).strip()
                tsm = TS_RE.match(ln)
                if nm in CAMS:
                    if tsm:
                        cam_motion.append((tsm.group(1), nm))
                else:
                    # Do NOT drop it silently: an unrecognised camera is missing
                    # from the witness pool, which inflates the orphan count.
                    unknown_motion[nm] = unknown_motion.get(nm, 0) + 1

        # A push-decrypt failure counts at its FIRST matching line only; a later
        # matching line of its own dump is the same failure (see PUSH_DECRYPT).
        # Tracked here, outside the fault chain, so the chain's order is untouched.
        push_hit = any(p in ln for p in PUSH_DECRYPT)
        push_new = False
        if push_hit or push_open:
            push_cont = PUSH_DUMP_CONT_RE.match(ln) is not None
            own_code = (push_code_left > 0 and push_cont
                        and ("code: '%s'" % PUSH_DECRYPT[0]) in ln)
            push_new = push_hit and not (push_open and push_cont) and not own_code
            push_open = push_hit or push_cont
            if own_code:
                push_code_left = 0
            elif push_new and ("[%s]" % PUSH_DECRYPT[0]) in ln:
                push_code_left = PUSH_CODE_LINES
        if push_code_left:
            push_code_left -= 1

        # Video stalls (see MID-SESSION VIDEO STALLS): session markers and stall
        # evidence, tracked outside the fault chain like the push state above.
        if (" prebuffer session " in ln or "(error code: " in ln
                or STALL_FRAGMENT in ln or any(s in ln for s in STALL_FFMPEG)):
            scam = None
            for label, name in CAMS.items():
                if ("[%s]" % label) in ln:
                    scam = name
                    break
            if scam is not None:
                tsm = TS_RE.match(ln)
                sts = tsm.group(1) if tsm else None
                if STALL_SESSION_START in ln:
                    stall_head.pop(scam, None)   # held head evidence was outside any session
                    stall_sess[scam] = stall_sess.get(scam, 0) + 1
                    stall_in[scam] = True
                elif STALL_SESSION_END in ln:
                    if scam not in stall_in and scam in stall_head:
                        stall_note(stall_eps, (scam, 0), *stall_head.pop(scam))
                    stall_in[scam] = False
                elif "motion recording closed (error code:" in ln:
                    # a TIMEOUT counts only after fragment silence (no fragment
                    # line, or an unstamped one, leaves it counting)
                    last = stall_frag.get(scam)
                    quiet = (last is None or sts is None
                             or _utc(sts) - _utc(last) >= STALL_SILENCE_S)
                    if close_kind(ln) == "timeout" and quiet:
                        stall_note(stall_eps, (scam, stall_sess.get(scam, 0)), sts)
                elif STALL_FRAGMENT in ln:
                    stall_frag[scam] = sts
                elif any(s in ln for s in STALL_FFMPEG):
                    if stall_in.get(scam) is True:
                        stall_note(stall_eps, (scam, stall_sess[scam]), sts)
                    elif scam not in stall_in:
                        stall_note(stall_head, scam, sts)

        if "takePicture" in ln:
            m = PROBE_RE.search(ln)
            if m and m.group(1) in DEVICE_IDS:
                probes[DEVICE_IDS[m.group(1)]] += 1
        if "motion recording error" in ln or "motion recording closed (error code:" in ln:
            for label, name in CAMS.items():
                if ("[%s]" % label) in ln:
                    if "motion recording error" in ln:
                        tsm = TS_RE.match(ln)
                        if tsm:
                            rec_events.append((tsm.group(1), name))
                    else:
                        closed_err[name] += 1
                        closed_by[close_kind(ln)][name] += 1
                    break
        elif push_new:
            # Failures, not lines: a Node error dump names its code twice, in the
            # header and in "  code: 'ERR_...'" (cf. 212 EPIPE lines for 106
            # errors on this engine), and the second is a line of the same dump.
            push_undecryptable += 1
        elif any(f in ln for f in STREAM_FAULTS):
            stream_errors += 1

    # Head evidence for a camera that printed no marker at all: the whole slice
    # lay inside one session (or outside one), and a stall that long must show.
    for scam, span in stall_head.items():
        stall_note(stall_eps, (scam, 0), *span)
    video_stalls = {n: 0 for n in CAMS.values()}
    for scam, _ in stall_eps:
        video_stalls[scam] += 1
    video_stall_times = sorted(([t0, t1, scam] for (scam, _), (t0, t1) in stall_eps.items()),
                               key=lambda e: (e[0] or "", e[2]))[-STALL_TIMES_MAX:]

    # Judge door evidence only where this slice holds its whole window.
    win_start = None
    for ln in lines:
        m = TS_RE.match(ln)
        if m:
            win_start = _utc(m.group(1))
            break
    win_end = _utc(stamps[1])
    dj = judge_doors(door_events, cam_motion,
                     win_start if win_start is not None else win_end, win_end)
    door_by_name, orphan_by_name = dj["doors"], dj["orphan_by_name"]
    orphan_times, door_deferred = dj["orphan_times"], dj["deferred"]
    missed_by_cam, miss_times, cover_stats = {}, [], {}
    for t, name, cam, near, verdict in dj["trips"]:
        if cam is None:
            continue
        st = cover_stats.setdefault(cam, [0, 0])
        st[1] += 1
        if verdict == "saw":
            st[0] += 1
        elif verdict == "missed":
            missed_by_cam[cam] = missed_by_cam.get(cam, 0) + 1
            miss_times.append([t, name, cam, near])
    door_openings = sum(door_by_name.values())
    door_orphans = sum(orphan_by_name.values())
    door_orphan_rate = round(door_orphans / float(door_openings), 3) if door_openings else None
    latest_open = None   # this slice's newest opening of ANY door, paired or not
    for t, _ in door_events:
        try:
            te = _utc(t)
        except Exception:  # noqa: BLE001
            continue
        if _finite(te):
            latest_open = te if latest_open is None else max(latest_open, te)
    door_rolling, door_failing, door_note, door_feed = update_rolling(
        dj["trips"], time.time(),
        (win_start + max(DOOR_MOTION_WINDOW_S, DOOR_TRIP_S)) if win_start is not None else None,
        latest_open=latest_open)

    # Alert metric = lost or truncated clips: hard recording errors, plus the
    # clips the hub closed with TIMEOUT that ended without one (see LOST CLIPS),
    # each clip once. The lumped error-coded close count is reported as context
    # but excluded: code 3 also covers a benign max-duration cancel, so counting
    # it over-flags healthy cameras; of the codes, only a TIMEOUT enters, as the
    # clip it lost. The episode count (video_stalls) stays out: one episode can
    # cost several clips, or none.
    rec_events, window_min, lost_clips = recording_window(rec_events, stamps[0], stamps[1],
                                                          clips=clips)
    for _, name in rec_events:
        if name in rec:
            rec[name] += 1
    lost = {n: 0 for n in CAMS.values()}   # stalled clips with no recording error
    for _, name in lost_clips:
        if name in lost:
            lost[name] += 1
    fails = {n: v + lost[n] for n, v in rec.items()}
    rates = {n: round(v / window_min * 60, 1) for n, v in fails.items()}
    worst = max(rates, key=rates.get)
    flapping = sorted(
        n for n, r in rates.items()
        if r >= ALERT_HR_OVERRIDES.get(n, ALERT_HR) and fails[n] >= MIN_EVENTS
    )

    # A camera whose watchdog probes are quietly not completing. Measured
    # against expected cycles, because per-camera totals also contain HA
    # dashboard pulls which are NOT evenly spread across cameras.
    expected = span_min / PROBE_INTERVAL_MIN * PROBERS
    shortfall = sorted(n for n, v in probes.items()
                       if expected >= 10 and v < expected * PROBE_SHORTFALL)

    push_undecryptable_rate = round(push_undecryptable / span_min * 60, 1)
    if fails[worst]:
        summary = "worst %s %.1f/hr over %.0fm; %d cam(s) over threshold" % (
            worst, rates[worst], window_min, len(flapping))
        # The rates count lost clips; name those no recording error stands for, so
        # the summary still matches recording_errors. Absent when there are none.
        quiet_lost = sorted((n for n, v in lost.items() if v), key=lambda n: -lost[n])
        if quiet_lost:
            summary += "; incl. stalled clips with no recording error: " + ",".join(
                "%s=%d" % (n, lost[n]) for n in quiet_lost)
    else:
        # Nothing to rank: a "worst" camera at 0.0/hr reads as a fault, so the
        # window says so plainly and `worst` is None.
        summary = "no recording errors over %.0fm" % window_min
    if gap and gap["waiting"] and not unrecorded:
        summary = "RECORDING NOT CONFIRMED: %s (no recording since the outage); %s" % (
            ",".join(gap["waiting"]), summary)
    if unrecorded:
        # First, and instead of "no recording errors" when no camera records: with
        # no recordings there is nothing that could fail.
        note = "NOT RECORDING: " + "; ".join(
            "%s, %d motion event(s) with no clip since %sZ" % (
                who, g["motions"], time.strftime(_TS_FMT, time.gmtime(g["since"])))
            for who, g in ([("whole home", gap["fleet"])] if gap["fleet"] else [])
            + sorted(gap["cams"].items()))
        summary = note if gap["fleet"] and not fails[worst] else note + "; " + summary
    lead = summary
    if push_undecryptable_rate >= 1.0:
        summary += "; undecryptable push msgs %.1f/hr" % push_undecryptable_rate
    if unknown_motion:
        # Loud, because it silently corrupts the orphan metric.
        summary += ("; UNRECOGNISED CAMERA NAME(S) IN LOG: %s - orphan counts are "
                    "unreliable until CAMS is updated" % ",".join(sorted(unknown_motion)))
    # Not this slice: the door record spans days, the zone note is about the host.
    standing = ""
    # Door feed, only where door coverage is configured at all (DOOR_CAMERA). A failing
    # verdict still in the record is real evidence, so the clause then says no NEW
    # trips are being judged. A fault (watched_h None) adds no clause of its own:
    # door_note already says "door feed not evaluated (...)" or "door record could
    # not be evaluated".
    if DOOR_CAMERA and door_feed.get("state") != "live" and door_feed.get("watched_h") is not None:
        judged = ("no new door trips are being judged" if door_failing
                  else "door coverage is not being judged")
        if door_feed.get("state") == "silent":
            standing += "; NO DOOR FEED: %s - %s" % (
                ("no door opening for %d h (last %sZ)" % (door_feed["silent_h"], door_feed["last_open"]))
                if door_feed.get("last_open") else
                "no door opening in the %d h on record" % door_feed["watched_h"], judged)
        else:
            standing += "; door feed not established (%d of %d h watched, %s) - %s" % (
                door_feed["watched_h"], DOOR_FEED_SILENT_H,
                ("last door opening %sZ" % door_feed["last_open"]) if door_feed.get("last_open")
                else "no door opening", judged)
    if door_note:
        standing += "; " + door_note
    if _ZONE[2]:
        standing += "; " + _ZONE[2]
    if door_failing:
        standing += "; DOOR COVERAGE FAILING: " + ", ".join(
            "%s saw %d of %d door trips in %.1f days (%d strong + %d weak corroborated misses, %d nobody "
            "saw; %d strong misses in a row since it last saw its door)" % (
                c, door_rolling[c]["saw"], door_rolling[c]["trips"], door_rolling[c]["days"],
                door_rolling[c]["missed"], door_rolling[c].get("weak", 0), door_rolling[c]["unseen"],
                door_rolling[c].get("run", 0)) for c in door_failing)
    elif missed_by_cam:
        summary += "; door misses this window: " + ",".join(
            "%s %d/%d" % (c, cover_stats.get(c, [0, 0])[0], cover_stats.get(c, [0, 0])[1])
            for c in sorted(missed_by_cam, key=lambda k: -missed_by_cam[k]))
    if door_openings:
        summary += "; doors %d open" % door_openings
        if door_orphans:
            summary += " (%d with NO camera motion)" % door_orphans
    if shortfall:
        summary += "; probe shortfall: " + ",".join(shortfall)
    err_closes = sorted((n for n, v in closed_err.items() if v), key=lambda n: -closed_err[n])
    if err_closes:
        summary += "; error-coded closes: " + ",".join(
            "%s=%d" % (n, closed_err[n]) for n in err_closes)
    # Last, so a window without a stall publishes exactly the summary it did before.
    # Most episodes first; ties keep CAMS order, as the error-coded closes clause does.
    stalled = sorted((n for n, v in video_stalls.items() if v), key=lambda n: -video_stalls[n])
    if stalled:
        summary += "; mid-session video stalls: " + ",".join(
            "%s=%d" % (n, video_stalls[n]) for n in stalled)
    # The first clause is the rate window; the clauses left in summary are this slice.
    sliced = summary[len(lead):]
    if sliced and round(window_min) != round(span_min):
        sliced = "; last %.0fm: %s" % (span_min, sliced[2:])
    summary = lead + standing + sliced

    emit({
        "span_min": round(span_min, 1), "window_min": round(window_min, 1),
        "rates": rates, "counts": fails,
        "recording_errors": rec, "closed_with_error": closed_err,
        "stream_errors": stream_errors,
        "push_undecryptable": push_undecryptable,
        "push_undecryptable_rate": push_undecryptable_rate,
        # Legacy names retained so an existing template/automation cannot break
        # on this rename. Both carry the SAME value; new readers should use the
        # push_undecryptable_* pair, whose name does not assert a lost event.
        "push_drops": push_undecryptable, "push_drop_rate": push_undecryptable_rate,
        "probe_counts": probes, "probe_shortfall": shortfall,
        "flapping": flapping, "flap_count": len(flapping),
        "flapping_late": flapping_late(flapping, time.time()),
        "worst": worst if fails[worst] else None, "worst_rate": rates[worst],
        "updated_at": int(time.time() // HEARTBEAT_BUCKET_S) * HEARTBEAT_BUCKET_S,
        "door_openings": door_openings, "door_orphans": door_orphans,
        "door_orphan_rate": door_orphan_rate, "doors": door_by_name,
        "door_missed_by_cam": missed_by_cam, "door_miss_times": miss_times,
        "door_cover_stats": cover_stats,
        "door_deferred": door_deferred, "door_rolling": door_rolling,
        "door_coverage_failing": door_failing, "door_feed": door_feed,
        "door_orphans_by_door": orphan_by_name, "door_orphan_times": orphan_times,
        "closed_timeout": closed_by["timeout"], "closed_cancelled": closed_by["cancelled"],
        "closed_other": closed_by["other"],
        "video_stalls": video_stalls, "video_stall_times": video_stall_times,
        "not_recording": unrecorded, "recording_gap": gap,
        "summary": summary,
    })


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:  # noqa: BLE001 - JSON-always contract
        fail("unhandled: %s" % exc)
