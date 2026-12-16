# Operations guide — running the single-Scrypted-engine camera stack

Everything that runs *after* the [migration](migration-runbook.md) is done: keeping live view working (and why prebuffer is not the way to make it instant), getting motion and doorbell presses back into Home Assistant, watching for silently‑dead cameras, announcing the doorbell, keeping it all healthy, and what the monitoring itself costs (§9). Addresses/tokens/credentials are placeholders — substitute your own.

Conventions used below:
- `<HA_HOST_IP>` — the IP where HA (and the Scrypted add‑on) is reachable on your LAN.
- `<SCRYPTED>` — `https://<HA_HOST_IP>:10443` (admin) / `http://<HA_HOST_IP>:11080` (insecure).
- `<cam>` — a camera's short name; `<cid>` — its Scrypted device id; `<token>` — its per‑stream token.

---

## 1. Instant live view (and why prebuffer is not how you get it)

By default a Ring live view is **on‑demand**: opening it makes Scrypted negotiate a fresh stream with Ring's cloud, so first frame lands in ~3 s (and the HLS fallback path can be ~10 s).

**Prebuffer** keeps a warm rolling stream so live view opens in **~0.1 s**. **But the cost is severe and easy to miss: Ring progressively stops delivering motion events for a persistently‑streamed camera — wired or battery.** The cloud treats the camera as "in live view" and suppresses its event pushes, decaying over roughly a week-plus, camera by camera, while every pull path (streams, snapshots, probes) stays green — so HomeKit/HKSV and the MQTT sensors silently go blind. A one‑ or two‑day "motion still works" verification passes during the decay window and proves nothing. Ring's periodic Snapshot Capture also pauses on a streamed camera. **Default to prebuffer OFF; consider it only for a camera whose motion events you genuinely don't need.** One honest caveat: the suppression mechanism was **measured under a standard (non-24/7) Ring plan**. Under a plan with 24/7 continuous recording the camera is *always* streaming to Ring's cloud, which may change how additional client sessions are treated — unknown until tested. If you ever re-test, do it on ONE low-value camera with a per-camera motion dead-man watching it (see `cam_motion.py`), and hold the verdict for at least a week: the original suppression took ~10 days to fully manifest and short verifications pass falsely.

**If you accept that trade for a specific camera:**

1. In Scrypted, on each wired camera, set the Rebroadcast/prebuffer mixin's **Prebuffered Streams** to include the stream you serve (e.g. the WebRTC/RTSP stream).
2. **Reload the prebuffer plugin.** The buffer loop does **not** start on a live setting change — the setting looks like a no‑op until the plugin is reloaded (`plugins.reload('@scrypted/prebuffer-mixin')` via the client API, or restart the plugin from the UI).
3. Verify: a WebRTC/`camera.stream` request now returns in ~0.1 s instead of ~3 s.

**Cost:** roughly a few % CPU per continuous stream and a low‑bitrate substream's worth of bandwidth each. On a modern quad‑core host, all cameras prebuffered is typically <10% CPU. Confirm the streams **stay up** (no reconnect churn) — a soak that watches the online/​stream state for 20–30 min is the check.

**One camera may refuse to warm.** A camera whose encoder emits **keyframes on‑demand** (some models emit H.264 High profile with sparse keyframes) will log `Unable to find sync frame in rtsp prebuffer` — the buffer is warm but has no decodable frame, so it waits for the next keyframe and stays at ~3 s. This is a hardware/GOP property, not tunable from Scrypted; leave that one camera on‑demand (a continuous stream that never warms just wastes a session).

**Snapshots ride the prebuffer when it exists.** The snapshot plugin's "Snapshots From Prebuffer" defaults to using the warm stream — so after disabling prebuffer, cameras can throw snapshot **500s** until that setting is explicitly set to Disabled (falling back to Ring's stored snapshot / live capture). Expect ~10 s live-capture snapshots for the first minutes after the switch, until Ring's Snapshot Capture cache (§4) resumes on the no-longer-streamed camera.

---

## 2. go2rtc WebRTC survives with a reload-on-restart automation

HA's built‑in **go2rtc** serves the Generic Cameras' WebRTC live view, and the browser negotiates WebRTC first (falling back to HLS). But **an HA restart can leave go2rtc unable to serve the Generic‑Camera sources** — every `camera/webrtc/offer` returns `go2rtc_webrtc_offer_failed` even though the stream source is a perfectly valid RTSP URL. Live view then silently falls back to the slow HLS path.

**Fix (immediate):** reload the go2rtc config entry:

```
POST /api/config/config_entries/entry/<go2rtc_config_entry_id>/reload
```

(the equivalent WS `config_entries/reload` command is not available; use the REST endpoint). Within seconds all cameras answer WebRTC again: ~3 s to first frame on demand, ~0.1 s only for a camera deliberately prebuffered (§1).

**Fix (durable):** add an automation so it self‑heals after every restart. Trigger on HA `start`, wait a couple of minutes for Scrypted's rebroadcast to warm, then reload the go2rtc entry:

```yaml
alias: go2rtc - reload after HA start (restore camera WebRTC)
mode: single
trigger:
  - platform: homeassistant
    event: start
action:
  - delay: "00:02:00"
  - service: homeassistant.reload_config_entry
    data:
      entry_id: "<go2rtc_config_entry_id>"
```

> There is also an upstream `go2rtc async_close_session` `KeyError` that spams tracebacks under rapid WebRTC session churn (e.g. many offers in quick succession). It is benign for normal one‑view‑at‑a‑time use; the real fix is an HA core version that includes the upstream patch.

---

## 3. Motion + doorbell press → Home Assistant (MQTT)

When Scrypted becomes the sole Ring client, motion and doorbell events reach **HomeKit** but stop reaching HA (HA no longer runs the Ring integration). Restore them with Scrypted's **MQTT** plugin publishing to your broker via **Home Assistant MQTT discovery** — HA then materializes `binary_sensor`s automatically.

Do **not** use the reverse‑direction "Home Assistant" Scrypted plugin — that *imports HA entities into Scrypted*, the wrong way.

**Setup:**

1. Install `@scrypted/mqtt`. Point its **External Broker** at your MQTT broker with a broker username/password (`<mqtt_user>`/`<mqtt_pass>`). With Scrypted as the add‑on and the Mosquitto add‑on on the same host, use `mqtt://127.0.0.1:1883`: Scrypted runs on the host network and Mosquitto publishes 1883 on the host. A broker URL pinned to the host's LAN address stops all motion and doorbell events the moment that address changes, while the snapshot probes stay green, so only the motion monitors can notice (a DHCP change on 2026‑11‑13 cut motion this way). The plugin reads the broker URL only when each camera's client connects, so after changing it, re‑save each camera's MQTT settings (or reload the plugin) and confirm one client per camera in the broker log.
2. Apply the MQTT **mixin** to each camera (the mixin is stored in the device's `mixins` array — note it does **not** add a `mixin:@scrypted/mqtt` string to the `interfaces` list, so don't mistake its absence there for "not applied").
3. Scrypted publishes retained HA‑discovery config under `homeassistant/binary_sensor/<prefix>-<cid>/…`. HA auto‑creates:
   - `binary_sensor.<cam>_motion` (MotionSensor)
   - `binary_sensor.<cam>_online` (availability)
   - `binary_sensor.<doorbell>_...` (the doorbell's BinarySensor / press)

**Polish (optional):** the discovered entities come in with generic names and no `device_class`. Set `device_class: motion` / `connectivity` and rename via the HA entity registry. Freshly discovered entities read `unknown` until the first event; publishing a retained baseline (`false` for motion, `true` for online) shows real state immediately.

**Retained motion replays at a start.** The broker holds a retained `motionDetected` value for every camera, and it is not only the baseline above: on the reference fleet a retained `true` replayed at Home Assistant starts (2026-11-08, 2026-11-11 and 2026-11-27), which only a retained publish leaves behind, so the plugin's motion publishes are retained there (inferred from the replays; confirm with the broker's retained message for one motion topic). Home Assistant re-reads every retained value whenever it connects, so a camera whose motion was `on` when Home Assistant stopped, and whose `false` did not reach the broker while it was down (as at a host reboot), comes back `on` about 0.5 s after the start's `unknown` row: a new row that repeats an event already recorded. `cam_motion.py` drops an `on` row that lands within 60 s of an `unknown` or `unavailable` row when the camera's last `on`/`off` row before it was `on`, and reads each camera's rows back past the start of the window it fetches (§9.5) as far as that test needs, so where the window starts does not change which rows it drops. The rows cannot tell a replay from a new event that began while Home Assistant alone was down (Scrypted and the broker up, so the earlier event's `false` reached the broker and wrote no row) and was still `on` at the reconnect; such an event is dropped too. The cost is that one event: the camera's staleness clock stays on the earlier event, older by less than the downtime plus that event's ~30 s, and corroboration loses that event. Anything else that reads motion state at start-up sees every such row as a new `on`.

**Verify it end‑to‑end** by watching a real motion event flow broker → HA and land on the sensor with the same timestamp; a state *transition* is the only proof (a static snapshot isn't).

**The event path can die while everything else stays green.** Motion/doorbell events ride a cloud **push subscription** inside the camera-source plugin; snapshots, live view, and health probes are all **pull** paths. The subscription can wedge silently — every stream keeps working, every snapshot probe passes, the MQTT broker and HA integration are healthy, and yet no motion event flows (HomeKit/HKSV stops getting motion too, so no clips record). Four operational consequences and the fix:

- **The discovery `_online` sensors cannot catch this** — they're seeded retained values that stay `on` with the bridge dead. Don't read 9/9 online as "events work."
- **Detection needs a motion-shaped dead-man**: alert when the *whole fleet* has reported zero motion over a rolling window, checked hourly and around the clock (see the shipped `cameras_motion_stale_alert`). Fixed twice-daily checks let a wedge run half a day. A flat bar must sit above the fleet's longest natural quiet as an hourly check sees it (the shipped bar is 9 h, against a worst observed check of 7.89 h), so add a time-of-day check as well: the shipped `camera_motion_fleet_drop_alert` pages when no camera has fired for 2 h at an hour that is normally busy, measured against the same clock window on each of the previous 14 days. It paged the 2026-10-28 push-decrypt outage in replay 2.1 h after the last onset; the 9 h check never fired. **Make it per-camera as well as fleet-wide**: a fleet-wide check only fires when *every* camera is silent, so one camera whose motion path dies stays invisible while its neighbours keep the fleet looking healthy — that blind spot hid a dead camera for a week here. Source the timestamps from the **recorder**, not entity `last_changed`, which resets on every restart and would mask staleness for the length of the window (see the shipped `cam_motion.py`).
- **A cloud PLAN change is a system event — treat it like a maintenance window.** Changing the camera subscription tier can reset the cloud clip-history epoch (queries return zero for *everything* older than the transition — an outage/reset, not evidence of missing recordings), alter snapshot cadence, and re-arm or alter motion settings server-side. After any plan change, re-verify every monitor's watched signals and re-measure baselines before trusting alerts or concluding anything from cloud-API results. Also note the clips API pages: expect a fixed cap per query (20 observed) served latest-first — count by windowed pagination, never one call.
- **Undecryptable pushes are lost events.** The plugin learns of motion and doorbell presses only from these pushes, so a push it cannot decrypt is an event that never arrives. A comparison of the engine's logged motion detections with HA cannot see one: a push that fails to decrypt never becomes a detection. FCM now sends the `crypto-key` header as `dh=KEY; p256ecdsa=SIG`. The push receiver bundled in Scrypted Ring plugin 0.0.145 and earlier strips `dh=` with `slice(3)`, which leaves the suffix on the key, so every push in the new form fails with `ERR_CRYPTO_ECDH_INVALID_PUBLIC_KEY` ([dgreif/ring#1709](https://github.com/dgreif/ring/issues/1709)). Plugin 0.0.147 (2026-11-03) parses the header, so update the plugin; re-authenticating does not help.
  - **What the tripwire can still see.** Since 0.0.147 the receiver logs a dropped message (`Message dropped as it could not be decrypted: …`) at debug, and the engine log carries no debug lines (none in 26 h, measured 2026-11-04). A failure it drops leaves no trace, so `push_undecryptable` counts only the failures it rethrows, including its two new messages for a header with no `dh=` or `salt=` value. A rate of 0 therefore does not clear the push path; the fleet-drop, partial-loss and staleness checks judge what actually arrived.
  - **Reading a push-tier page.** On 0.0.147 or later a page is a new cause, and the engine log names it. `crypto-key header is missing dh parameter` and `encryption header is missing salt parameter` mean FCM sent that header without the value the receiver needs, so the push format has changed again. `ERR_CRYPTO_ECDH_INVALID_PUBLIC_KEY` means the key in the header is malformed, the form of the 2026-10-28 fault. On 0.0.145 and earlier, `Message dropped as it could not be decrypted` also prints: `crypto-key is missing` or `salt is missing` means the push carried no such header (one right after a plugin relaunch is a control message at connect and harmless), and `Unsupported state or unable to authenticate data` means the message would not authenticate with the plugin's keys.
  - **Scrypted installs plugin updates on its own.** 0.0.147 landed about 6 h after it was published, so the log wording these monitors match can change without a deploy. After a plugin update, compare the receiver's error messages with `PUSH_DECRYPT` in `cam_flap.py`. A local edit of the extracted bundle does not survive one: the update replaces the plugin's zip and extracts it again.
  - **Measured 2026-10-28:** the fleet went silent for 3.8 h (no motion onset from 16:21 to 20:11 local, against 38–89 in that window on each of the nine previous evenings) while the rate rose to 16/h. Motion returned about 2 min after a locally patched plugin relaunched, and there was no key failure in the following 45 minutes.
- **Fix**: reload the camera-source plugin (rebuilds the subscription). If a fresh motion event still doesn't appear in the engine's own log, restart the engine outright — then prove recovery with a real end-to-end event, not with sensor timestamps (an HA restart refreshes `last_changed` on retained sensors, which looks deceptively like activity).

---

## 4. Snapshot freshness (Ring Snapshot Capture)

Enable **Snapshot Capture** in the Ring app (e.g. a 15‑second interval) on wired cameras. The *effective* refresh cadence is plan-dependent: measured ~15 s under a standard plan and ~11 s under a 24/7-recording plan with the identical frame-hash method — re-measure after any plan change rather than assuming. Ring then stores a fresh periodic snapshot that Scrypted serves quickly from cache, so dashboard tiles stay current and the webhook `takePicture` returns in ~0.1–0.5 s instead of forcing a slow live capture.

You can tell it's working by sampling a camera's snapshot hash over time: a camera on Snapshot Capture serves a **fresh cached frame on a periodic beat** (and returns fast), whereas a camera doing on‑demand live captures is slow and its image changes on every call. Enabling Snapshot Capture fleet‑wide also tends to *smooth out* the occasional slow‑capture stalls, because there's always a warm cached frame to serve.

---

## 5. Self-probing health watchdog

**Do not trust `/api/camera_proxy`** for health — it returns HTTP 200 with a **stale cached JPEG** when the upstream camera is dead, so it cannot detect failure. Probe the **honest** source: the Scrypted webhook snapshot endpoint on the insecure port.

A small `command_line` sensor runs a script that fetches every camera's `http://127.0.0.1:11080/endpoint/@scrypted/webhook/public/<cid>/<token>/takePicture` concurrently and classifies each:

- **down** — non‑200 / tiny body for **N consecutive** probes (tolerate a single transient miss).
- **frozen** — the **byte‑identical** JPEG returned for several consecutive probes (a healthy camera usually returns a *distinct* frame each probe and repeats one only now and then, but a run of identical hashes means a **stale snapshot**, not proof of a wedged camera: on a snapshot timeout the webhook serves Scrypted's cached last-good JPEG as a full-size HTTP 200, so only the hash betrays it, and the tier is bursty, rotates across cameras and falls hardest on the busiest ones - a snapshot-pipeline signal, not a per-camera hardware verdict). A probe over the slow threshold that returns a *different* frame while a streak is running (a timeout served from a cache that changed since the last probe) continues the streak instead of restarting it (a carry): at most twice per streak, never on two changes in a row, and not once the camera has been reported down since its last good frame; a stale camera's new frame that CONFIRMED EXIT holds back (below) spends one of the two, unless an earlier frame is served while it is still held back, and is skipped by the rule on two changes in a row. A frame byte‑identical to an *earlier* one of the camera's last eight distinct frames also continues the streak, because a cache can serve two or more images by turns (RING REPEAT); `stale_count`, and so the fleet tier, still counts only frames identical to their previous probe. This catches a camera that returns a stale‑but‑valid 200 — the failure a proxy‑based check is blind to.
- **fleet‑stale** — at least `FLEET_STALE_MIN` = 5 cameras (a majority of nine) answering with a valid frame byte‑identical to their previous probe in the same cycle. It is the *fastest* page tier (~5 min sustained), and the hold, not the reading, is what makes it trustworthy. A single‑cycle reading is common: on the reference fleet there were 9 in 9.6 days (2026-11-21 → 2026-12-01), about one a day, none lasting more than one probe, in two signatures. **A** (4 readings): all 9 frames identical at 10.08–10.17 s, Scrypted's 10 s snapshot timeout serving its cache; two coincided with drops of the Home Assistant host's Ethernet link. **B** (5 readings): 5–8 of 9 frames identical but answered in under 1 s, so a healthy camera does not re‑frame on every probe. The summary names the signature: `snapshot timeouts, served cache` when the median latency of the identical‑frame probes is 9 s or more, otherwise `fast identical frames`, with the median. None of the 9 reached the 5‑min hold; shortening the hold, or paging on `cameras_problem`, would page about daily. Two validity caveats: it only holds at the production probe cadence (probes seconds apart legitimately read identical cloud‑cached frames), and the camera cloud's snapshot‑capture interval must stay well below the probe interval.
- **slow** — `takePicture` latency above a threshold for a couple of consecutive probes. Like **frozen**, it is left only after two consecutive probes at or under the threshold (CONFIRMED EXIT, below).

It emits one JSON object; the `command_line` sensor exposes `healthy` (0–N, or -1 when the script fails, with every count zeroed) plus `down_count` / `frozen_count` / `slow_count` and a `detail` map. A `template` `binary_sensor` trips on any of the counts (and on `fleet_stale` / `fleet_miss`). At -1 it goes unavailable instead, and the `camera_health_monitor_down` dead-man pages once that has held for 30 min.

**Tuning that matters (learned the hard way):**
- The probe fires all cameras **concurrently**, so a healthy camera can transiently spike to several seconds from contention — set the "slow" threshold *above* that contention band (near the request timeout), or it false‑flags healthy cameras.
- **Separate what pages from what's merely visible.** A camera actually *down* should alert fast (minutes). *slow/frozen* blips are usually transient stream jitter that self‑recovers in a few‑to‑tens of minutes — alert on those only if **sustained** past that window, or you'll page several times a night on nothing. Concretely, the shipped `camera_health_alert` pages on four tiers: two fleet tiers held 5 min each, `fleet_stale` (above) and `fleet_miss` (at least `FLEET_MISS_MIN` = 5 cameras failing the same probe cycle, reported before the `DOWN_AFTER` tolerance), and two per-camera triggers — `down_count>0` for ~8 min, and `(frozen_count>0 or slow_count>0)` for ~30 min. A tier already true when the automation's triggers arm cannot fire them while it lasts, and after a host reboot `fleet_miss` always is, because the engine add-on starts only once Core is running; the shipped alert therefore records the true tiers on the Home Assistant start trigger and pages if one is still true after 8 min (30 min when `degraded` is among them). Recovery should silently dismiss, not post a "recovered" message per blip.
- **A failed probe is not a recovery.** A camera already stale or slow stays in that tier through its first miss (HELD ON A MISS in `cam_health.py`). Otherwise one HTTP 500, which a Scrypted plugin updating itself produces, empties `frozen_count` for a poll, re-arms the 30-min trigger and pages the standing fault again. The hold applies only on the run after the previous one, within `HOLD_GAP_S` = 200 s and on the same host boot (the kernel's boot id, since a fast reboot can be shorter than the gap): after a reboot the start-up check pages a standing fault, and a held tier there would page it a second time. `fleet_stale` is not held; it reads one cycle by design.
- **A changed frame is not a recovery either.** Once Scrypted's cached picture of a camera is older than its expiry, a failed snapshot comes back as a composed error JPEG that names the failure: "Snapshot Timed Out" after the 10 s timeout, or "Snapshot Failed" within a few seconds (1.7–3.2 s in the six episodes) when the request lands as a live‑stream session to the camera ends. A fast body that differs from the last one scored an offline camera healthy, the next probe (the "Timed Out" image again, changed and slow, but only the first slow one) scored it healthy too, and each of those 4‑min spells re‑armed the 30‑min trigger: the standing fault paged six times in 27 h. A camera already stale or slow therefore leaves its tier only after `EXIT_FAST_PROBES` = 2 consecutive probes at or under the slow threshold that would each have scored it healthy (CONFIRMED EXIT in `cam_health.py`); until then it is reported in the tier it held, and a stale camera's changed frame keeps the streak's hash, count and carry fields, so the cached frame that follows still continues the streak (a slow camera's changed frame starts its own streak, as without the hold: a kept slow streak's spent carries could refuse a stall that follows and miss its page). Each new frame held back from a stale camera spends one of the two changes the carry rules above allow a streak (an earlier frame served while changes are still held back shows they were an interruption and refunds every one of them), so holds and carries together cannot keep a camera that shows a new frame at least every five probes, with no failed probe and no repeat of an older frame, frozen for 30 min: an exhaustive search of what such a camera can serve found it frozen for at most 11 probes (22 min): ten on carries, as before, plus the exit's one extra probe. A changed frame on a slow probe that the carry rules refuse is new content and ends a freeze, as before; a camera slow as well reads OK on it if a fast probe has reset its slow count. The two changes are per streak, as before, but a streak can now last longer than its frames alone would make it (a hold keeps it through a changed frame, and RING REPEAT continues it over an older frame), so they can run out sooner: a slow change that used to carry is then refused and starts a new streak, so a camera that stalls on it freezes later, a stall that used to page can go unpaged, and a long one can be paged twice. A fast repeat of the held probe's own frame (a recovering camera may serve its newest frame twice) spends nothing: it counts toward the exit, and its count is kept, so a camera that goes on serving it freezes on the same probe as it would have without the hold, barring such a refusal. A slow one is judged against the streak's hash like any slow change: a carry if the rules above accept it, so a frame held back and then carried spends two. `stale_count` compares each frame with the previous probe's own frame. The cost: a real recovery reads OK one probe (2 min) later, so a degraded spell of 14 polls (28 min) can now page. A failed probe during the recovery restarts the count, so one of 12 polls (24 min) can; a slow one can carry a new frame into the freeze, which that frame served again quickly keeps frozen, so one of 8 polls (16 min) can (the shortest spells in a search of every recovery of up to 8 probes with at most one slow or failed probe). The all‑clear's 35‑min hold is unaffected. The exit is stricter than the entry on purpose: a slow camera whose probes alternate over and under the threshold, or a stale one whose good probes alternate with misses, stays in its tier. Failed probes are outside the bound above: one while a camera is held is held too and restarts the count, so two after a carried spell can keep a camera that is producing new frames frozen for the 30‑min hold. Not covered: a new picture served fast and repeatedly (as after the camera's entry is reloaded in Home Assistant) cannot be told from a recovered camera until it repeats five times, so it exits on its second probe and freezes again later, as before; holding it longer would latch a camera whose picture changes less often than every five probes, with no all‑clear. The gates of the miss hold apply (the run after the previous one, same boot; after a miss, only a held miss counts), and a camera reported down since its last good probe is not held, since it has left the degraded tier already. RING REPEAT alone would have stopped every repeat after the first, since the "Failed" image repeated byte for byte; CONFIRMED EXIT stops the first.

**Early‑warning for a systemic motion failure:** a companion automation flags **zero motion across *all* cameras**, checked hourly, 24/7, against a flat bar (9 h on this fleet). One quiet camera is normal; a silent fleet means the motion pipeline (Ring → Scrypted → MQTT → HA) is down. Fit the bar by simulating the checks the automation actually makes — not from gap *durations*, which is not what an hourly sampler ever sees — and avoid a day/night split: it classifies a gap by its start hour while the automation picks a bar at check time, so the two disagree whenever a gap crosses the boundary.

---

## 6. Diagnosing prebuffer flapping (stream-layer churn the watchdog can't see)

A prebuffered camera can silently **flap** — its rebroadcast session keeps dying and restarting (`timeout waiting for data, killing parser session rtsp` → `restarting prebuffer session in 5 seconds`, or `rtsp read loop exited`) — while the §5 watchdog reports it **healthy the whole time**. That's not a watchdog bug; it's a sampling gap. Each restart self‑heals in ~5 s, and the watchdog snapshot‑probes on a ~120 s beat, so the chance any given probe lands inside a restart is small (≈ restart_seconds ÷ probe_interval). A camera restarting its stream **dozens of times an hour** can still pass every snapshot probe, because between restarts `takePicture` returns a valid frame. The probe layer answers *"can I get a still right now?"* — it does **not** answer *"is the live stream stable?"*

**Measure the real rate at the stream layer — count restarts in the Scrypted log.** For each camera, count lines matching `\[<Camera>\].*restarting prebuffer` over a known window; that's the honest flap rate. Two traps make this deceptively hard:

- **Measure the window from real timestamps; fall back to the probe clock only if you must.** The supervisor log API's `?verbose=true` form prefixes each line with a real timestamp, so take the span from the first and last of those (what `cam_flap.py` does). On a non-verbose log the `takePicture` lines can serve as a clock, but the rate must include **every** prober: `window_minutes ≈ takePicture_count ÷ (camera_count × PROBERS ÷ probe_interval_minutes)`. With nine cameras and one prober every 120 s that is 4.5 `takePicture` per minute, and 9 while the visual monitor fetches for itself with `cam_health.py` still probing (§9.2); other snapshot clients such as dashboards inflate the count further, which is why the timestamp span is the reliable measure.
- **The supervisor add‑on‑log API returns the *oldest* retained entries by default, not the newest.** Fetching `GET /api/hassio/addons/<slug>/logs` with header `Range: entries=:0:N` returns a **head slice** (the oldest N lines) that does *not* follow new lines — it stays put between calls and jumps forward only when the journal discards a whole file of its oldest entries, so you can be analyzing hours‑old data while believing it's live. Confirm by fetching twice a couple of minutes apart: if the response is byte‑identical, you're on the head slice. Use **`Range: entries=:-N:N`** (negative skip) to get the genuine live tail. This single trap can completely invert a conclusion — always verify your window is actually recent.

**Root cause is usually below Scrypted.** Ring cameras stream *through Ring's cloud relay*, so `timeout waiting for data` means that relayed feed starved — which points at (a) the camera's own **Wi‑Fi uplink** (weak 2.4 GHz, RF interference — a garage with a door opener / EV charger / metal shelving is a classic dead zone), (b) the camera **needlessly roaming** between mesh APs (Wi‑Fi "client steering" / band steering bouncing a *stationary* camera), or (c) Ring‑side relay flakiness. It is **not** something Scrypted config fixes.

**How to tell which, and what to do:**
- Change **one** network variable at a time and re‑measure the per‑camera rate before/after — the log often retains enough history to compare a pre‑change window against a post‑change one directly. Watch for a per‑camera *split* in the response: one camera improving while another doesn't under the same change narrows the diagnosis (roamer vs weak‑link). But hold any "this setting fixed it" conclusion until it survives several days across varying conditions — a single before/after window, especially one that includes a reboot, over‑credits the change.
- For a camera a network change **doesn't** help, check its actual **signal strength / AP association** (mesh app + the Ring app's Wi‑Fi reading). Strong signal ⇒ the cause is upstream (Ring relay), so stop changing the network.
- **Scrypted‑side mitigations for a stubborn flapper** (accept them only after the network is ruled out): point that camera's prebuffer at a **lower‑bitrate substream** (less data to starve), or **disable prebuffer on just that one camera** — you lose its instant live view (~3 s on‑demand) but stop the churn. The real cost of the churn isn't the ~5 s live‑view blips; it's that a motion event landing on a restart can **truncate that camera's HKSV clip** — so fix your *highest‑value* camera (the doorbell) before a low‑value one. (The prebuffer *window length* is not among the levers: current prebuffer‑mixin hardcodes ~10 s with no duration setting.)

**Routine `write EPIPE` dumps are not flapping.** About 200–260 `uncaughtException Error: write EPIPE` dumps a day, and a few `ECONNRESET`, follow `[<Camera>] WebRTC prebuffer session ended` within 5 s: 1,412 of 1,414 in seven days measured here (2026-11-04 to 11-10), about one per ended session. Their stack ends in `rtsp-server.ts` `sendTrack` → `send` → `writeRtpPayload`. In `@scrypted/webrtc` 0.2.90 the WebRTC source's loopback RTSP server stops reading after PLAY and has no `error` listener, so it never sees the prebuffer session's TEARDOWN and keeps writing RTP after that client has closed; the plugin's uncaught-exception handler logs the error and the process keeps running. The session has already ended when it fires, so nothing is lost. It is fixed upstream in [koush/scrypted#2180](https://github.com/koush/scrypted/pull/2180) (commit 41f73f2, 2026-10-16), which no release carries yet (0.2.90, 2026-10-12, is the latest as of 2026-11-10). Do not count these as stream faults.

**Make the flap rate a first‑class sensor.** Rather than re‑running this log analysis by hand, deploy the flap monitor in [`ha/`](../ha/): a command_line sensor (`ha/scripts/cam_flap.py`, 10‑min scan) parses the add‑on log tail, trimmed to at most `WINDOW_MIN` (6 h here) by the log's own `?verbose=true` timestamps, and publishes per‑camera **HKSV recording failures/hr** (recording errors, plus lost clips: clips the hub closed with TIMEOUT that logged no recording error) over up to 6 h — worst camera as the state (graph it and diurnal patterns become visible), the full per‑camera table plus stream faults, undecryptable pushes, probe shortfall and door‑contact coverage as attributes — plus alert/recovery/dead‑man automations. Design points that came out of adversarial review, worth keeping in any re‑implementation:

- **A failure rate cannot see recordings that never start.** Every count above is a failure of a recording the hub asked for, so a hub that stops asking reads 0.0, "no recording errors". `cam_flap.py` therefore also matches each motion onset (`onMotionDetected`) with a recording line of the same camera from `REC_BEFORE_S` = 240 s before it to `REC_AFTER_S` = 60 s after, and publishes `not_recording` and `recording_gap` ({`fleet`, `cams`, `waiting`}), which `binary_sensor.camera_not_recording` and `camera_not_recording_alert` read. Three unrecorded motions in a row spanning 30 min flag a camera. The same test on all cameras since any camera last began a recording, with at least two of them, flags a whole-home outage. At least one of them must not be a camera an ended outage left unconfirmed, so two cameras whose unrecorded motions fell in that outage and that stayed dead read as two cameras, not the whole home; a camera with no motion during the outage still counts. Only a `started` line proves the hub alive, since the closing lines of a clip begun before an outage can arrive after it began. The verdict persists in `/config/.cam_flap_norec_state.json`; no motion, a failed poll or a silent log leaves it as it was. On the reference fleet one onset in 9,620 went unrecorded over 39 days, and a replay flags the whole-home outage of 2026-12-08 45-50 min after the last clip at a 10-min poll.
- **Bound the rate window by TIME, not by line count.** The same 60k‑line tail spanned anywhere from about 85 to 727 minutes here, so identical error counts published rates differing ~8.6×. Clip to a fixed `WINDOW_MIN` before counting. Clipping only caps the span: at the evening peak 60k lines reach back about 85 minutes, and fetching 6 h there would take about 250,000 lines every poll. So `cam_flap.py` also keeps the window's recording failures (recording errors and lost clips) in `/config/.cam_flap_rec_state.json`, with the last 14 min of recording lines: a short slice that starts in the record's last 14 min (after missed polls) reads those lines first, so a clip already open at its head is judged from its start; a longer slice keeps the record's verdicts for the clips closed in its first 10 min. Each poll overwrites the part its slice covers, so a failure counts once, and `window_min` is the span the record has observed: 360 once full. After a hole in the polls, or when there is no usable state file (a first run, a missing or unreadable file, or one without lost‑clip verdicts, written by a `cam_flap.py` older than 2026-12-06), the record restarts at the current slice, so `window_min` equals the slice span and grows back to 360 as later polls extend the record. The rate falls off over up to 6 h after a burst. The push tier stays on the slice, where it reacts faster.
- **No timestamps ⇒ no rate.** If the tail carries no verbose timestamps, or the measured span is under `MIN_SPAN_MIN`, fail to an explicit error state rather than publishing anything.
- **Per‑camera thresholds.** One known‑chronic camera shouldn't force fleet‑wide desensitization; give it its own raised threshold and keep the default tight for the healthy ones.
- **A dead‑man automation for the monitor itself.** Every error path above lands in a visible "monitor down" page after an hour — an advisory that dies silently is worse than none, because it converts "unmonitored" into "assumed healthy."
- **A log‑parsing monitor dies silently when the log stops saying that.** A counter keyed to one log string reads zero forever once the underlying behaviour changes — and zero is indistinguishable from healthy. That happened here: a prebuffer‑restart counter kept reporting "no faults" for nine days after prebuffer was disabled fleet‑wide made its string impossible. Pin any log‑derived metric to a string you have *just* confirmed still occurs, re‑confirm it whenever you change the thing it watches, and prefer counting the **harm** (a failed recording) over a particular **mechanism** (a restart) — mechanisms get configured away.
- **Measure the window, don't infer it.** The supervisor log API's `?verbose=true` form prefixes real timestamps; deriving the span from those removes a whole class of error. Inferring it from probe cadence ran ~11% long here, because the dashboard's own snapshot pulls inflated the count the clock was based on.
- **Per‑camera asymmetry is usually the whole story — but compare against *expected*, not the fleet median.** One camera behaving unlike the other eight is the signal worth chasing. A median is skewed by unevenly distributed dashboard traffic, which can make a perfectly‑probed camera look starved; comparing each camera against the count you *expect* from the probe interval avoids that false positive.


---

## 7. Doorbell announcements

With the doorbell press restored as a `binary_sensor` (§3), announce it. Trigger on the doorbell sensor → `on`, then speak on your media players. Two robustness notes:

- **Route the announcement so one speaker can't silence the rest.** Put a primary/priority speaker on its **own** action branch in `parallel:` with the group, each `continue_on_error: true`, so a failure of one path doesn't abort the others — and they play simultaneously (no stagger, no double‑announce).
- **Always fire a notification too**, so even if audio fails the doorbell is never fully silent.

Example shape:

```yaml
trigger:
  - platform: state
    entity_id: binary_sensor.<doorbell>_doorbell
    to: "on"
action:
  - parallel:
      - continue_on_error: true          # the group
        service: media_player.play_media
        target: { entity_id: [ <speaker_a>, <speaker_b>, ... ] }
        data: { media_content_id: "media-source://tts/<tts_engine>?message=Someone is at the front door.", media_content_type: music, announce: true }
      - continue_on_error: true          # a priority speaker, isolated
        service: tts.speak
        target: { entity_id: <tts_engine> }
        data: { media_player_entity_id: <priority_speaker>, message: "Someone is at the front door." }
  - service: persistent_notification.create
    data: { notification_id: doorbell, title: "🔔 Front door", message: "Doorbell pressed." }
```

> If your speakers are all fronted by one integration (e.g. a media server), a full outage of that integration silences audio everywhere — the notification is your floor. For true audio resilience, keep one speaker on an independent integration.

---

## 8. Backups & housekeeping

- HA auto‑creates a backup before every core/add‑on update. With a **time‑based** retention (`days`) these accumulate without bound against an event‑driven trigger. Switch to **count‑based** retention (`copies: N`) so it self‑trims:
  ```
  WS: {"type":"backup/config/update","retention":{"copies":20,"days":null}}
  ```
  Automatic retention prunes only *automatic* backups; a **manual** full backup is exempt, so keep one manual full backup as a stable restore point.
- Trigger a full backup with `POST /backups/new/full`. Note the supervisor API returns an empty `unknown_error` on this call when it exceeds the proxy timeout — the backup keeps running; poll `/jobs/info` (`backup_manager_full_backup`) and `/backups` for completion rather than trusting the immediate response.
- **When the host's LAN address changes.** Links that use loopback (the MQTT broker in §3, the probes in §5, the Generic Camera URLs) need nothing. The exception is Scrypted's own **Server Addresses** setting (Scrypted Core), which must name the wired LAN address: re‑pin it after the change. A stale pin is skipped with an `invalid local address` warning in the engine log, leaving Scrypted no local address to hand its clients.

---

## 9. Performance, load, and resource cost

Five `command_line` sensors run the monitoring stack on four poll intervals (120 s, 600 s, 1800 s and 3600 s): the four camera monitors and the hourly engine-log archive (`cam_logarchive.py`). One of them, `cam_health.py`, probes the nine snapshot endpoints every 120 s; `cam_vision.py`, on the same interval, analyses the frames that probe leaves in `/dev/shm/cam_snap/` and requests its own only while those are missing or stale. On the reference host every script finishes well inside its `command_timeout` (§9.3). This section writes the load down so that it is *known*. A change that doubles it then becomes visible, and the constants that depend on it, `PROBERS` above all, have a stated reason.

Figures are labelled as follows:
- **(derived)**: arithmetic from the shipped constants, or from measured figures quoted beside it.
- **(measured on the reference fleet, `<date>`)**: taken on the nine-camera reference installation (Raspberry Pi 5, 8 GB, Home Assistant 2026.9.2, recorder schema 53). "Reference host" means that machine. Unless stated otherwise, host timings were taken in its SSH add-on container, whose Python (3.14.7) is not the interpreter the sensors run under.
- **(measured on a laptop, `<date>`)**: a development machine (Apple M5, CPython 3.14) running the shipped code against copies of reference-fleet data.
- **(measure on your box)**: depends on hardware, snapshot size or recorder contents. A command is given where one is safe to run.

### 9.1 Poll rate and process churn

| Sensor | `scan_interval` | `command_timeout` | Polls/day (derived) | What one completed run does |
|---|---|---|---|---|
| `sensor.camera_engine_log_archive` | 3600 s | 600 s | 24 | Fetches the engine-log journal entries after its stored cursor from the Supervisor (`HTTP_TIMEOUT_S = 60` per socket operation) and stops at the 60 s work budget (`RUN_BUDGET_S`); collapses and redacts them, appends one gzip member per touched UTC day under `/config/cam_engine.log.d/`, applies retention, then atomically rewrites its `state.json`. Defers without fetching while Home Assistant is under 5 min old, unless the archive is over 24 h behind; it then runs with a 20 s budget (`STARTUP_BUDGET_S`) instead |
| `sensor.camera_flap_rate` | 600 s | 90 s | 144 | Fetches the last 60,000 lines of the engine add-on log from the Supervisor (`timeout=45`), parses them, judges door trips, then atomically rewrites `/config/.cam_flap_door_state.json` (a rolling 7-day trip record), `/config/.cam_flap_rec_state.json` (the recording errors and lost clips of the 6 h window, and the last 14 min of recording lines), `/config/.cam_flap_flapping_state.json` (when each flapping camera, and the current flapping episode, started) and `/config/.cam_flap_norec_state.json` (the runs of unrecorded motions and any open recording outage) |
| `sensor.camera_health` | 120 s | 30 s | 720 | 9 concurrent `takePicture` fetches (`max_workers=9`) and a SHA-256 of each body; each good frame (HTTP 200, at least `MIN_BYTES`) is written to `/dev/shm/cam_snap/<cam>.jpg` (temporary file, then rename) and, after all nine probes, the `CYCLE` marker; then rewrites `/config/.cam_health_state.json` |
| `sensor.camera_motion_stale` | 1800 s | 60 s | 48 | Up to 13 read-only recorder queries: `sql`, one `ctx_sql` per camera `sql` returned (at most nine), `ev_sql` and `gap_sql` (§9.5), plus the `MAX(last_updated_ts)` open-hole check; then the partial-loss recorder-gap scan (3 more, incremental from a cache; §9.5), then one read of `sun.sun`'s rows for the partial-loss exit's day/night check (1 more; §9.5), then one switch-row query per configured `WITNESS` camera, with a second only if the first fails (none as shipped); the corroboration and partial-loss maths; reads the vision and door state files, then atomically rewrites `/config/.cam_motion_state.json` |
| `sensor.camera_visual_activity` | 120 s | 60 s | 720 | Reads the nine frames `cam_health.py` left in `/dev/shm/cam_snap/` (a run that finds the `CYCLE` marker 90–300 s old first waits up to `SPOOL_WAIT_S` = 32 s for this cycle's; a frame is used once, and only while at most `SPOOL_FRESH_S` = 150 s old). With the marker missing or older than `SPOOL_STALE_S` = 300 s it makes 9 concurrent `takePicture` fetches itself (`max_workers=len(CAMS)`). Then a PIL decode, thumbnail and block-diff of each frame, one at a time in the main loop; then rewrites `/config/.cam_vision_state.json` |

**1,656 script launches per day** (derived: 720 + 720 + 144 + 48 + 24). Each poll runs the configured `python3 /config/scripts/…` command as a new process. There is no long-lived worker, so every run pays interpreter start-up and its imports again. That includes `cam_vision.py`'s `PIL` import, 720 times a day.

The polls/day column is a ceiling, not a guarantee. In current Home Assistant core source (`command_line` sensor, read 2026-09-14), each sensor runs once when it is added at Home Assistant start and then on its interval. A scheduled update is skipped, with a warning, while the same sensor's previous update is still in progress.

**Start-up cost.** Measured on the reference host, 2026-09-14, as best of 10 runs including process creation:
- A bare interpreter start took about 17 ms wall-clock.
- A start that imports `json`, `urllib.request` and `sqlite3` took about 80 ms.

At 1,656 launches that is about 28 s/day of bare start-up. If every launch paid the import figure, it would be about 2.2 min/day, not counting PIL (derived). The SSH add-on's interpreter has no PIL, and import cost depends on the interpreter and its bytecode cache. Measure from a shell where `python3` is the interpreter the sensors use (measure on your box):

```sh
python3 -m timeit -n 1 -r 20 -s "import subprocess" \
  "subprocess.run(['python3', '-c', 'import json, urllib.request, sqlite3, PIL.Image'])"
```

**State-file writes.** Every completed run of each camera monitor rewrites its state file. The engine-log archive rewrites its `state.json` on every completed run that gets past the startup deferral and the run lock; a `deferred` run (Home Assistant under 5 min old) and a `busy` run (a previous run still holds the lock) leave it untouched, and so does an `error` run that fails before its first `state.json` write. On the reference fleet, 2026-09-14, `.cam_vision_state.json` measured 43,965 bytes and `.cam_health_state.json` measured 1,160 bytes; since 2026-12-16 it also keeps each camera's last eight frame digests (RING REPEAT), about 6.3 KB with every ring full and less than 1.5 KB more with every tier and carry key written for all nine cameras (computed in a test harness). At 720 rewrites a day each, that is about 32 MB/day and 4.5 MB/day written (derived). `.cam_flap_door_state.json` is rewritten on every flap poll that gets past the log fetch and the timestamp checks, whether or not a new trip was judged. `.cam_flap_rec_state.json`, `.cam_flap_flapping_state.json` and `.cam_flap_norec_state.json` are rewritten on the same polls. All four sizes are covered in §9.6.

### 9.2 Snapshot probe load and the shared frames

**`cam_health.py` is the only scheduled prober of the nine webhook `takePicture` URLs (120 s interval).** It writes each good frame to `/dev/shm/cam_snap/<cam>.jpg` (a temporary file, then a rename, so the file's modification time is the fetch time) and, once all nine probes are done, a `CYCLE` marker. `cam_vision.py` runs on the same 120 s interval and decodes those frames instead of downloading its own. A frame is used once (the frame whose modification time equals the camera's stored `spool_t` is the one already used: equality, not order, so a backward clock step cannot make new frames look old) and only while it is at most `SPOOL_FRESH_S` (150 s) old; otherwise that camera has no sample that cycle, as after a failed fetch. A run that finds the marker 90–300 s old waits up to `SPOOL_WAIT_S` (32 s) for this cycle's. A marker that is missing or older than `SPOOL_STALE_S` (300 s) means `cam_health.py` is not running or cannot write to `/dev/shm/cam_snap/`: `cam_vision.py` then fetches the same URLs itself and says so in its `summary`. `/dev/shm` is tmpfs, so the frames cost no disk writes; it is emptied when Home Assistant restarts.

The two dead-men (`camera_health_monitor_down`, `camera_vision_monitor_down`) stay independent: a `cam_health.py` that stops costs `cam_vision.py` at most the cycles until the marker passes `SPOOL_STALE_S`, well inside its 15-minute blind bar, and a `cam_vision.py` that stops changes nothing for `cam_health.py`. Until the frames were shared, both scripts downloaded every JPEG in full on the same 120 s interval; the measurements below date from then (`PROBERS = 2`).

**Load** (derived):
- Per camera: `PROBERS × 60 ÷ scan_interval` = 1 × 60 ÷ 120 = **0.5 request/min**, which is 30/h or 720/day.
- Fleet of nine: **4.5 requests/min = 270/h = 6,480/day**, half the 540/h the two probers generated. While `cam_vision.py` fetches for itself, the rate stays at 270/h if `cam_health.py` has stopped, and returns to 540/h if `cam_health.py` is still probing but cannot write its frames.

**Measurements from the two-prober period** (`PROBERS = 2`, 540/h derived), **which agreed with that derivation:**

- **Code comment.** The comment on `PROBERS` in `ha/scripts/cam_flap.py` records two figures measured 2026-08-30:
  - 34,807 `takePicture` requests in 62.7 h. That is 555/h, 2.06× a single prober and 2.8 % above the derived 540/h.
  - `probe_counts` of 362 against an expected count of 180. The formula gives 180 for a 360-minute window when the prober factor is left out. With `PROBERS = 2` the same window expects 360 (derived).
- **Engine log.** 51.4 h, 2026-09-12 17:54 to 09-14 21:17 UTC (measured on the reference fleet): 29,572 `takePicture` requests, or 575/h. Of those, 533/h arrived in the regular 120 s probe bursts. The rest came in four irregular bursts of 130–1,712 requests outside that cadence, from other snapshot clients such as dashboards (not attributed further).
- **Live attributes.** 2026-09-14 21:37 UTC (measured on the reference fleet): `span_min` 338, and `probe_counts` 338–339 per camera. The expected count is 338 ÷ 2 × 2 = 338, so the shortfall bar at that span is 0.75 × 338 ≈ 254 (derived).

**How the detector uses it** (`main()` in `cam_flap.py`). It computes `expected = span_min ÷ PROBE_INTERVAL_MIN × PROBERS`. A camera goes into `probe_shortfall` when its count is below `PROBE_SHORTFALL` (0.75) × `expected`, and only when `expected` ≥ 10. `expected` is internal and is not published as an attribute.

Consequences:

- **`PROBERS` is load-bearing.**
  - **At the shipped `PROBERS = 1`:** the bar is 75 % of `cam_health.py`'s own probes. `cam_vision.py` makes no requests while the shared frames are fresh, so its death leaves the counts unchanged (`camera_vision_monitor_down` and `camera_monitor_stalled` cover it), and its fallback fetches can only add probes. A `cam_health.py` that stops is replaced by those fallback fetches within a few cycles, so it does not show here either; `camera_health_monitor_down` covers it.
  - **If set to 2 while one sensor probes:** the expected count doubles, every camera sits at about 50 % of it, below the 75 % bar, and all nine stay in `probe_shortfall`.
  - **If set to 1 while two sensors probe** (a prober added later): the bar drops to 0.75 × half the real rate, about 37 % of it (derived). A camera would have to lose about 63 % of its probes to be flagged, instead of 25 %.
  - **Not a paging path:** `probe_shortfall` has no automation of its own and shows up only in the sensor's attributes and `summary`. A stopped prober is paged by that monitor's own dead-man.
- **Manual log-window arithmetic needs the same factor.** When `takePicture` lines are used as a clock, as in §6: `window_minutes ≈ takePicture_count ÷ (camera_count × PROBERS ÷ probe_interval_minutes)`. On this fleet that is 4.5 per minute as shipped. It was 9 per minute before the frames were shared, and is again while `cam_vision.py` fetches for itself with `cam_health.py` still probing. Non-probe snapshot traffic inflates the count further (575/h against 540/h in the 51.4 h log above), so a window measured from the verbose timestamps is more reliable.
- **The two 120 s sensors run in phase, including after every restart.** The shipped configuration does not offset them, and on the reference fleet they fired together while both probed:
  - **Recorder, 14 days to 2026-09-14.** Ten Home Assistant restart periods fell in that span; the two shorter than 7 minutes were too short to measure. In the other eight, `sensor.camera_visual_activity`'s `last_updated` trailed `sensor.camera_health`'s by a median of 0.06 s (90th percentile ≤ 0.3 s). This held even though the absolute position within the 120 s cycle changed at each restart (measured on the reference fleet).
  - **Engine log above.** 1,516 of 1,527 probe bursts were exactly 18 requests, two per camera, with a median spread of 0.19 s and a 120 s period. After the one Home Assistant restart inside that log, 874 of 874 bursts were (measured on the reference fleet).

  So while both probed, the engine got **18** near-simultaneous `takePicture` requests every cycle; with the shared frames it gets 9 (18 again while `cam_vision.py` fetches for itself with `cam_health.py` still probing). It is not a chance alignment, and restarting Home Assistant does not change it. What causes the alignment was not established. `cam_vision.py` now uses it: it analyses the frames `cam_health.py` has just fetched, and a run that finds the `CYCLE` marker 90–300 s old waits up to `SPOOL_WAIT_S` (32 s) for this cycle's.
- **The slow tier was calibrated before the second prober existed.** `SLOW_SECS = 9.0`, `SLOW_AFTER = 2` and the 4–7 s concurrent-probe contention band quoted in `cam_health.py` date from the initial release (2026-07-22). `cam_vision.py` was added on 2026-08-11 and probed alongside it until the frames were shared, so the measurements below were taken under 18-way concurrency; as shipped the burst is back to the 9-way concurrency the band describes, except while `cam_vision.py` fetches for itself with `cam_health.py` still probing. Measured under those conditions, over 7 days to 2026-09-14 on the reference fleet (`detail` then recorded a latency only at ≥ 1 s; since 2026-12-16 an entry held by CONFIRMED EXIT always carries one):
  - 80 of 1,577 recorded `sensor.camera_health` updates had at least one camera at ≥ 1 s, 207 camera-samples in all.
  - The median of those samples was 1.8 s. 6 fell between 4 and 7 s, and 31 were between 9 and 10.2 s.
  - 17 updates carried `slow_count` > 0.

  Nobody has measured whether offsetting the two schedules would shorten that tail.
- **Checking phase on your own box.** Compare the two sensors' `last_updated` modulo 120 s. The `takePicture` bursts in the add-on's verbose log no longer show phase: as shipped each cycle is one burst of 9 for nine cameras, and 18 per burst (in phase) or a second burst of 9 (offset) means `cam_vision.py` is fetching for itself, which its `summary` also states. `last_updated` marks when a run finished and moves only when the payload changes, so use a moment when both have updated recently.

### 9.3 Per-script runtime, and what dominates each

All timeouts below come from the shipped scripts and packages. Host figures were measured on the reference host on 2026-09-14 (SSH add-on container, Python 3.14.7, SQLite 3.53.4). Neither `cam_flap.py` nor `cam_motion.py` was run on the host, because both write state files; their parts were measured separately. Laptop figures are from an Apple M5 with Python 3.14.5.

**None of the four camera monitors has a wall-clock ceiling of its own.** (The engine-log archive, `cam_logarchive.py`, does: a 60 s work budget checked between journal entries, with `command_timeout` 600 s; see its section in `ha/README.md`.)
- Three of them rely on `urllib` socket timeouts. Python applies those to each blocking socket operation (the connect, each read), not to the whole request. A peer that never answers is cut off at the timeout. A peer that answers slowly but steadily is not.
- The fourth, `cam_motion.py`'s `QUERY_TIMEOUT_S`, is a SQLite lock wait and does not limit how long a statement runs.

So the headroom ratios below cover the common failure, a peer that does not answer at all. They are not a guarantee.

| Script | `command_timeout` | Own timeout (code) | What dominates a run | Headroom |
|---|---|---|---|---|
| `cam_health.py` | 30 s | `TIMEOUT = 15` per socket operation; 9 fetches in parallel (`max_workers=9`) | The nine webhook fetches. In one healthy sample every camera answered in under 1 s: all nine `detail` entries read `ok`, which the script prints only below 1 s (measured on the reference fleet, 2026-09-14). | **2.0×** against a fetch that never answers (derived: 30 ÷ 15) |
| `cam_vision.py` | 60 s | `SPOOL_WAIT_S = 32` for the shared-frame marker; `TIMEOUT = 12` per socket operation on its own fetches, in parallel (`max_workers=len(CAMS)`), made only while the shared frames are missing or stale | First reading the nine shared frames, after waiting up to 32 s for this cycle's `CYCLE` marker when it finds the last one 90–300 s old, or else the fetches; then nine PIL decodes run **one after another** in the main loop. After that come `block_diffs` (3.0 ms for all nine) and the state-file rewrite (0.8 ms JSON round-trip of the ~44 KB state), both measured on the reference host. | 1.25× before decode and the PIL import in the worst case, a 32 s marker wait that ends in its own fetches (derived: 55 ÷ (32 + 12), against `DISCARD_AFTER_S`; 1.4× against `command_timeout`); 4.6× for the fetches alone (derived: 55 ÷ 12). Decode time not measured (measure on your box). |
| `cam_flap.py` | 90 s | `timeout=10` per socket operation on up to two Supervisor info requests made before the fetch (`/supervisor/info`, then `/host/info` only on 2026.10.3 or later; both skipped when `CAMFLAP_STAMP_ZONE` is set), then `timeout=45` per socket operation on the log fetch | The fetch: 8.41–8.45 s for 60,000 lines (5.6 MB) across four samples. Everything after it takes about 0.14 s. Both measured on the reference host. The 0.14 s excludes the door-record rewrite, which was not run there (~2 ms on a laptop). | **1.6×** against a Supervisor that never answers (derived: 90 ÷ (10 + 45); a timed-out `/supervisor/info` skips `/host/info`); ~10× against the measured run (derived: 90 ÷ ~8.7 s, measured 2026-09-14) |
| `cam_motion.py` | 60 s | `QUERY_TIMEOUT_S = 20`, passed to `sqlite3.connect(timeout=…)`. This is a lock wait, not a limit on statement time. | The recorder statements (§9.5). `sql`, `ev_sql` and `gap_sql` took 0.125–0.127 s together on 2026-09-14, before `ctx_sql` existed; the largest then was the all-entity 24 h gap query, 0.092–0.099 s. On 2026-12-01 `sql`, the nine `ctx_sql` runs and `ev_sql` took 0.168 s together, most of it `ev_sql` (0.129 s), which now returns motion rows in every state; `gap_sql` was not re-timed (measured on the reference fleet, 2026-12-01). The partial-loss recorder-gap scan and the `sun.sun` read follow and are in neither figure (§9.5). The co-change loop took about 2 ms, with 1–28 vision-log entries per camera (2026-09-14). The 2026-09-14 figures were measured on the reference host. | No ceiling of its own. About 0.13 s was measured on 2026-09-14, and 0.168 s without `gap_sql` on 2026-12-01, so headroom was ample (derived). See §9.5 for the query plans and §9.8 for the loop's worst case. |

Interpreter start-up is small against every timeout: about 17 ms bare and 80 ms with the standard-library imports (§9.1). `cam_vision.py` also imports PIL, which was not measured (measure on your box).

**What an overrun does.** At `command_timeout`, Home Assistant's `command_line` integration stops waiting, logs `Timeout for command: …`, and gets no output. It does not stop the script, which runs on. The sensor's state becomes `unknown` and its JSON attributes are cleared (Home Assistant `command_line` source, checked 2026-09-14). `cam_vision.py` and `cam_motion.py` lose a poll sooner: a run still going at `DISCARD_AFTER_S` = 55 s when it writes its state file keeps the previous blind-tier record (`cam_vision.py`) or host-down identity, `last_stale` and `last_proven` (`cam_motion.py`), then exits with code 3 without printing, so Home Assistant gets no output from it either. The 55 s is a constant in both scripts, so raising `command_timeout` does not give them more time. A single overrun does not raise a monitor-down page. The monitor-down automations wait 30 min (health, vision) or 60 min (flap, motion) before firing, and the next successful run cancels the wait. An overrun can repeat a fault page that is already standing, because the cleared attributes re-arm the fault triggers: on the next good run the `blind_late` trigger of `camera_vision_monitor_down` (its hold-free blind-tier page, not its 30 min dead-man) pushes "Also not seen: <cameras>" for the cameras in `blind_late`, and `camera_health_alert` and `camera_flap_alert` push again if the fault is still present when the tier's hold has passed. Since 2026-12-01 `camera_motion_dead_alert` does not repeat: the discarded run kept `last_stale` and `last_proven`, so the next good run pushes only a camera that turned stale, or a proof found, since the last published poll ("Motion monitor back after a gap. New: <cameras>." or "Motion monitor back after a gap. New proof: <cameras>."). A reading without a `stale_added` list falls back to "Motion monitor back after a gap - stale: <cameras>" for every camera still stale, and one without a `proven_added` list (the attribute missing from the package's `json_attributes`) repeats a standing proof under "Motion monitor back after a gap."

To time a script where the sensors actually run, use `time python3 /config/scripts/<script>.py > /dev/null`. A manual run is a real poll: it advances the same streak counters and rewrites the same state files as a scheduled run. Time it once, not in a loop. For `cam_motion.py`, use the read-only snippets in §9.5 and §9.8 instead.

Two results worth stating, so that optimisation effort goes to the right place:

- **The log parse is not where `cam_flap.py` spends its time.** Measured on the reference host against a live 60,000-line payload (2026-09-14):
  - `decode().splitlines()`: 14 ms. Since 2026-10-26 the same step also rewrites each line's journal stamp to naive UTC (`stamp_utc`), which is not in the 14 ms.
  - The per-line scan: 125 ms. At that date it ran both name regexes, the probe accounting, and the recording-error, push and five stream-fault substring checks. Since 2026-10-03 the loop also tracks mid-session video stalls on every line, and since 2026-12-06 a second pass over the whole slice picks out the recording lifecycle lines for the lost-clip rule; neither has been re-timed.
  - `judge_doors`: 0.2 ms.

  On a laptop, the full post-fetch path of the deploy copy takes about 37 ms per 60,000-line slice of a redacted engine log (measured: three slices, median of seven runs). That includes about 2 ms for `update_rolling`'s door-record read and atomic rewrite. Against an 8.4 s fetch, the parse is under 2 % of the run (derived). The runtime is the Supervisor producing 60,000 journal lines, and a faster parser would not change that. The `WINDOW_MIN` trim only runs when those lines span more than 360 min. It shortens the scan that follows it: when forced on a laptop, the trimmed run was faster than the untrimmed one (measured).
- **`block_diffs` is not the cost in `cam_vision.py` either.** It does 48 blocks × 30 px = 1,440 inner iterations per camera (derived). That takes 0.67 ms for all nine cameras with the shipped function on a laptop, and 3.0 ms with a line-for-line copy on the reference host (measured). It only runs when a same-mode baseline exists that is no older than `BASELINE_MAX_AGE_S` and the frame bytes differ.

  The cost that has *not* been measured is the PIL path, run one frame at a time for nine frames: `Image.open`, `thumbnail((96, 60))`, then an HSV and an L conversion. `thumbnail()` calls JPEG `draft()` with its default `reducing_gap` of 2.0, which makes a 192×120 request. `draft()` then decodes at 1/2, 1/4 or 1/8 scale, but only when the frame is at least 384×240 (Pillow documentation and source; size derived). Whether that applies depends on your snapshot resolution, so time the decode on your box before changing the resize.

### 9.4 Memory

Each poll is a fresh process, so every figure here is a short-lived per-poll peak, not steady-state usage.

- **`cam_flap.py` has the largest measured peak of the four camera monitors.** (The engine-log archive's own peak resident set, `rss_mb` from `VmHWM`, read 73-83 MB on its first 21 runs on 2026-10-03. Each run decompresses every member of the three newest day files, so the largest member among them sets the peak; those runs had the initial 13.6 MB backfill member among them, and the figure is expected to fall once that file ages out. See `ha/README.md`.)
  - **Peak size.** `raw.decode("utf-8", "replace").splitlines()` briefly holds three things at once: the raw bytes, the decoded string and the 60,000-element list. Since 2026-10-26 each line then passes through `stamp_utc()`, which keeps it as it is only for a naive stamp read as UTC (Supervisor before 2026.10.3, or `CAMFLAP_STAMP_ZONE=utc`). Any other stamp is rewritten into a new string, so a second 60,000-element list of copies is built while the split list and the raw bytes are still alive. `del raw` follows. Before that change, peak Python-heap allocation was **3.51–3.53× the payload** (tracemalloc). A 5.6 MB live payload peaked at 19.8 MB on the reference host (2026-09-14), and 5.5 MB redacted slices gave the same ratio on a laptop. With rewritten stamps, expect about 4× plus `_STAMP_CACHE`, a map of up to 20,000 per-second stamps (derived: raw bytes plus two lists; not re-measured, measure on your box).
  - **After the split.** Once `del raw` runs, the list alone is about 1.5× the payload (8.5 MB). Nothing later in `main()` raised the peak.
  - **RSS and frequency.** Process RSS rose about 20 MB over an import-only baseline (24 → 44 MB, measured on a laptop). This happens 144 times a day.
  - **Why the ratio holds.** The payload is pure ASCII (0 non-ASCII bytes, measured). CPython stores a string at 2 or 4 bytes per character once it contains any character above U+00FF. That includes the U+FFFD that `"replace"` inserts for invalid UTF-8. So a single such character in the log widens the decoded string and adds one to three payload-sized copies to the peak (derived).
  - **The trim.** The `WINDOW_MIN = 360` trim builds a second list of references to the same strings (8 bytes per kept line on a 64-bit build, derived). The first list is released when `lines` is rebound. The trim did not run on 2026-09-14, because the 60,000 lines spanned only 338–348 min (measured on the reference fleet).
  - **The door record is small.** The live payload held 2 door openings and 10 motion lines (measured). On every poll that reaches it, `update_rolling` loads and atomically rewrites `/config/.cam_flap_door_state.json`, which keeps only the last `DOOR_ROLLING_D = 7` days of judged trips (sizes in §9.6).
- **`cam_vision.py` keeps all nine JPEG bodies in `results` for the whole of `main()`.** The list is never released, so the bodies are still in memory while the state file is written.
  - **Compared with `cam_health.py`.** `cam_health.py` hashes each body inside its worker and returns only the digest, so each body is freed when its probe returns. With nine fetches in flight, both scripts can briefly hold nine bodies; the difference is how long they are kept, not how many.
  - **Unmeasured parts.** Snapshot size depends on the camera, and so do the PIL import and the decode buffers (measure on your box).
  - **The state file.** It is loaded and rewritten as a dict: 43,965 bytes on the reference fleet, of which **17,397 bytes (40 %) are the per-camera `frame` key** (measured, 2026-09-14). On 9 of 9 cameras that key held a copy of `frames[mode][0]`, the current mode's baseline. Nothing reads it in normal operation. `cam_motion.py` reads only `probe_ts`, `fresh_ts`, `log` and `merged`. `cam_vision.py`'s legacy migration reads `frame` only when `frames` is empty or missing.
  - **Known open issue in the shipped code.** The duplicate costs about 12.5 MB/day of redundant writes (derived: 17.4 KB × 720).
- **`cam_motion.py`** fetches every motion row of its window (`on`, `off`, `unknown` and `unavailable` since 2026-12-01; `on` rows only before), plus each camera's few `ctx_sql` rows, as (timestamp, name, state) tuples, which `motion_onsets()` reduces to (timestamp, name) onsets. It keeps the onsets of the whole window and a second list of the 30-day corroboration subset. With `partial_loss.py` deployed that window is about 62 days (§9.5). `ev_sql` returned 30,177 rows on 2026-12-01 (measured on the reference fleet); the 30-day `on` subset was about 1,450 rows on 2026-09-14 (measured). The count depends on motion activity and on recorder retention (§9.5). Since 2026-12-06, with `partial_loss.py` deployed, it also fetches `sun.sun`'s rows over the same window (about 17,000, §9.5) and keeps only their state changes. It also loads the ~44 KB vision state, the door record and its own state file, which besides the proof latches now carries the background firing rates, vision-recall outcomes, partial-loss state, the recorder-gap cache and the room-switch visit log (size not re-measured, §9.6).
- **`cam_health.py`** holds up to nine digests per camera (the last frame's and an eight-frame ring) and a state file of about 6.3 KB (computed with nine cameras; 1,160 bytes measured before the ring). Negligible in the process. The latest good frame of each camera stays in `/dev/shm/cam_snap/` between polls, and tmpfs pages are RAM: one snapshot per camera, resident until the next good frame replaces it or Home Assistant restarts (snapshot size depends on the camera; measure on your box).

Measure the log payload yourself, since it is the figure that varies most with how chatty the engine is. Run this from a host shell that can reach Docker: it runs inside the Core container and uses the deployed `cam_flap.py`'s own route to the Supervisor. (An add-on's shell has a different Supervisor identity, and its container has no `/config/scripts/cam_flap.py` unless it maps the folder.) The snippet prints only sizes and timing, because the add-on log can contain credentials; never print its content.

```sh
docker exec -i homeassistant python3 -B - <<'PY'
import os, sys, time
sys.path.insert(0, "/config/scripts")
from cam_flap import ADDON, supervisor_open
t = time.monotonic()
with supervisor_open("/addons/%s/logs?verbose=true" % ADDON, os.environ.get("SUPERVISOR_TOKEN"),
                     headers={"Range": "entries=:-60000:60000"}, timeout=45) as r:
    b = r.read()
t = time.monotonic() - t
n = max(b.count(b"\n"), 1)
print(len(b), "bytes", n, "lines", len(b) // n, "B/line", round(t, 1), "s fetch",
      "->", round(len(b) * 144 / 1e9, 2), "GB/day at 144 fetches")
PY
```

On the reference fleet, 60,000 lines came to 5.62–5.64 MB (93.7–93.9 B/line) and took 8.41–8.45 s to fetch across four samples (measured, 2026-09-14). That works out to about 0.81 GB/day (derived: 5.63 MB × 144) and about 20 min/day of fetch time (derived: 8.4 s × 144). The data never leaves the host, but the Supervisor does real work to produce it every 10 minutes.

`WINDOW_MIN = 360` trims *after* the fetch. According to the in-code note, the 60,000-line span has ranged from about 85 to about 727 min (measured on the reference fleet; the upper figure is undated). At 727 min, about half of each fetch falls before the window (derived: 1 − 360 ÷ 727); only its recording lifecycle lines (the context the window's first clips are judged with) and its motion onsets (for the not-recording test) are still read. On 2026-09-14 the span was 338–348 min, so nothing fell before the window (measured). At the evening peak of 2026-11-06, about 41,500 entries an hour, the span fell to about 85 min, and the recording-failure rate is filled from `.cam_flap_rec_state.json` instead. The request asks for a fixed number of lines (`Range: entries=:-60000:60000`), so it costs the same even when less time is needed. Whether a time-bounded request could replace it has not been evaluated.

### 9.5 The recorder queries

`cam_motion.py` opens the recorder database read-only (`file:/config/home-assistant_v2.db?mode=ro`) once per poll (`scan_interval: 1800`). It runs the `SELECT` statements below on one connection, in that order (`sql`; `ctx_sql` once for each camera `sql` returned, at most nine; `ev_sql`; `gap_sql`), then `SELECT MAX(last_updated_ts) FROM states` (the open-hole check of the fleet motion drop), whether or not `partial_loss.py` is deployed. With `partial_loss.py` deployed, the same connection then runs the partial-loss recorder-gap scan (`scan_host_gaps`: three more statements over the ~62-day lookback, incremental from a cache kept in `/config/.cam_motion_state.json`; a missing or unusable cache costs one full scan, recorded in the code as 5.1 s over 4.0 M rows on the reference host, 2026-10-02). It then reads `sun.sun`'s rows over the same lookback, also only with `partial_loss.py` deployed (the partial-loss exit's day/night input, since 2026-12-06); a failure or an empty result turns that check off and sets `partial_detail.night_error`. Last, whether or not `partial_loss.py` is deployed, it runs one switch-row query per `WITNESS` camera when that map is filled (it ships empty).

**Measurement setup** (measured on the reference fleet, 2026-09-14):
- Raspberry Pi 5, Home Assistant 2026.9.2, recorder schema 53.
- A 764 MB database in WAL mode, with `sqlite_stat1` statistics present (about 1.8 M `states` rows).
- 58.4 days of history held.
- The plans were identical in two tools: the SQLite 3.53.4 command-line shell (`.timer on`), and Python's `sqlite3` module inside the Home Assistant container (SQLite 3.53.2). The Python run bound parameters the same way the script does. Its `gap_sql` result matched the live sensor's `host_gap_min`.
- The page cache was not controlled, and the database was in use the whole time.

The `ctx_sql` row and the figures dated 2026-12-01 in the `sql` and `ev_sql` rows were taken read-only on the same recorder, with SQLite inside the Home Assistant container (measured on the reference fleet, 2026-12-01). The setup details above are for 2026-09-14.

| Statement | Scope | Observed plan | Rows | Time |
|---|---|---|---|---|
| `sql`: latest `on` per camera at or before `ev_sql`'s window start (since 2026-12-01 it anchors `ctx_sql` and is not the staleness clock itself) | The nine `binary_sensor.<cam>_motion` entities. **No lower time bound**; since 2026-12-01 the upper bound is `ev_sql`'s window start | 2026-09-14, unbounded form: `SEARCH m USING COVERING INDEX ix_states_meta_entity_id (entity_id=?)`, then `SEARCH s USING INDEX ix_states_metadata_id_last_updated_ts (metadata_id=?)`. `state` is not in that index, so every retained row of the nine entities (since 2026-12-01, every one before the window start) is fetched to test `state = 'on'`. `GROUP BY` runs in `entity_id` order and needs no temp B-tree. 2026-12-01, bounded form: `ix_states_meta_entity_id`, then `ix_states_metadata_id_last_updated_ts (metadata_id=? AND last_updated_ts<?)` | 2026-09-14, unbounded form: 10,906 examined, 4,983 `on`, 9 returned. 2026-12-01: 9 returned | 2026-09-14, unbounded form: 0.023–0.027 s. 2026-12-01: 0.038 s |
| `ctx_sql`: one camera's rows around its last event before the window (since 2026-12-01), run once per camera `sql` returned | One motion entity: its rows in any state from its last `off` before `sql`'s `on` row (from the start of its history when there is none; a scalar subquery, newest first, `LIMIT 1`, finds that `off`) up to `ev_sql`'s window start | 2026-12-01: `ix_states_meta_entity_id`, then `ix_states_metadata_id_last_updated_ts (metadata_id=? AND last_updated_ts>? AND last_updated_ts<?)`; the scalar subquery uses the same two indexes, with `last_updated_ts<?` | 2026-12-01: 3 for each of eight cameras, 9 for one. Usually that `off`, the `on` and its `off` (derived); a camera silent since that `on` adds the rows each Home Assistant start wrote for it since | 2026-12-01: under 0.3 ms per run, nine runs |
| `ev_sql`: every motion row (`on`, `off`, `unknown`, `unavailable`; `on` rows only before 2026-12-01), from which `motion_onsets()` derives the onsets for the staleness clock, corroboration and the partial-loss test | The same nine entities, newer than `now − partial_loss.lookback_s()` (48 h + 60 d + 1 h, about 62 d) when `partial_loss.py` is deployed, else `now − CORROBORATE_LOOKBACK_D` (30 d) | The same two searches, with the time range inside the index (`metadata_id=? AND last_updated_ts>?`). Then `USE TEMP B-TREE FOR ORDER BY` merges the nine entities by time (`ORDER BY last_updated_ts, state_id` since 2026-12-01). On 2026-12-01 it again used the composite index and a temp B-tree for `ORDER BY` | 2026-09-14: 1,446 returned (`on` rows, 30-day bound, measured before the partial-loss test). 2026-12-01: 30,177 returned (every state, about 62-day bound) | 2026-09-14: 0.009–0.010 s. 2026-12-01: 0.129 s |
| `gap_sql`: largest recorder hole across all entities, and since 2026-10-29 every hole over 5 min as `start:end` (`GROUP_CONCAT`, same scan) | **Every entity**, newer than `now − HOST_GAP_LOOKBACK_H` (24 h) | `SEARCH states USING COVERING INDEX ix_states_last_updated_ts (last_updated_ts>?)`, inside two co-routines. The index already returns rows in `last_updated_ts` order, so the `LAG() OVER (ORDER BY last_updated_ts)` window needs no sort. | 76,066 examined (317 entities), 1 returned | 0.092–0.099 s |
| `sun.sun` rows (since 2026-12-06, with `partial_loss.py` deployed): every row newer than `ev_sql`'s window start, collapsed in Python to state changes for the partial-loss exit's day/night check | `sun.sun`, about 62 d | The same two searches as `ev_sql`: `ix_states_meta_entity_id`, then `ix_states_metadata_id_last_updated_ts (metadata_id=? AND last_updated_ts>?)`, with no sort step (observed on the reference recorder, 2026-12-06) | 16,892 returned, 125 state changes (measured on the reference recorder, 2026-12-06; about 268–269 rows a day, one every ~5.4 min) | 0.070–0.073 s on repeat runs, 0.98 s on the first, cold-cache run (measured in-container on the reference host, 2026-12-06) |

The `GROUP_CONCAT` extension did not change the plan or the cost: 0.081 s against 0.076–0.083 s for the old form, over 63,624 rows, with the same maximum (measured on the reference fleet, 2026-10-29, three runs each). The `MAX(last_updated_ts)` statement reads the newest row from the same index. A whole cam_motion.py run took 0.3 s on that date (in-container, warm cache, against copies of the state files).

`sql`, `ev_sql` and `gap_sql` together took **0.125–0.127 s** over three consecutive in-container runs (measured on the reference fleet, 2026-09-14, with `sql` unbounded and before `ctx_sql` existed). That is about 0.2 % of `command_timeout: 60` (derived). The code comment "Measured cost ~0.1 s" for `gap_sql` agrees with this. The figure depends on the instance's write volume over 24 hours, so it will differ on other installs. On 2026-12-01 `sql`, the nine `ctx_sql` runs and `ev_sql` together took 0.168 s, most of it `ev_sql` (0.129 s), which now returns motion rows in every state; `gap_sql` was not re-timed then (measured on the reference fleet, 2026-12-01). The partial-loss recorder-gap scan and the `sun.sun` read that follow on the same connection are not included. The gap scan's usual per-poll form, which reads only the rows written since the previous scan, has not been timed; for its full form, run once when the cache is missing or unusable, the code records 5.1 s over 4.0 M rows on the reference host (2026-10-02). The `sun.sun` read has no incremental form: it reads the whole lookback on every poll. It took 0.070–0.073 s on repeat runs and 0.98 s on a first, cold-cache run (16,892 rows; measured in-container on the reference host, 2026-12-06). Which one a poll sees depends on whether those pages are still cached 30 min later (not measured).

How each statement scales (derived):

- **`sql` reads the retained history of the nine motion entities older than `ev_sql`'s window.** It has no lower time bound, so its cost grows with retention, up to the `purge_keep_days` limit. The reference fleet wrote about 187 rows/day for these entities (2026-09-14). With a year of retention it reads the rows older than the ~62-day window, about 303 days: about 56,700 rows at that rate, or about 147,000 at the rate implied by the 2026-12-01 `ev_sql` count (30,177 rows in about 62 days, about 486 a day). That is 5–14× the 2026-09-14 read, or about 0.12–0.36 s if cost stays linear: no timeout risk, but it is the only one of these statements whose cost keeps growing with retention. This is a known open issue in the shipped code (§9.9).
- **`ctx_sql`** reads a few rows per camera through the composite index. A camera silent since its last event before the window adds the rows each Home Assistant start wrote for it since, so its cost grows with the starts during that silence, not with retention. A plan that ranges over `ix_states_last_updated_ts` instead would read every entity's rows over that span; the snippet shows the plan.
- **`ev_sql`** is limited by its window: about 62 days with `partial_loss.py` deployed, 30 days without. Its cost scales with motion activity.
- **`gap_sql`** is limited by its 24-hour window. Its cost scales with the write rate of **every** entity in the instance, not with retention.
- **The `sun.sun` read** is limited by the lookback. Its cost scales with how often `sun.sun` writes, not with motion.

**The standalone index is part of the current recorder schema.** `ix_states_last_updated_ts` is declared on `States.last_updated_ts` (`index=True`). The schema-31 migration creates it, and no later migration drops it (checked in the Home Assistant 2026.9.2 source). A recorder at schema 31 or newer therefore has it, unless someone removed it by hand. The script does not check for it.

Without that index, the planner behaved as follows (observed on the reference recorder, 2026-09-14):

- **Forced onto the composite index** (`INDEXED BY ix_states_metadata_id_last_updated_ts`): the planner chose a skip-scan, `SEARCH states USING COVERING INDEX ix_states_metadata_id_last_updated_ts (ANY(metadata_id) AND last_updated_ts>?)`, followed by `USE TEMP B-TREE FOR ORDER BY`. It took 0.147–0.157 s. Skip-scan depends on the planner's statistics, so don't expect it on a database without `sqlite_stat1`.
- **No usable index** (`NOT INDEXED`): the plan is `SCAN states` plus `USE TEMP B-TREE FOR ORDER BY`, meaning the whole table is read and sorted on every poll. This plan was not timed on the live recorder because it reads the entire table. If you ever see this plan, measure it on your box.

Check the plans and timings read-only. **Do not** time `python3 /config/scripts/cam_motion.py` by hand: every run is a real poll and atomically rewrites `/config/.cam_motion_state.json`, which holds the proof latches, the host-down identity (`host_gap_seen_end`), `last_stale`, `last_proven` and the rest of the state listed in §9.6. A hand run that is the first to see a new host outage uses up the one-shot `host_gap_new_end`: the next scheduled poll publishes it as null, and `camera_host_down_alert` sends no push (its half-hourly sweep still posts the card while `host_gap_min` is over 15). A hand run also moves the base that `stale_added` and `proven_added` are measured against, so a reload after it may name no new camera. The snippet below runs the same statements with the same bound parameters and writes nothing. Its statements and bound parameters match the shipped `main()` with `partial_loss.py` deployed, including the 2026-10-29 `gap_sql`, the 2026-12-01 `sql`, `ctx_sql` and `ev_sql`, and the 2026-12-06 `sun.sun` read (`sun_sql` below). Run it from any shell where `/config` is readable and Python 3 has `sqlite3`:

```sh
python3 - <<'PY'
import ast, re, sqlite3, time
src = open("/config/scripts/cam_motion.py").read()
cams = ast.literal_eval(re.search(r"^CAMS = (\[.*?\])", src, re.S | re.M).group(1))
ents = ["binary_sensor.%s_motion" % c for c in cams]
ph = ",".join("?" * len(ents))
# Copied from main() in cam_motion.py - re-copy if the script changes.
sql = ("SELECT m.entity_id, MAX(s.last_updated_ts) "
       "FROM states s JOIN states_meta m ON s.metadata_id = m.metadata_id "
       "WHERE m.entity_id IN (%s) AND s.state = 'on' AND s.last_updated_ts <= ? "
       "GROUP BY m.entity_id" % ph)
ctx_sql = ("SELECT s.last_updated_ts, s.state "
           "FROM states s JOIN states_meta m ON s.metadata_id = m.metadata_id "
           "WHERE m.entity_id = ? AND s.last_updated_ts <= ? AND s.last_updated_ts >= "
           "COALESCE((SELECT s2.last_updated_ts FROM states s2 JOIN states_meta m2 "
           "ON s2.metadata_id = m2.metadata_id WHERE m2.entity_id = ? AND s2.state = 'off' "
           "AND s2.last_updated_ts < ? ORDER BY s2.last_updated_ts DESC LIMIT 1), 0) "
           "ORDER BY s.last_updated_ts, s.state_id")
ev_sql = ("SELECT s.last_updated_ts, m.entity_id, s.state "
          "FROM states s JOIN states_meta m ON s.metadata_id = m.metadata_id "
          "WHERE m.entity_id IN (%s) AND s.last_updated_ts > ? "
          "ORDER BY s.last_updated_ts, s.state_id" % ph)
gap_sql = ("SELECT MAX(ts - prev), GROUP_CONCAT(CASE WHEN ts - prev > ? "
           "THEN prev || ':' || ts END) FROM (SELECT last_updated_ts AS ts, "
           "COALESCE(LAG(last_updated_ts) OVER (ORDER BY last_updated_ts), ?) "
           "AS prev FROM states WHERE last_updated_ts > ?)")
sun_sql = ("SELECT s.last_updated_ts, s.state FROM states s JOIN states_meta m "
           "ON s.metadata_id = m.metadata_id WHERE m.entity_id = ? "
           "AND s.last_updated_ts > ? ORDER BY s.last_updated_ts, s.state_id")
c = sqlite3.connect("file:/config/home-assistant_v2.db?mode=ro", uri=True)
now = time.time()
cut = now - (48 * 3600 + 60 * 86400 + 3600)
runs = [("sql", sql, ents + [cut])]
runs += [("ctx_sql", ctx_sql, [e, cut, e, ts])
         for e, ts in c.execute(sql, ents + [cut]).fetchall() if ts]
runs += [("ev_sql", ev_sql, ents + [cut]),
         ("gap_sql", gap_sql, [300.0] + [now - 24 * 3600] * 2),
         ("sun_sql", sun_sql, ["sun.sun", cut])]
for name, q, p in runs:
    plan = " | ".join(r[3] for r in c.execute("EXPLAIN QUERY PLAN " + q, p))
    t = time.perf_counter()
    n = len(c.execute(q, p).fetchall())
    print("%-7s %.3f s %6d rows  %s" % (name, time.perf_counter() - t, n, plan))
PY
```

What to expect in the output:
- **`sql`, `ctx_sql` and `ev_sql`:** `ix_states_meta_entity_id`, then `ix_states_metadata_id_last_updated_ts` (for `ctx_sql` also in its subquery), as on the reference recorder (2026-12-01). If `ctx_sql`'s outer search shows `ix_states_last_updated_ts`, it reads every entity's rows over its span.
- **`gap_sql`:** `SEARCH states USING COVERING INDEX ix_states_last_updated_ts`. If `gap_sql` shows `ANY(metadata_id)` or a temp B-tree instead, the standalone index is not being used. If it shows `SCAN states`, the whole table is read on every poll.
- **`sun_sql`:** expected `ix_states_meta_entity_id`, then `ix_states_metadata_id_last_updated_ts`, as for `ev_sql`; not yet observed on the reference recorder.
- The Python that runs the snippet may use a different SQLite version from the one inside the Home Assistant container.

Two related traps:

- **`QUERY_TIMEOUT_S = 20` limits how long the script waits for a lock. It does not limit how long a query runs.**
  - The value is passed to `sqlite3.connect(timeout=…)`, which sets how long to wait on a locked database. A development machine showed the difference (SQLite 3.53.1, 2026-09-14): a connection with `timeout=0.2` finished a 0.56 s `SELECT` without error, while a connection with `timeout=0.5` that hit an exclusive lock raised `database is locked` after 0.55 s.
  - Nothing else in `cam_motion.py` limits its run time: there is no progress handler and no alarm. `command_timeout: 60` is therefore the only ceiling, for the SQL and the corroboration maths alike. The other three scripts at least set network timeouts on their fetches (15 s, 12 s, 45 s).
  - **This is a known open issue in the shipped code and is not fixed.** With the plans above, `sql`, `ev_sql` and `gap_sql` used about 0.13 s of the 60 s (2026-09-14), and `sql`, `ctx_sql` and `ev_sql` 0.168 s (2026-12-01). That leaves out the `MAX(last_updated_ts)` read, the partial-loss recorder-gap scan and the `sun.sun` read that follow on the same connection. The incremental scan has not been timed, and a poll whose gap cache is missing or unusable rescans the whole ~62-day lookback, recorded in the code as 5.1 s on the reference host (2026-10-02).
  - **If a run exceeds the limit** (Home Assistant 2026.9.2 source):
    - The `command_line` integration logs `Timeout for command: python3 /config/scripts/cam_motion.py` and discards the output. Nothing in that code path stops the script, so an over-limit run can still be running when the next poll starts (derived).
    - The sensor goes `unknown` with its attributes cleared, and the template `binary_sensor.camera_motion_stale` reads `unavailable`.
  - `camera_motion_monitor_down` fires only once that state has lasted 60 minutes. At the 1800 s poll, that means about three over-limit runs in a row (derived).
  - The alert reads as a dead monitor, not a slow query. The log line is what tells the two apart.
  - A lock wait longer than 20 s on `sql`, `ctx_sql`, `ev_sql`, `gap_sql` or the `MAX(last_updated_ts)` read behaves differently: the script reports it in its `error` attribute, and the same automation's error trigger catches that after 60 minutes. One during the partial-loss recorder-gap scan does not: it is published only as `partial_detail.gap_error`, the test still runs, and nothing pages on it (`binary_sensor.camera_motion_partial_loss_test_down` reads `partial_detail.error` only). One during the `sun.sun` read turns the partial-loss exit's day/night check off and is published only as `partial_detail.night_error`. One during a `WITNESS` switch-row query is only appended to a stale camera's verdict, or reported as `WITNESS LOG FAILED` in the summary when no switch rows could be read.
- **`CORROBORATE_LOOKBACK_D = 30` assumes at least 30 days of recorder history.**
  - Home Assistant's default `purge_keep_days` is 10 (`recorder/__init__.py`, 2026.9.2).
  - The script reads neither the recorder setting nor the age of its oldest row. On a default install, `ev_sql` silently returns about 10 days of rows. The "cannot be tested" verdict does state how many days of history before the camera's last event the fit actually used, or that the camera never co-fired with another camera in that history (no co-fire rate to fit), but nothing warns that retention is shorter than the window. **This is a known open issue in the shipped code.**
  - The cluster and co-fire counts checked by `CORROBORATE_MIN_PRE` (20) and `CORROBORATE_MIN_HITS` (8) scale roughly with the window. A 10-day history therefore supplies about a third of what the 30-day fit expects (derived). Whether a given partner camera then falls below a gate depends on its event rate (measure on your box).
  - The reference fleet is configured with `purge_keep_days: 548` and held 58.4 days of history, so its 30-day window is fully populated (measured on the reference fleet, 2026-09-14).
  - If you rely on the corroboration verdict, set `recorder: purge_keep_days:` to at least 30. At a steady write rate, a 30-day retention gives about 3× the default's row count and database size (derived). Since 2026-12-01 `sql` reads only rows older than `ev_sql`'s window, so a 30-day retention leaves it next to nothing to read (derived). A proof latch also ends when the recorder purges the camera's last motion event, so for a latch to last its full `LATCH_MAX_AGE_D` (90 days after the proof), retention must exceed the days from the camera's last event to the proof plus 90: more than 9× the default's row count and database size (derived).
  - The partial-loss test reads further back than corroboration: its reference is the latest 27 days of usable time before its 48 h recent window, searched back as far as about 62 days (`BASE_D`, `RECENT_H`, `MAX_LOOKBACK_D` in `partial_loss.py`), and `ev_sql` fetches that whole span. Like corroboration, it does not check the recorder's retention.

### 9.6 Recorder growth: the heartbeat, the stalled binary, and the vision attributes

The recorder writes a new `states` row for an entity only when its state **or a published attribute** changes. A poll that reproduces the previous payload byte for byte adds no row. Growth therefore depends on how often each payload *changes*, not on the poll rate. `sensor.camera_health` polls 720 times a day but writes about a third as many rows.

**How the figures were taken.** Row counts are for one 24 h window ending 2026-09-14, with no Home Assistant restart inside it (measured on the reference fleet, 2026-09-14). The daily range over the preceding 7 days is in parentheses. "Attribute JSON" is the combined size of the distinct `state_attributes` rows those `states` rows reference. The table lists the largest writer first. Figures dated 2026-11-21 → 2026-12-01, and the notes on what changed on 2026-12-01, were added later and are labelled where they appear.

| Entity | Polls/day (derived) | Rows in 24 h (measured) | Attribute JSON in 24 h (measured) | What changes, per 24 h (measured) |
|---|---|---|---|---|
| `binary_sensor.camera_monitor_stalled` | template | **1,869** (1,861–1,942 on each full day since it was added); about 1,840/day when the monitors poll after second 30 of the minute and 2,550–2,570/day when they poll before it (measured on the reference fleet, 2026-11-21 → 2026-12-01). **Since 2026-12-01, none on a day no monitor passes its bar, apart from the rows a start or reload writes** (derived) | 121 distinct rows, 21 KB | `ages_min`, removed 2026-12-01; the state did not change all day. Now the state and `stalled` only |
| `sensor.camera_visual_activity` | 720 | **720** (719–721) | 720 rows, 1.09 MB | `max_norm_diff` and `hours_since_visual` on every poll; `updated_at` 144, `changes_24h` 88, `summary` 87, `probe_age_min` 2 |
| `sensor.camera_health` | 720 | **237** (225–236 since the heartbeat; 11-day average 141 before it) | 204 rows, 97 KB | `updated_at` 143, `stale_count` 105, `detail` 13. **123 rows differ from the previous one only in `updated_at`** |
| `sensor.camera_flap_rate` | 144 | **144** (144–145 since the heartbeat; 101–120 before) | 144 rows, 235 KB | `updated_at` every poll, `probe_counts` 110, `span_min` 62; 30 rows change `updated_at` only |
| `binary_sensor.camera_vision_monitor_problem` | template | **87** (82–132); 67/day over 2026-11-21 → 2026-12-01 (measured on the reference fleet). **State changes only since 2026-12-01** (derived) | 60 rows, 10 KB | `summary`, which mirrored the vision sensor's; removed 2026-12-01 with the `blind` copy. Now state only |
| `sensor.camera_motion_stale` | 48 | **48** (48–50) | 48 rows, 80 KB | `hours_since`, `oldest_hours`, `verdicts`, `visual_hours`, `summary` on every poll |
| `binary_sensor.camera_motion_stale` | template | **48** (48–54). **State changes only since 2026-12-01** (derived) | 48 rows, 7 KB | `summary`, a copy of the motion sensor's; removed 2026-12-01. Now state and availability only |
| `binary_sensor.cameras_problem` | template | **5** (2–62) | 4 rows, <1 KB | state and `summary`, which mirrors the health sensor's: a row when a fault appears, clears or changes its members, when a probe misses within the `DOWN_AFTER` tolerance (`… pending …`) and again when it recovers, and when the binary goes `unavailable` (health sensor `unknown` or -1) and back (derived) |
| `binary_sensor.cameras_flapping` | template | **0** (0–4) | none | state only |
| `binary_sensor.camera_door_coverage_problem` | template | not yet recorded (new) | none | state and `failing`; changes only when the failing set changes or the door feed goes in or out of `live`; unavailable while it is not live (derived) |
| `binary_sensor.camera_motion_fleet_drop` | template (trigger-based) | not yet recorded (new, 2026-10-29) | none | state only; changes only when a drop is raised or cleared (derived) |

**Total: 3,158 rows and 1.54 MB of attribute JSON per day** (measured on the reference fleet, 2026-09-14). At Home Assistant's default `purge_keep_days: 10`, that keeps about 31,600 rows and 15 MB of attribute JSON (derived). Scale it by your own retention. The per-row `states` and index overhead is not included (measure on your box). Since 2026-12-01 the stalled, vision and motion-stale binaries write a row only when their state changes, and the stalled binary also once a minute while a monitor is past its bar. On the 2026-09-14 figures that removes about 2,000 of the 3,158 rows a day (derived).

Three writers mattered on 2026-09-14 (the second was fixed on 2026-12-01):

- **The heartbeat adds about 150 rows/day across the four camera monitors.** (The engine-log archive, the fifth monitor, polls hourly with an hourly bucket: about 24 rows/day.) Each camera monitor sets `HEARTBEAT_BUCKET_S = 600` and, on every successful run, publishes `updated_at` as the poll time rounded down to that bucket. A monitor running normally therefore writes at least one row per 10-minute bucket. The error paths of `cam_flap.py`, `cam_vision.py` and `cam_motion.py` publish `updated_at: null`, so one that keeps failing with the same error writes nothing after its first error row and trips `binary_sensor.camera_monitor_stalled` (§9.7) as well as its own down alert. `cam_health.py`'s error payload (`healthy: -1`) and every `cam_logarchive.py` payload keep the bucketed `updated_at`. The ceiling is 144 extra rows/day per sensor; in practice the extra is the number of buckets in which nothing else changed. Measured on the reference fleet, 2026-09-14:
  - **`camera_health`: 123 heartbeat-only rows.** Its payload otherwise stays unchanged for long stretches. That is roughly one extra row per bucket, not the "stays ~144" the script headers state.
  - **`camera_flap_rate`: 30.** Its poll interval equals the bucket, so every poll now writes a row: 144/day, up from 101–120/day before the heartbeat.
  - **`camera_visual_activity` and `camera_motion_stale`: none.** Their payloads change on every poll anyway.

- **`ages_min` wrote most of the rows until 2026-12-01 (fixed: `ha/packages/cam_health.yaml`, `ha/automations/camera_monitor_stalled.json`).**
  - **What it was.** The binary published five whole-minute ages computed from `now()` as its `ages_min` attribute.
  - **Why it wrote so often.** The rendered string changed whenever one of the monitored sensors updated, and at minute boundaries. How many minute boundaries changed it depends on the second of the minute at which the monitors poll, which every Home Assistant start and every `command_line` or YAML reload re-draws: about 1,840 rows a day when they poll after second 30 and about 2,550–2,570 when they poll before it. Over 2026-11-21 → 2026-12-01 that was 21,438 rows in 230.4 h, 64 % of the camera entities' rows (measured on the reference fleet). The 1,869 in the table is the after-30 case.
  - **The fix.** The attribute is gone. The stalled-monitor card computes the same `camera_health=<n> …` string itself, from each monitor's `last_updated`, when it is sent. The binary keeps its state and `stalled`, which is empty while every monitor is inside its bar, so on such a day it writes no rows apart from those a start or reload writes. Replaying the recorder's own rows for the 24 h to 2026-12-01 04:50Z through both templates reproduces the recorder's 2,549 rows for the old one to within one (2,548) and gives 0 for the new one (derived).
  - **Recorder exclude.** No longer needed. An install that excluded `binary_sensor.camera_monitor_stalled` can keep the exclude (it loses only this entity's history) or remove it at its next restart.
  - **Side effect.** The removed rows no longer appear in the window that `cam_motion.py`'s all-entity gap query scans (§9.5). Its host-gap resolution does not change, because the vision sensor alone still writes a row about every 120 s (derived).

- **The vision sensor writes most of the bytes (known open issue in the shipped code, `ha/scripts/cam_vision.py` / `ha/packages/cam_vision.yaml`).**
  - **Why.** Two attributes change on every poll: `max_norm_diff` (each camera's peak diff, threshold, mode and luma, to 0.1) and `hours_since_visual` (each camera, to 0.1 h). The sensor therefore writes a new ~1.5 KB attribute row on all 720 polls: 1.09 MB/day, 71 % of the stack's attribute bytes (measured on the reference fleet, 2026-09-14).
  - **Who reads them.** No shipped automation, template or script reads either attribute. `cam_motion.py` reads the vision state file, not the entity.
  - **Without them.** Replaying the same 24 h without those two attributes gives 225 rows and about 0.18 MB (derived from the measured rows).

**The door-coverage attributes make the flap sensor's rows larger.** `door_rolling`, `door_deferred` and `door_coverage_failing` are in its attribute allowlist, and the 24 h figures above predate them. `door_rolling` alone is about 0.6 KB of compact JSON for four door-covering cameras (measured on the prepared door record, 2026-09-14). This sensor writes a row on every poll, so the attributes add roughly 90 KB/day of attribute JSON (derived; measure on your box). `door_feed` (2026-11-18) adds about 90 bytes per row, about 13 KB/day (computed from the format).

**The partial-loss attributes make the motion sensor's rows larger too.** `partial_loss` and `partial_detail` are in `sensor.camera_motion_stale`'s attribute allowlist, and the 24 h figures above predate them. The comment on `PAYLOAD_BUDGET_B` in `cam_motion.py` records a peak of 8.1 KB for the whole attribute set over a 56-day replay (measured 2026-10-03); the evidence lists are trimmed once the payload would pass 12,000 bytes (15,360 bytes when it is over 12,000 even with every list empty). At 48 rows a day that peak is about 0.39 MB/day of attribute JSON, against the 80 KB in the table (derived; measure on your box).

**Disk writes outside the recorder.** Each script below rewrites a state file under `/config` on its own schedule:

| File | Written by | Size | Writes/day | Bytes/day |
|---|---|---|---|---|
| `.cam_flap_door_state.json` | `cam_flap.py` | 3,886 B for 23 judged trips over 2.2 days (measured on the prepared door record, 2026-09-14). Grows by ~130 B per judged trip until the 7-day horizon | up to 144: every poll that gets past the log fetch and the timestamp checks. Written to a temp file, then renamed | ~0.56 MB at that size; ~1.5 MB with a full 7-day record at the same trip rate (derived) |
| `.cam_flap_flapping_state.json` | `cam_flap.py` | 25 B with no camera flapping, plus each flapping camera's name and a timestamp, and the episode start while any camera flaps (computed from the format) | up to 144: the same polls as the door record. Written to a temp file, then renamed | ~3.6 KB when empty (derived) |
| `.cam_flap_norec_state.json` | `cam_flap.py` | 76 B with nothing open, plus about 43 B per camera with a run of unrecorded motions, about 89 B and the cameras' names while a whole-home outage is open, and each unconfirmed camera's name (computed from the format) | up to 144: the same polls as the door record. Written to a temp file, then renamed | ~11 KB when empty (derived) |
| `.cam_flap_rec_state.json` | `cam_flap.py` | 136 B empty, plus about 29 B and the camera's name per recording error or lost clip in the 6 h window, plus about 33 B and the camera's name per recording line of the last 14 min (computed from the format, 2026-12-04). Those 14 min held 6 recording lines at the median poll and at most 81, about 3.5 KB (measured on the reference fleet's engine log, 2026-10-30 to 12-04) | up to 144: the same polls as the door record. Written to a temp file, then renamed | ~20 KB when empty, ~58 KB at the median tail (derived) |
| `.cam_health_state.json` | `cam_health.py` | about 6.3 KB with every camera's eight-frame ring full (computed in a test harness with nine cameras, 2026-12-16); 1,160 B before the ring (measured on the reference fleet, 2026-09-14) | 720 | ~4.5 MB (derived) |
| `.cam_motion_state.json` | `cam_motion.py` | 9,202 B (measured on the reference fleet, 2026-10-11; 14 B on 2026-09-14, when it held only the proof latches). It now also holds the background firing rates, vision-recall outcomes, partial-loss state, the recorder-gap cache and the room-switch visit log. Since 2026-10-29 it also holds the fleet-drop latch, the host-down identity (`host_gap_seen_end`), `last_stale` and `polled_at`, which the 9,202 B figure predates. Since 2026-12-01 it also holds `last_proven` (the cameras the last written poll published as proven, with their last event) and `motion_replays` (the rows the retained-replay filter dropped among the rows that poll read: its ~62-day window and each camera's rows just before it). Since 2026-12-06 a flagged camera's partial-loss entry also holds its clean exit reference (`entry.clean`). Written to a temp file, then renamed | 48 | ~0.44 MB (derived) |
| `.cam_vision_state.json` | `cam_vision.py` | 43,965 B (measured on the reference fleet, 2026-09-14) | 720 | ~32 MB (derived) |
| `cam_engine.log.d/` | `cam_logarchive.py` | one gzip file per UTC day, ~1.4 MiB/day after the request-dump collapse; 35 days kept (~50 MB), plus a small `state.json` and the 32-byte pseudonym key `.pseudonym.key` (written once; again only after a REKEY) | about 25 appends in steady running + up to 48 `state.json` renames: a run with new entries appends one gzip member per touched UTC day (two for the run that crosses 00:00 UTC) and renames `state.json` twice (a `pending` marker before the members, then the final state); a run with no new entries renames it once; a `deferred` or `busy` run writes neither | ~1.4 MiB (measured on the reference fleet's journal, 2026-10-02) |

In total that is about 40 MB/day written to `/config` (derived), almost all of it the vision state. This is worth knowing on SD-card storage. The shared snapshot frames that `cam_health.py` writes every 120 s for `cam_vision.py` go to `/dev/shm/cam_snap/` (tmpfs) and add no disk writes.

### 9.7 Freshness bars vs poll intervals

`binary_sensor.camera_monitor_stalled` turns on when a sensor's `last_updated` is older than that sensor's bar. A bar must sit above the longest time a *running* monitor can go without writing a row. Here "running" means completing successful runs: a flap, vision or motion monitor that repeats the same error stops writing rows and trips this alert too (§9.6). With the heartbeat, that time depends on the poll interval P and the bucket B (`HEARTBEAT_BUCKET_S`: 600 s in the four camera monitors, deliberately 3600 s in the engine-log archive) (derived):

- **P ≥ B:** every poll lands in a new bucket, so the longest interval is P.
- **P < B:** only the first poll in each bucket is forced to write. The interval is B in steady running, and less than B + P when the poll phase shifts against the bucket boundaries, which are aligned to the Unix epoch.

| Sensor | `scan_interval` | Longest interval while running (derived) | Longest interval since the heartbeat (measured on the reference fleet, 2026-09-11 → 2026-09-14, ~71.5 h) | Bar | Margin, bar ÷ derived interval |
|---|---|---|---|---|---|
| `camera_flap_rate` | 600 s | ~600 s, plus variation in how long a run takes | 616 s | 2700 s | 4.5× |
| `camera_health` | 120 s | < 720 s | 601 s | 2700 s | 3.75× |
| `camera_motion_stale` | 1800 s | 1800 s | 1801 s | 5400 s | 3.0× |
| `camera_visual_activity` | 120 s | < 720 s. The payload changes every poll, so ~120 s in practice | 220 s | 2700 s | 3.75× |
| `camera_engine_log_archive` | 3600 s | ~3600 s: every run lands in a new hourly bucket, plus the difference between this run's duration and the previous one's: up to ~60 s for a run stopped at the work budget, ~180 s for one that also waits out two slow Supervisor sockets (`HTTP_TIMEOUT_S = 60`; see the `command_timeout` sizing in `ha/packages/cam_logarchive.yaml`) | 3605 s (measured separately, 2026-10-04 → 2026-10-10, ~149 h, across one Home Assistant restart and one host reboot) | 10800 s | 3.0× |

**Why a bare age bar could not work without the heartbeat.** The reference fleet's recorder covers 11 days before the heartbeat existed (2026-08-31 → 2026-09-11). Over that period:
- `camera_health` went up to 7 h 04 m without a new row.
- `camera_flap_rate` went up to 5 h 00 m without one.
- A 45-minute bar would have been crossed 94 times on the first and 24 times on the second.
- The vision sensor wrote a row at least every 199 s throughout, so the host and the recorder were up (measured on the reference fleet).

**Detection latency (derived).** A monitor that stops publishing pages about bar + 1 min + 15 min after its last row:
- The template re-evaluates at least once a minute because it reads `now()`.
- The alert automation then requires the entity to stay `on` for 15 minutes.

That is about 61 min for the three monitors with a 45-minute bar, about 106 min for the motion monitor and about 196 min for the engine-log archive. The recovery automation likewise waits for 15 minutes of `off`.

**Reading the card's ages.** The stalled-monitor card's `Ages (minutes since last publish):` line, computed when the card is sent, renders as `camera_health=<n> camera_visual_activity=<n> camera_flap_rate=<n> camera_motion_stale=<n> camera_engine_log_archive=<n>`, in whole minutes, with -1 for a monitor entity that does not exist. A healthy fast monitor reads up to 10, or about 12 in the worst phase case. The motion monitor legitimately reads up to 30 and the archive up to about 61, or about 63 after a run that waits out slow Supervisor sockets. Until 2026-12-01 the binary also published this string as its `ages_min` attribute (§9.6).

**If you change `scan_interval`, `HEARTBEAT_BUCKET_S` or the monitor list:**
- `HEARTBEAT_BUCKET_S` is defined separately in each of the five scripts: 600 s in the four camera monitors (change those together) and 3600 s in the engine-log archive, matching its hourly poll.
- The five bars are literals that appear twice in the template: once in the state and once in the `stalled` attribute. Change both.
- To add or rename a monitor, edit the monitor list in both places in the stalled binary's template (`ha/packages/cam_health.yaml`: the state and the `stalled` attribute); the entity list on the card's Ages line (`ha/automations/camera_monitor_stalled.json`); and both five-monitor lists in `ha/automations/camera_all_clear.json`, the `updated_at` beats list and the stalled card's clear check. A monitor missing from the check is not checked before the card clears; one missing from the beats list reads 0, so the card never gets its `Cleared:` push and closes silently after a day.
- Re-derive the table above. A bucket or poll interval raised close to a bar makes the dead-man fire on a healthy monitor, starting with the one whose payload can otherwise sit unchanged for hours (`camera_health`).
- Raising a bar never hides a dead monitor. It only delays the page by the amount the bar was raised.

### 9.8 Scaling: what breaks when you add cameras

- **Each cycle's snapshot burst is `cameras × PROBERS` requests, and that is normal.** As shipped one sensor probes, so with nine cameras the engine gets 9 near-simultaneous `takePicture` requests per cycle; while `cam_vision.py` fetches for itself with `cam_health.py` still probing it gets 18, because the two 120 s sensors run in phase and restarts do not change that (§9.2). Adding cameras or a prober makes the burst bigger in proportion, so re-check `slow` counts after such a change before blaming individual cameras.
- **Probe volume grows in proportion to `cameras × PROBERS`.** The rate is `cameras × PROBERS × 60 ÷ scan_interval` requests per minute: 4.5 req/min, or 270/h, as shipped (derived; 575/h was measured including other snapshot clients while two sensors probed, §9.2). `cam_flap.py` computes each camera's expected count from the same factors (§9.2). What you must change depends on what you add:
  - **A camera:** add it to every script's camera list, including `DEVICE_IDS` in `cam_flap.py`. The probe accounting in `cam_flap.py` skips a `takePicture` line whose device id is not in `DEVICE_IDS`. The new camera then never gets a `probe_counts` entry and can never appear in `probe_shortfall`. `PROBERS` stays the same.
  - **A prober, or a different probe `scan_interval`:** update `PROBERS` or `PROBE_INTERVAL_MIN` in the same change. The shortfall bar is `PROBE_SHORTFALL = 0.75` of the expected count. If `PROBERS = 2` while three sensors actually probe, the bar sits at 50 % of the real rate instead of 75 % (derived).
- **`cam_health.py` fixes its thread pool at nine. This is a known open issue in the shipped code.** `cam_health.py` uses `ThreadPoolExecutor(max_workers=9)`; `cam_vision.py` uses `max_workers=len(CAMS)`. `TIMEOUT = 15` and `command_timeout: 30` (`ha/packages/cam_health.yaml`) only allow for one round of fetches.
  - **What goes wrong with a tenth camera:** if the first nine fetches hang until the timeout, the tenth starts at about 15 s and ends at about 30 s, which is exactly `command_timeout` (derived).
  - **The timeout is not a hard cap:** `TIMEOUT` is urllib's per-socket-operation timeout, so a fetch that trickles bytes can run past 15 s even when the pool is big enough.
  - **What the user sees:** when `command_timeout` expires, Home Assistant publishes no output for that poll. The sensor goes `unknown` with its attributes cleared, and after 30 minutes of that `camera_health_monitor_down` pages. The alert looks like a monitor failure at exactly the moment cameras are hanging.
  - **Before adding cameras:** set the pool to `len(CAMS)`, or raise `command_timeout` above `ceil(cameras ÷ 9) × TIMEOUT` with some headroom.
- **Other fixed counts assume nine cameras** (derived):
  - `FLEET_STALE_MIN = 5` and `FLEET_MISS_MIN = 5` in `cam_health.py` are commented as a majority, but they are counts, not fractions. With twelve cameras, five is no longer a majority, so the fleet-level indicators fire on a smaller share of the fleet.
  - The all-down summary in `cam_health.py` is the fixed text `"ALL 9 cameras OFFLINE"`.
  - `CO_CHANGE_MIN = 3` in `cam_motion.py` is also a count. With more cameras, more of one camera's scene changes happen within ±180 s of changes on two other cameras and get discarded as global. Fewer localized changes survive.
- **`cam_motion.py`'s co-change rejection loop is quadratic. This is a known open issue in the shipped code.** The loop reads the per-camera visual-change logs that `cam_vision.py` writes and trims.
  - **Log size:** each log gets at most one entry per 120 s poll and keeps `KEEP_HOURS = 48`, so it holds at most about 1,440 entries (`L ≤ ~1,440`).
  - **Cost:** for every entry in a camera's own `log`, the loop scans every other camera's `log` plus its `merged` stamps (the one-frame spike stamps `cam_vision.py` moved out of `log`; `seen_log` in the code) with `any()`. A merged stamp was a log entry first and is pruned the same way, so each combined list still holds at most about 1,440 entries. That is up to `cameras × (cameras − 1) × L²` comparisons: 149 M for nine cameras at `L = 1,440`, and 1.83× that for twelve cameras (derived).
  - **Worst case:** at `L = 1,440`, with every camera changing on every sample (possible), the loop took 7.6–7.7 s on the reference host (synthetic logs, measured 2026-09-14). The same case took 1.5–2.3 s on a laptop. The theoretical limit, where no changes coincide (which cannot happen at that density), took about twice as long on the laptop, 3.1–4.7 s (measured on a laptop, 2026-09-14). Halving `L` quarters the cost (derived).
  - **Cost on 2026-09-14:** the reference fleet's logs held 1–28 entries per camera, and the loop took about 2 ms on the reference host (measured on the reference fleet, 2026-09-14). The cost grows with visually busy cameras. The loop has no time limit of its own and shares `cam_motion.py`'s 60 s `command_timeout` with the recorder queries.
  - **Possible fix:** the logs are already sorted before the loop, so a `bisect` window test gives identical output. On a laptop it was 206× faster in the possible worst case and 492× faster at the theoretical limit, with identical output on the live state as well (measured on a laptop, 2026-09-14).

  To measure your own logs, do not run the script by hand: that is a real poll and rewrites `/config/.cam_motion_state.json`, including the host-down identity (§9.5). This snippet only reads:

  ```sh
  python3 - <<'PY'
  import json, time
  vs = json.load(open("/config/.cam_vision_state.json"))
  logs = {c: sorted(v["log"]) for c, v in vs.items() if isinstance(v, dict) and "log" in v}
  seen = {c: sorted(logs[c] + [t for t in (vs[c].get("merged") or [])
                               if isinstance(t, (int, float)) and not isinstance(t, bool)])
          for c in logs}
  print("entries per camera:", sorted(len(l) for l in logs.values()))
  t = time.perf_counter()
  for cam, mine in logs.items():
      for ts in mine:
          sum(1 for c2, o in seen.items() if c2 != cam and any(abs(t2 - ts) <= 180.0 for t2 in o))
  print("co-change loop: %.4f s" % (time.perf_counter() - t))
  PY
  ```

  Run it anywhere that has both `/config` and `python3` (measure on your box).
- **State-file writes grow with cameras and with door traffic.**
  - **Vision state:** `cam_vision.py` rewrites `/config/.cam_vision_state.json` on every poll: 43,965 B for nine cameras, about 4.9 KB per camera, of which about 1.9 KB is the duplicate `frame` key (§9.4; per-camera figures derived). Both grow in proportion to the camera count.
  - **Door record:** `cam_flap.py` rewrites `/config/.cam_flap_door_state.json` atomically on every poll that reaches `update_rolling`, up to 144 times a day (§9.6). Its size depends on door traffic, not camera count, and is capped by the 7-day `DOOR_ROLLING_D` retention. The every-poll rewrite also keeps the file's modification time fresh, and `cam_motion.py` relies on that: it ignores a record older than `DOOR_STATE_MAX_AGE_MIN = 45` minutes. A write-only-on-change change would have to keep that freshness signal.
  - **Door matching:** `judge_doors` compares every door opening with every motion line. The busiest 60,000-line window of a 51.4 h engine log held 7 door openings and 23 motion lines (measured on the reference fleet, 2026-09-14), so this cost is negligible.

### 9.9 Known open efficiency issues

None of these is fixed in the shipped code, except where an item says so. Figures are the ones established above.

1. **Duplicate snapshot probing** (`cam_health.py`, `cam_vision.py`; §9.2). **Fixed:** `cam_vision.py` analyses the frames `cam_health.py` leaves in `/dev/shm/cam_snap/`, so the fleet needs 6,480 `takePicture` requests a day instead of 12,960 (derived). It fetches for itself only while those frames are missing or stale.
2. **Probers not offset** (`ha/packages/cam_health.yaml`, `ha/packages/cam_vision.yaml`; §9.2). Moot while the frames are shared: one sensor probes, one wave of 9 per cycle. The two schedules still run in phase, so while `cam_vision.py` fetches for itself with `cam_health.py` still probing, the engine receives 18 near-simultaneous requests each cycle.
3. **Fixed pool size** (`cam_health.py`; §9.8). `ThreadPoolExecutor(max_workers=9)` is a literal. A tenth camera queues behind the pool, and the worst case becomes 2 × `TIMEOUT` = 30 s, exactly `command_timeout` (derived).
4. **No wall-clock deadline on fetches** (`cam_health.py`, `cam_vision.py`, `cam_flap.py`; §9.3). The `urlopen` timeouts apply per socket operation. A slow-but-steady response is not cut off at the timeout and can run past `command_timeout`.
5. **No runtime bound in `cam_motion.py`** (§9.5). `QUERY_TIMEOUT_S` is only a SQLite lock wait. No progress handler or other statement bound exists, so `command_timeout: 60` is the only ceiling, and Home Assistant does not stop an over-limit run. `sql`, `ev_sql` and `gap_sql` measured about 0.13 s (2026-09-14), `sql`, `ctx_sql` and `ev_sql` 0.168 s (2026-12-01), and a full gap-cache rescan about 5.1 s, so the risk is latent on the reference fleet.
6. **Quadratic co-change loop** (`cam_motion.py`; §9.8). Each entry in a camera's own `log` rescans every other camera's full vision log (`log` plus `merged`). That was about 2 ms on 2026-09-14, but 7.6–7.7 s on the reference host at the reachable 1,440-entry cap. A `bisect` window test over the already-sorted logs gives identical output.
7. **No lower bound on `sql`'s history read** (`cam_motion.py`; §9.5). Every poll fetches every retained row of the nine motion entities older than the ~62-day `ev_sql` window to compute nine maxima. On 2026-09-14, before that upper bound, that was 10,906 rows in 0.023–0.027 s; after a year of retention it would be about 5–14× that, depending on the motion rate (derived; §9.5). On 2026-12-01 the bounded form took 0.038 s (measured on the reference fleet).
8. **Full vision-state rewrite with a duplicate key** (`cam_vision.py`; §9.4, §9.6). The ~44 KB state file is rewritten in full (to a temp file, then renamed) on every 120 s run: about 32 MB/day (derived). 40 % of it is the per-camera `frame` key, which duplicates `frames[mode][0]`: about 12.5 MB/day (derived).
9. **Door record rewritten on every poll** (`cam_flap.py`; §9.8, minor). The whole record is rewritten even when no new trip was judged, about 0.56 MB/day at the measured size (derived). Any fix must keep the file's modification time fresh for `cam_motion.py`.
10. **`ages_min` recorder rows** (`ha/packages/cam_health.yaml`; §9.6). **Fixed 2026-12-01:** the attribute is gone, and the stalled-monitor card computes the ages when it is sent. The `now()`-derived attribute on `binary_sensor.camera_monitor_stalled` wrote 1,869 rows in 24 h, 59 % of the stack's 3,158 (measured on the reference fleet, 2026-09-14), and about 1,840 or 2,550–2,570 a day depending on the poll phase, which every start and every `command_line` or YAML reload re-draws (measured on the reference fleet, 2026-11-21 → 2026-12-01). The `summary` and `blind` copies on the vision binary and the `summary` copy on the motion-stale binary, about 135 rows a day on the 2026-09-14 figures (87 and 48; §9.6), were removed at the same time.
11. **Unread per-poll vision attributes** (`cam_vision.py`, `ha/packages/cam_vision.yaml`; §9.6). `max_norm_diff` and `hours_since_visual` change on every poll and nothing reads them. They force 720 rows and 1.09 MB/day of attribute JSON, 71 % of the stack's attribute bytes.

### 9.10 Quick performance checklist

1. **Probe load.** In `sensor.camera_flap_rate`, each `probe_counts` value should be close to `span_min ÷ PROBE_INTERVAL_MIN × PROBERS`. As shipped (`PROBERS = 1`, `PROBE_INTERVAL_MIN = 2`), that is half of `span_min`; it only reaches 180 when the log slice fills `WINDOW_MIN`. While two sensors probed (`PROBERS = 2`), `span_min` was 338 and every camera's count was 338–339 (measured on the reference fleet, 2026-09-14). Counts well above the expected value mean extra snapshot pulls, for example from dashboards, or `cam_vision.py` fetching for itself (its `summary` then says so). Once the expected count reaches 10 (a `span_min` of 20 min or more as shipped), a camera below 75 % of the expected value appears in `probe_shortfall`; over a shorter span, as just after a log rotation, the list stays empty however low a count is.
2. **Runtime.**
   - `cam_health.py` and `cam_flap.py` are limited only by network timeouts, which apply per socket operation: `cam_health.py` 15 s; `cam_flap.py` 45 s on the log fetch, after up to two 10 s Supervisor info requests. `cam_vision.py` normally makes no network request: it reads the frames `cam_health.py` left in `/dev/shm/cam_snap/`, first waiting up to `SPOOL_WAIT_S` = 32 s when the `CYCLE` marker is 90–300 s old. Its 12 s per-socket-operation `TIMEOUT` applies only to the fetches it makes for itself when the marker is missing or older than 300 s, which can follow that wait (§9.3).
   - `cam_motion.py` has no limit on its own work. `QUERY_TIMEOUT_S = 20` is sqlite3's lock-wait timeout, not a statement timeout. Home Assistant 2026.10 does not kill a command that passes `command_timeout`; it publishes `unknown` and the script runs on, its output discarded. So `cam_motion.py` and `cam_vision.py` check their own run time when they write state: a run still going at 55 s keeps the previous host-down identity, `last_stale`, `last_proven` and blind episode, and exits without output. No progress handler is installed, and the co-change loop (§9.8) has no CPU limit. Both are known open issues (§9.9).
   - Running a script by hand is a real poll: it updates that script's state (probe streaks, vision baselines, the proof latch, the door record, the fleet-drop latch, the host-down identity, `last_stale`, `last_proven` and the second-camera tier records). `last_stale` and `last_proven` are the base that `stale_added` and `proven_added` are measured against (§9.5). Use the read-only checks in item 3 and §9.8 instead.
3. **`gap_sql` query plan.** `EXPLAIN QUERY PLAN` (§9.5) should show `SEARCH states USING … INDEX ix_states_last_updated_ts`, not `SCAN states`. On the reference fleet it shows `SEARCH states USING COVERING INDEX ix_states_last_updated_ts (last_updated_ts>?)` and takes 0.092–0.099 s over about 76,000 rows in its 24 h window (measured on the reference fleet, 2026-09-14).
4. **Recorder rows.** The reference fleet's monitoring entities wrote 3,158 rows in 24 h, 1,869 of them from `binary_sensor.camera_monitor_stalled` (per-entity figures in §9.6; measured on the reference fleet, 2026-09-14, before `binary_sensor.camera_door_coverage_problem` existed). That binary's count depended on the poll phase: about 1,840 or 2,550–2,570 a day (§9.6). Since 2026-12-01 it, `binary_sensor.camera_vision_monitor_problem` and `binary_sensor.camera_motion_stale` write a row only when their state changes (the stalled binary also once a minute while a monitor is past its bar), so a healthy day comes to about 1,150 rows on the 2026-09-14 figures (derived). If your count is much higher, look for a `now()`-based or finely rounded value added to an attribute. This query is read-only; run it with `sqlite3 -readonly 'file:/config/home-assistant_v2.db?mode=ro'`:

   ```sql
   SELECT m.entity_id, COUNT(*) AS rows_24h
   FROM states s JOIN states_meta m ON s.metadata_id = m.metadata_id
   WHERE m.entity_id IN ('sensor.camera_health', 'sensor.camera_visual_activity',
       'sensor.camera_flap_rate', 'sensor.camera_motion_stale',
       'binary_sensor.cameras_problem', 'binary_sensor.camera_vision_monitor_problem',
       'binary_sensor.camera_motion_stale', 'binary_sensor.cameras_flapping',
       'binary_sensor.camera_monitor_stalled', 'binary_sensor.camera_door_coverage_problem')
     AND s.last_updated_ts > CAST(strftime('%s', 'now') AS REAL) - 86400
   GROUP BY m.entity_id;
   ```
5. **Prober alignment.** The two 120 s sensors should write within a fraction of a second of each other on every cycle (median 0.06 s on the reference fleet, §9.2). This is normal and survives restarts; it is what lets `cam_vision.py` analyse the frames `cam_health.py` has just fetched (§9.2). The engine's burst each cycle is `cameras × PROBERS` (§9.8). Alignment is not a fault. If `sensor.camera_visual_activity`'s `summary` reports `own snapshot requests` while `sensor.camera_health` is running, the shared frames in `/dev/shm/cam_snap/` are missing or stale and the probe load is doubled. Re-check `slow` counts after adding a camera or a prober.
6. **Retention vs corroboration.** `CORROBORATE_LOOKBACK_D = 30` in `cam_motion.py` reads 30 days of motion rows, and the partial-loss test about 62 (48 h + 60 d + 1 h). Home Assistant's default `purge_keep_days` is 10, which silently cuts both windows to 10 days, and the script does not check (§9.5). The fleet motion drop arms only when at least 12 of the previous 14 days (`FLEET_DROP_NEED_DAYS` of `FLEET_DROP_BASE_DAYS`) logged 7 or more onsets in the same clock window, so it needs at least 12 days of retained motion history; with less it can never arm, and it does not say so (`fleet_drop` shows `busy_days` below 12 and `armed: false`, with no `reason`). Check your `recorder:` block. The reference fleet is configured for 548 days, held 58.4, and is not affected (measured on the reference fleet, 2026-09-14).

---

## Quick health checklist

1. **Snapshots** — every camera's webhook `takePicture` returns a fresh JPEG fast; the watchdog reads all healthy.
2. **Live view** — every camera answers WebRTC: ~3 s to first frame on demand (prebuffer off, the default in §1), ~0.1 s only for a camera deliberately prebuffered.
3. **Motion/doorbell** — a real motion event and a doorbell press both land on their HA `binary_sensor`s.
4. **HomeKit** — each camera once in Apple Home; HKSV recording within your iCloud+ tier.
5. **Single client** — the Ring app's Control Center lists only the Scrypted device.
6. **go2rtc** — after any restart, WebRTC still answers (the reload automation ran).
