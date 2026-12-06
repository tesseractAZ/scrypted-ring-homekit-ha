"""PARTIAL-LOSS detector - one pure function, called by cam_motion.py every poll.

THE GAP IT CLOSES. Motion staleness and corroborate() judge only a camera that
has gone completely SILENT. A camera that still fires now and then resets its
staleness clock with every stray event and is never tested, however much it is
missing. Measured 2026-09-29..10-02: one camera dropped to 2 co-fires in 74 of
its best partner's clusters, against 222/690 (32 %) before, while still firing
a few times a day - and no monitor said anything. That catch rested on a
favourable reference (33.7 %, lb 0.30, over 09-15..09-28): the same camera
losing everything from 09-01 or 09-14 is never flagged before it goes stale
(best p x m 4e-6, at lb 0.23).

THE STATISTIC. Cluster every camera's motion onsets (recorder ON rows less
the retained-MQTT replays cam_motion.py drops; see its RETAINED-STATE
REPLAY) with corroborate()'s linkage. For a target T and a partner P:
    baseline  n_B = P's clusters in the baseline window, k_B = those also
              containing T; lb = Wilson 95 % lower bound of k_B / n_B
    recent    n_R = P's clusters in the last RECENT_H hours, k_R = those with T
    tail      = P(X <= k_R),  X ~ Binomial(n_R, lb)
The rate is conditional on P firing, so a quiet week does not move it; only T
dropping out of scenes P still sees does.

A poll HITS for T when some TESTED partner has tail * m < ALPHA (m = eligible
partners, Bonferroni), k_R/n_R <= EFFECT * lb and, when the last NEAR_D days of
the baseline hold >= MIN_NEAR partner clusters, k_R/n_R <= EFFECT_NEAR x that
rate; T's own cluster rate (recent / baseline, per usable hour) is <= OWN_DROP;
and no other tested partner VETOES. Veto (likelihood form): a tested partner
(so n_R >= MIN_RECENT; the VETO_MIN_N = 3 floor never binds below that) whose
co-fires would be improbable if T really were down to
EFFECT * lb - P(X >= k_R | n_R, EFFECT*lb) < VETO_ALPHA - contradicts the
conviction with as few as MIN_RECENT clusters. The earlier power-floor veto
(n_R * lb >= 5) let a partner firing on junk convict healthy cameras in the
low-traffic south group: Poisson junk injected into the real history at
1.0-2.5x a partner's cluster rate latched a flag in 21 of 288 runs, every one
below the old 3x chatty bar (e.g. a 2-partner camera on 5/21 vs 101/106 while
its other partner saw it 5/5 - 5 x 0.89 = 4.45 < 5, so no veto). The
likelihood veto plus CHATTY_X = 2 took that to 0 of 288 with the replay and
the injection grid unchanged. Rebuilt 2026-12-01 over later history (6 junk
sources x 6 rates x 8 starts, 10-27..11-29, 5 days each) and run with five
junk draws, the grid latched 3-6 of 288 per junk draw, every one on a
2-partner camera of the low-traffic group in a quiet spell of its own (own
rate 0.42-0.61 of its reference): junk on either partner convicted it at
1.6-2.0x that partner's usual cluster rate, while the other partner did not
veto: it saw the camera in 3 of its 3 recent clusters, too few to be tested
(n_R < MIN_RECENT), or was tested at 3 of 6 or 4 of 7, where
P(X >= k_R | n_R, EFFECT*lb) was 0.11-0.27, far above VETO_ALPHA.

ELIGIBLE: n_B >= MIN_PRE, k_B >= MIN_HITS, lb >= MIN_RATE (corroborate()'s
floors, PASSED IN by the caller - never restated here). TESTED: also
n_R >= MIN_RECENT, P's recent cluster rate <= CHATTY_X x its baseline rate,
and P not back from its OWN stale silence within the last PARTNER_RETURN_H: a
partner that has just come back fires in a regime of its own (measured: one
camera was flagged 17 h after its best partner returned from a 116 h outage,
on that partner's 1/11, and cleared 2 days later).

POWER IS PUBLISHED, NOT IMPLIED. "testable" means even a TOTAL loss could
reach ALPHA this poll: p0 = min over tested partners of (1-lb)^n_R * m <
ALPHA. Otherwise the camera is "underpowered" (tested, but not even zero
co-fires could convict it) or "untestable" (no tested partner). min_loss is
the smallest loss of the camera's usual co-fires that the most sensitive
partner would convict at its EXPECTED count. Measured by removing whole visit
clusters from the real history (6 cameras x 4 healthy onsets, 6-day horizon):
caught 4/6/14/17/18 of 24 at 50/67/80/90/100 % loss, a night-only loss 1 of 24,
a day-only loss 8 of 24. Losses below ~75 % and losses limited to night or day
are mostly missed (see those figures), slow declines are not detected, and a
total loss is usually paged by staleness first.

CLEARING IS EVIDENCE-BASED. While a camera is flagged, the flagged span (from
the start of the recent window that convicted it) is excluded from its
baseline, so the reference stays what it was at entry. Only the OPEN flag is
excluded: replayed over the recorder, keeping closed spans out as well pulled
a camera's later baselines back into the pre-08-06 activity regime (its only
data left) and raised a new 23-day flag in a healthy period. The cost of
keeping closed spans IN: a return of the same loss is judged against a
reference still diluted by the earlier one, so it can page later, and how
much later is a step in how many days of the earlier loss are left, not a
proportion. Measured 2026-11-25..29: with ~11 of the 27 reference days inside
a loss whose flag had cleared on 11-13, lb was 0.2005 (0.371 over the healthy
fortnight before) and the flag came 94.7 h after the last onset; with that
flag's span kept out of the camera's reference it came at 41.7 h (lb 0.40).
Replayed with the reference starting later, so that 10, 9, 5 or 0 of those
days were left in it, the flag came at 49.7, 46.2, 44.7 or 41.7 h. The step
is where the lower lb lifts the partner clusters a 48 h window needs above
what the busiest partners log: one co-fire a day stayed in the window, and at
lb 0.2005 and m = 2 a window convicts 0, 1 or 2 co-fires only with >= 65, 79
or 90 partner clusters; the two busiest logged 57-82 per 48 h. The flag clears
ONLY when the entry partner (judged against its own frozen entry references;
another tested partner against ITS own when the entry partner cannot re-test)
shows k_R/n_R >= RECOVERED_RATIO x ref AND that many co-fires would be
improbable if the loss were still there: P(X >= k_R | n_R, EFFECT*ref) <
ALPHA_EXIT, where ref = max(lb, lb_clean); and, with the caller's NIGHT input,
no judged day/night band is clearly still missing. That evidence must hold,
with no hit, for EXIT_SPAN_S. The ENTRY test never reads lb_clean or the bands.

  CLEAN REFERENCE. lb over the whole baseline can hold a cleared loss (above:
  0.2005 against 0.371), and an exit judged against it clears a camera still
  missing most of its motion: at 0.2005 the smallest co-fire count that clears
  is 8/40, 10/60, 11/70, 12/80 (15-20 %, against 41.3 % healthy). lb_clean is
  the best Wilson lower bound among the baseline's CLEAN_D-day sub-windows, one
  every CLEAN_STEP_D days, laid out in OBSERVED time (the baseline's own
  exclusions - silences, host gaps, the open flag span - taken out, so no
  sub-window straddles one), that END in the baseline's last CLEAN_RECENT_D
  observed days, meet the eligibility floors, and pass the DILUTION GATE: the
  window's lb is above the Wilson upper bound of the rest of the baseline, so
  the rest is demonstrably lower (it holds a loss) and the window is not just
  the luckiest of several. With the gate a clean bound is always above lb
  (none below it in 184,322 random gate-passing cases), so it sets ref when it
  exists; without a qualifying window there is none and ref = lb, as before.
  RECENT ONLY because the reference is the camera's CURRENT regime: the windows
  reach back far enough to end before a loss that began up to CLEAN_RECENT_D
  days before the baseline's end (the 11-29 flag's began ~2 days before it),
  not to the best week of an older regime. Taking the best of ALL the
  baseline's windows was replayed and rejected: a flag forced on 09-01 got
  0.765 from 08-03..08-06, before its partner's activity fell from ~60 to
  ~10-25 clusters a day, and held a camera at its current normal 518 h
  (deployed rule: 6.5 h); a low-volume partner's thin week (18/28 against
  50/96 overall) held a healthy camera 68 h longer; one unusual high week held
  a genuine recovery to the end of a synthetic run. It is frozen at entry with
  its counts (entry["clean"]) and never recomputed while usable (after ~33
  observed days the lookback horizon would cut its baseline); a flag entered
  without it (by an earlier version) gets it on its first poll, from the same
  baseline - the open flag span keeps that baseline what it was at entry, and
  the replay gives the same value either way - and any recovery span the
  earlier version had started is restarted under it (ok_from reset). Measured
  on the flag open since 11-29: lb_clean 0.3682 (109/255, 11-18..11-25, the
  window ending 2 observed days before the baseline's end; the rest 114/734,
  upper bound 0.183), so the smallest clearing count becomes 11/40, 15/60,
  16/70, 18/80 (22-28 %). Replayed over the real history (10-02..12-04 polls)
  every entry is unchanged and the 09-29..11-11 loss clears 1 h after the
  deployed rule did (11-13, 20/74 against lb_clean 0.342). A persisted-spans
  alternative (closed flag spans kept out of the exit's own baseline) was
  replayed too and rejected: the open flag has no recorded span of its earlier
  loss, so on the live state it gave 0.2148.

  DAY AND NIGHT. With NIGHT (sun.sun below the horizon, oldest change first),
  the reference's partner clusters (the clean sub-window when it sets ref, else
  the whole baseline) and the recent window's are split by cluster start; a
  band is JUDGED when its reference meets the eligibility floors and the recent
  window holds >= BAND_MIN_N partner clusters in it. A judged band holds the
  flag only while its co-fires are improbably FEW for a band back at
  RECOVERED_RATIO x its own lb: P(X <= k | n, RECOVERED_RATIO x lb_band) <
  BAND_ALPHA. It asks whether the band is still missing, not whether it has
  proved its own recovery (the whole window does that): early in a genuine
  recovery the 48 h window's night band still holds a loss night, and healthy
  nights alone ran 18-62 %. Without NIGHT (or with a malformed one, or no band
  reference) the check is off and exit_test says so. Measured from 15 real
  polls (12-02 12Z..12-04 03Z every 3 h, and the last), each with the deployed
  module's state at that poll, with real healthy days (11-12..11-25) appended
  shifted by whole days and the flagged camera thinned: a full recovery (40
  futures, 6 days) cleared in all 40 at 18.5-35 h, 0-2 h after the clean
  reference alone (later in 4); a stricter band rule (each band's k/n >= half
  its lb) held 12 of them longer, 7 by over 6 h, up to 25 h, because a 48 h
  window that still holds a loss night shows 3/24 or 4/26 by night. Back by day
  only (night onsets all dropped; 30 futures, 10 days) the deployed rule
  cleared all 30 at 11.5-37 h, the clean reference alone all 30 at 27.5-63 h,
  with the bands none; with 2 % of night onsets kept, 3 of 30 at 83.5-229.5 h.
  BAND_ALPHA 0.01-0.30 was replayed: 0.20 is the largest that held no full
  recovery more than 2 h past the clean reference alone (0.30: 5.5 h); 0.10
  cleared 6 of those 30 at 60.5-223.5 h, 0.01 all 30. From the last real poll
  only (4 source windows, 10 days; by day only = 2 % of night onsets kept, 3
  seeds a window): back by day only, the deployed rule cleared 12 of 12 runs at
  19.5-44.5 h, the clean reference alone 12 at 43.5-70.5 h, with the bands
  none; a full recovery cleared at 27-40.5 h against the deployed 16.5-30.5 h,
  as without the bands.

  NARROWED VIEW. A camera back at about 30 % of its onsets in every hour (each
  kept with p 0.3; 9-18 % co-fire over the 10 days against a 41 % healthy rate)
  is cleared when a 48 h window happens to run at the 18.4 % bar. From the last
  real poll, 32 futures (4 source windows x 8 seeds), 10 days: the deployed
  rule cleared 31 of 32 (at 29-216 h), the candidate 4 of 32 (at 52-209 h; the
  clean reference alone the same 4, one of them 2.5 h sooner). With 12 thinning
  draws of the same 4 windows the candidate cleared 1 of 12 (198.5 h), the
  deployed rule all 12 (32-220 h).

  WHAT "RECOVERED" STILL ADMITS. RECOVERED_RATIO x ref is about 45 % of a
  healthy point rate (0.5 x 0.368 = 0.184 against 41.3 %), so a camera back at
  about half its healthy co-fire rate sits at the bar by design and clears on a
  favourable 48 h window (each onset kept with p 0.5, 20-25 %: 12 of 12 runs,
  at 46-216.5 h; the deployed rule 26.5-56 h). Judging the exit as "improbable
  if still at half its reference" held 11 of the 12 but put the bar within
  noise of a camera's normal whenever ref is even modestly high, and nothing
  else ends a flag: the 09-01 forced flag cleared at 418 h instead of 6.5 h,
  an unusual-week fleet never (one seed of three), a flag set on a healthy
  camera whose entry partner logs ~9 clusters per 48 h at 196.5 h instead of
  115 h. RECOVERED_RATIO 0.67 still cleared 10 of the 12. A 24 h exit window
  cleared full recoveries sooner (20.5-31 h) but took 60.5 h on the 09-01 flag
  and 173 h on the low-volume one (fewer clusters). None was adopted.

There is no time-based exit: the earlier design cleared a persistent loss as "absorbed"
after ~2-3 weeks once the loss had become its own baseline (a continued 90 %
loss of the camera above would have cleared ~10-18 and been invisible to every
monitor after). A camera that stays low stays flagged; the caller's
acknowledge list is the only way to silence it. A camera that goes STALE
leaves the set at once (reason "stale" - staleness and its proof outrank this)
but its flag stays DORMANT: the flagged span stays out of its baseline, so on
return it is judged on clusters after its silence against the reference it was
convicted on. A fresh hit span re-enters with the SAME since (reason
"resumed": no second page, an ack still matches); recovery evidence held for
EXIT_SPAN_S forgets the reference. Holding the flag itself through the silence
would re-flag every camera back from a total outage until a partner could
re-test it (~40-46 h on both real outages).

PERSISTENCE IS TIME, NOT POLLS. Enter when hits have run continuously for
ENTER_SPAN_S; exit when recovery evidence has for EXIT_SPAN_S. Every HA
restart, reload and forced update_entity adds a poll, so "2 polls" could be
two polls seconds apart over identical data. POLL_JITTER_S absorbs the jitter
of the 30-min schedule's own clock readings.

EVIDENCE TIMES ARE PUBLISHED, NOT INTERPRETED. For a camera that is flagged or
in a hit run - and only then, so the payload stays bounded - the detail carries
own_recent (the start of each of the camera's own motion clusters in the recent
window) and cofire_recent (the camera's own first detection in each recent
cluster of cofire_partner that contained it; clusters counted by their start,
as k_R is), epoch ints, newest last, at most EVIDENCE_MAX each, with the full
counts in own_recent_n / cofire_recent_n. cofire_partner is the best tested
partner - the one whose recent/baseline counts the detail reports - else (no
partner tested) the one judging recovery, else the entry partner. Measured
2026-10-03: a camera convicted at ~90 % loss still fired only on close
approaches (a mail carrier, door openings), all 13:00-17:00 local, so a
doorstep walk test or a door trip passed under the loss. The times show the
reader when the camera still works; no cause is inferred from them - a time
window and a zone or range restriction fitted that case equally.
len(cofire_recent) before the cap is that partner's k_R by construction, and
every co-fire time is also one of own_recent's: the cluster START can be
another camera's event minutes earlier (up to 492 s, a different local hour on
96 of 4,219 entries in a 30-min replay of the real history), and a camera event
within LINK_S before that start would have chained into the cluster, so the
camera's first event in it also starts one of its own clusters.

Pure: no I/O, no clock, no globals mutated. Deterministic for given inputs.
"""
import bisect
import math

RECENT_H = 48.0
BASE_D = 27.0
MAX_LOOKBACK_D = 60.0
MIN_RECENT = 5            # partner clusters in the recent window
CHATTY_X = 2.0            # partner recent clusters/h vs baseline clusters/h
ALPHA = 1e-6              # per camera-poll, after x m
EFFECT = 0.33             # recent rate <= this fraction of lb
VETO_MIN_N = 3            # a vetoing partner needs this many recent clusters (moot: a
                          # vetoing partner is TESTED, so n_R >= MIN_RECENT already)...
VETO_ALPHA = 0.01         # ...and P(its co-fires | T at EFFECT*lb) below this
ENTER_SPAN_S = 1800.0     # hits must have run this long
EXIT_SPAN_S = 6 * 3600.0  # recovery evidence must have held this long
POLL_JITTER_S = 120.0     # tolerance on both spans for the poll clock
ALPHA_EXIT = 1e-2         # recovery: P(co-fires | loss still there) below this
NEAR_D = 7.0              # the last week of the baseline...
MIN_NEAR = 10             # ...if it holds this many partner clusters...
EFFECT_NEAR = 0.5         # ...must also show recent <= this x its rate
OWN_DROP = 0.67           # T's own cluster rate, recent / baseline, must be <= this
RECOVERED_RATIO = 0.5     # recovery: recent rate >= this x the reference lb
PARTNER_RETURN_H = 48.0   # a partner back from its own stale silence sits out this long
CLEAN_D = 7.0             # exit reference: sub-windows of the baseline this long...
CLEAN_STEP_D = 1.0        # ...one every this many days...
CLEAN_RECENT_D = 4.0      # ...ending in the baseline's last this many observed days...
CLEAN_GATE = True         # ...whose lb beats the rest of the baseline's upper bound
BAND_MIN_N = 5            # a day/night band is judged on this many recent partner clusters...
BAND_ALPHA = 0.20         # ...and holds the flag only when its co-fires are this improbable at half its lb

PARAMS = dict(RECENT_H=RECENT_H, BASE_D=BASE_D, MAX_LOOKBACK_D=MAX_LOOKBACK_D,
              MIN_RECENT=MIN_RECENT, CHATTY_X=CHATTY_X, ALPHA=ALPHA, EFFECT=EFFECT,
              VETO_MIN_N=VETO_MIN_N, VETO_ALPHA=VETO_ALPHA,
              ENTER_SPAN_S=ENTER_SPAN_S, EXIT_SPAN_S=EXIT_SPAN_S,
              POLL_JITTER_S=POLL_JITTER_S, ALPHA_EXIT=ALPHA_EXIT,
              RECOVERED_RATIO=RECOVERED_RATIO, OWN_DROP=OWN_DROP,
              NEAR_D=NEAR_D, MIN_NEAR=MIN_NEAR, EFFECT_NEAR=EFFECT_NEAR,
              PARTNER_RETURN_H=PARTNER_RETURN_H, CLEAN_D=CLEAN_D,
              CLEAN_STEP_D=CLEAN_STEP_D, CLEAN_RECENT_D=CLEAN_RECENT_D,
              CLEAN_GATE=CLEAN_GATE, BAND_MIN_N=BAND_MIN_N, BAND_ALPHA=BAND_ALPHA)

# Evidence times per list (own_recent, cofire_recent): 24 + 24 epoch ints are
# ~0.6 KB per camera, published only for a flagged or hit-run camera.
EVIDENCE_MAX = 24

# Supplied by the caller (cam_motion.partial_shared()) so this module cannot
# drift from the co-firing test it reuses: the cluster linkage, the three
# eligibility floors, the Wilson bound and every camera's staleness window.
SHARED_KEYS = ("LINK_S", "MIN_PRE", "MIN_HITS", "MIN_RATE", "STALE_HOURS", "wilson")
# Optional, also in `shared`: NIGHT = [[ts, night], ...], the sun's state changes
# (night = below the horizon), oldest first. Without it (or when malformed) the
# exit's day/night check is off and exit_test says so; nothing else uses it.


def lookback_s(p=None):
    """How far back the caller must fetch motion rows (and recorder gaps)."""
    P = dict(PARAMS)
    P.update(p or {})
    return float(P["RECENT_H"]) * 3600.0 + float(P["MAX_LOOKBACK_D"]) * 86400.0 + 3600.0


def binom_cdf(k, n, p):
    """P(X <= k), X ~ Binomial(n, p). Exact, summed in log space."""
    if k < 0:
        return 0.0
    if k >= n or p <= 0.0:
        return 1.0
    if p >= 1.0:
        return 0.0
    lp, lq, lg = math.log(p), math.log1p(-p), math.lgamma
    terms = [lg(n + 1) - lg(i + 1) - lg(n - i + 1) + i * lp + (n - i) * lq
             for i in range(k + 1)]
    top = max(terms)
    return min(1.0, math.exp(top) * sum(math.exp(t - top) for t in terms))


def binom_sf(k, n, p):
    """P(X >= k), X ~ Binomial(n, p). Exact, summed in log space (the small
    upper tail is never computed as 1 - cdf, which loses it to rounding)."""
    if k <= 0:
        return 1.0
    if k > n or p <= 0.0:
        return 0.0
    if p >= 1.0:
        return 1.0
    lp, lq, lg = math.log(p), math.log1p(-p), math.lgamma
    terms = [lg(n + 1) - lg(i + 1) - lg(n - i + 1) + i * lp + (n - i) * lq
             for i in range(k, n + 1)]
    top = max(terms)
    return min(1.0, math.exp(top) * sum(math.exp(t - top) for t in terms))


def _max_convictable_k(n, lb, m, alpha, cap_rate):
    """Largest k whose lower tail * m < alpha with k/n <= cap_rate; None if none."""
    if n <= 0 or lb <= 0.0 or lb >= 1.0:
        return None
    lq = math.log1p(-lb)
    ratio = lb / (1.0 - lb)
    logpmf = n * lq                       # P(X = 0)
    cdf, best = 0.0, None
    for k in range(0, n + 1):
        if k > 0:
            logpmf += math.log((n - k + 1) / float(k) * ratio)
        cdf += math.exp(logpmf)
        if cdf * m >= alpha or k / float(n) > cap_rate:
            break
        best = k
    return best


def _clusters(events, link_s):
    """sorted [(ts, cam)] -> [[start, end, set(cams)]] chained within link_s."""
    out = []
    for t, c in events:
        if out and t - out[-1][1] <= link_s:
            out[-1][1] = t
            out[-1][2].add(c)
        else:
            out.append([t, t, {c}])
    return out


def _merge(spans):
    out = []
    for a, b in sorted([float(x), float(y)] for x, y in spans if y > x):
        if out and a <= out[-1][1]:
            out[-1][1] = max(out[-1][1], b)
        else:
            out.append([a, b])
    return out


def _measure(spans, a, b):
    """Length of [a, b] covered by merged spans."""
    return sum(max(0.0, min(b, y) - max(a, x)) for x, y in spans)


def _inside(spans, t):
    return any(x < t < y for x, y in spans)


def _back(excl, limit, end, need):
    """The start s >= limit such that [s, end] holds `need` s of time outside
    excl, or `limit` when there is not that much."""
    if (end - limit) - _measure(excl, limit, end) <= need:
        return limit
    lo, hi = limit, end
    for _ in range(60):
        mid = (lo + hi) / 2.0
        if (end - mid) - _measure(excl, mid, end) > need:
            lo = mid
        else:
            hi = mid
    return hi


def _evidence(cam, own_ts, cl, start, link, partner):
    """cam's own recent detections (the start of each of its own clusters from
    `start` on) and its recent co-fires with `partner` (cam's own first detection
    in each settled joint cluster that STARTS from `start` on, as k_R counts
    them), epoch ints, newest last, at most EVIDENCE_MAX each. Own clusters may
    still be open (a detection is a fact once it happened); the co-fires come
    from the settled clusters the test itself counts. own_ts is in time order."""
    own = [int(a) for a, _, _ in _clusters([(t, cam) for t in own_ts if t >= start], link)]
    # Listed at cam's OWN event, not the cluster start (often the partner's,
    # minutes earlier): `cam in s` puts one of own_ts in [a, b].
    co = [int(own_ts[bisect.bisect_left(own_ts, a)]) for a, _, s in cl
          if a >= start and cam in s and partner in s]
    return {"own_recent": own[-EVIDENCE_MAX:], "own_recent_n": len(own),
            "cofire_partner": partner, "cofire_recent": co[-EVIDENCE_MAX:],
            "cofire_recent_n": len(co)}


def _night_of(v):
    """The caller's optional NIGHT input ([[ts, night], ...], oldest first) ->
    a function t -> "night" | "day" | None (None before the first change), or
    None when the input is absent or malformed (one bad row voids it all: a band
    assigned from half a list would be worse than no band check)."""
    if not isinstance(v, (list, tuple)) or not v:
        return None
    ts, fl = [], []
    for row in v:
        if not isinstance(row, (list, tuple)) or len(row) != 2 \
                or _num(row[0]) is None or not isinstance(row[1], bool):
            return None
        if ts and _num(row[0]) < ts[-1]:
            return None
        ts.append(_num(row[0]))
        fl.append(row[1])

    def band(t):
        i = bisect.bisect_right(ts, t) - 1
        return None if i < 0 else ("night" if fl[i] else "day")
    return band


def _bands(pts):
    """[(x, cofire, band)] -> {"day": [k, n], "night": [k, n]}."""
    out = {"day": [0, 0], "night": [0, 0]}
    for _, c, b in pts:
        if b in out:
            out[b][0] += c
            out[b][1] += 1
    return out


def _clean_ref(cl, T, q, b_start, b_end, excl, excl_b, flag_spans, shared, P, band_of,
               lb_ref):
    """The exit's CLEAN REFERENCE for target T and partner q: the best Wilson lb
    over sub-windows CLEAN_D long, one every CLEAN_STEP_D, of the baseline the
    main loop counts (the same clusters: from b_start, before b_end, outside the
    open flag span, T's clusters kept in unobserved time), laid out in OBSERVED
    time (excl_b taken out), so a sub-window never straddles a silence, a hole or
    the open flag span. A sub-window counts only when it ENDS in the baseline's
    last CLEAN_RECENT_D observed days, meets the eligibility floors (MIN_PRE
    clusters, MIN_HITS co-fires) and passes the dilution gate (its lb above the
    Wilson upper bound of the baseline's other clusters). Returns {"lb", "base": [k, n],
    "day": [k, n], "night": [k, n]}: lb/base None when no sub-window qualifies
    or the baseline is shorter than CLEAN_D; day/night are the band counts of
    the reference the exit is judged against (the best sub-window when its lb
    beats lb_ref, else the whole baseline), None without a NIGHT input."""
    W = float(P["CLEAN_D"]) * 86400.0
    step = max(3600.0, float(P["CLEAN_STEP_D"]) * 86400.0)
    recent = float(P["CLEAN_RECENT_D"]) * 86400.0
    span = (b_end - b_start) - _measure(excl_b, b_start, b_end)
    pts = []
    for a, _, s in cl:
        if a < b_start or a >= b_end or q not in s or _inside(flag_spans, a):
            continue
        if T not in s and _inside(excl, a):
            continue
        pts.append(((a - b_start) - _measure(excl_b, b_start, a), T in s,
                    band_of(a) if band_of else None))
    best = None
    if W > 0.0 and span >= W:
        xs = [x for x, _, _ in pts]
        ends = [span - i * step for i in range(int((span - W) // step) + 1)
                if i * step <= recent + 1e-6]
        if ends[-1] - W > 1e-6 and span - W <= recent + 1e-6:
            ends.append(W)              # the window that starts at the baseline's start
        wilson = shared["wilson"]
        k_all, n_all = sum(1 for _, c, _ in pts if c), len(pts)
        for e in ends:
            lo, hi = bisect.bisect_left(xs, e - W), bisect.bisect_left(xs, e)
            n = hi - lo
            k = sum(1 for _, c, _ in pts[lo:hi] if c)
            if n < shared["MIN_PRE"] or k < shared["MIN_HITS"]:
                continue
            lb = wilson(k, n)
            # The rest of the baseline must be demonstrably LOWER (its Wilson upper
            # bound, 1 - lb of the complement, below this window's lb): only then
            # does the window show a reference diluted by a loss rather than noise.
            if P["CLEAN_GATE"] and lb <= 1.0 - wilson((n_all - n) - (k_all - k), n_all - n):
                continue
            if best is None or lb > best[0]:
                best = (lb, k, n, lo, hi)
    out = {"lb": round(best[0], 4) if best else None,
           "base": [best[1], best[2]] if best else None, "day": None, "night": None}
    if band_of:
        use = pts[best[3]:best[4]] if best and round(best[0], 4) > lb_ref else pts
        out.update(_bands(use))
    return out


def _clean_ok(c, need_bands):
    """A stored clean reference is usable as it is (else it is recomputed)."""
    if not isinstance(c, dict) or "lb" not in c:
        return False
    lb = c["lb"]
    if lb is not None and not (_num(lb) is not None and 0.0 < _num(lb) < 1.0):
        return False
    for b in ("day", "night"):
        v = c.get(b)
        if v is None:
            if need_bands:
                return False
            continue
        if not (isinstance(v, list) and len(v) == 2 and all(
                isinstance(x, int) and not isinstance(x, bool) and x >= 0 for x in v)
                and v[0] <= v[1]):
            return False
    return True


def _recent_bands(cl, T, q, start, excl, band_of):
    """Partner q's recent clusters (from `start` on) split by band, counted as the
    main loop counts k_R / n_R; clusters before the first NIGHT row are left out."""
    pts = [(0.0, T in s, band_of(a)) for a, _, s in cl
           if a >= start and q in s and not (T not in s and _inside(excl, a))]
    return _bands(pts)


def _band_check(ref, rec, shared, P):
    """Day/night recovery check. ref / rec: {"day": [k, n], "night": [k, n]}
    (reference, recent window). A band is JUDGED when its reference meets the
    eligibility floors (the camera demonstrably co-fires with this partner in
    it) and the recent window holds BAND_MIN_N partner clusters in it. A judged
    band FAILS only when its recent co-fires are improbably few for a band back
    at RECOVERED_RATIO x its own reference lb: P(X <= k | n, RECOVERED_RATIO x
    lb_band) < BAND_ALPHA. It asks whether that band is still missing, not
    whether it has proved its recovery on its own (the whole window does that):
    a band's 48 h share also holds loss-time clusters early in a recovery and
    healthy nights alone ran 18-62 %. -> (ok, info)."""
    if not ref or not rec or ref.get("day") is None or ref.get("night") is None:
        return True, None
    ok, info = True, {}
    for b in ("day", "night"):
        kr, nr = ref[b]
        k, n = rec[b]
        lbb = shared["wilson"](kr, nr)
        judged = (nr >= shared["MIN_PRE"] and kr >= shared["MIN_HITS"]
                  and lbb >= shared["MIN_RATE"] and n >= P["BAND_MIN_N"])
        if judged and binom_cdf(k, n, P["RECOVERED_RATIO"] * lbb) < P["BAND_ALPHA"]:
            ok = False
        info[b] = "%d/%d%s" % (k, n, "" if judged else " (not judged)")
        info[b + "_lb"] = round(lbb, 3)
    return ok, info


def _fmt_p(x):
    return float("%.2g" % x)


def _num(v):
    """A finite real number, or None (bools, NaN, strings and junk are None)."""
    if isinstance(v, bool) or not isinstance(v, (int, float)) or v != v \
            or v in (float("inf"), float("-inf")):
        return None
    return float(v)


def _clean_state(st):
    """One camera's stored state, every field validated on its own."""
    st = st if isinstance(st, dict) else {}
    out = {k: _num(st.get(k)) for k in ("hit_from", "since", "ok_from", "held_from")}
    entry = st.get("entry")
    if not (isinstance(entry, dict) and isinstance(entry.get("partner"), str)
            and _num(entry.get("lb")) is not None and 0.0 < _num(entry.get("lb")) < 1.0):
        entry = None
    if out["since"] is None or entry is None:
        # A flag is only meaningful with the reference it was convicted
        # against; without one there is nothing to judge a recovery by.
        out["since"], entry, out["ok_from"], out["held_from"] = None, None, None, None
    out["entry"] = entry
    out["dormant"] = st.get("dormant") is True and out["since"] is not None
    return out


def _check_shared(shared):
    if not isinstance(shared, dict) or any(k not in shared for k in SHARED_KEYS):
        raise ValueError("shared constants missing: %s" % ", ".join(
            k for k in SHARED_KEYS if not isinstance(shared, dict) or k not in shared))
    return shared


def _windows(shared, cams):
    win = shared["STALE_HOURS"]
    missing = [c for c in cams if not isinstance(win, dict) or _num(win.get(c)) is None]
    if missing:
        raise ValueError("no staleness window for %s" % ", ".join(missing))
    return {c: float(win[c]) * 3600.0 for c in cams}


def evaluate(events, now, state=None, cams=None, stale_now=None, gaps=(), shared=None,
             p=None):
    """One poll of the partial-loss detector.

    events     [(ts, cam)] motion onsets (cam_motion.py's motion_onsets(): ON
               rows less retained-MQTT replays) covering at least
               lookback_s() before now (extra rows are ignored)
    now        poll time (epoch s)
    state      the dict this function returned on the previous poll, or None
    cams       camera stems to judge (default: every camera seen in events)
    stale_now  the cameras the caller's staleness rule calls stale right now;
               if None it is derived here from the same windows
    gaps       [(a, b)] recorder holes (no rows for any entity): unobserved
    shared     REQUIRED: {LINK_S, MIN_PRE, MIN_HITS, MIN_RATE, STALE_HOURS
               {cam: h}, wilson} from cam_motion (see SHARED_KEYS); optional
               NIGHT [[ts, night], ...] for the exit's day/night check
    p          parameter overrides (calibration only)

    Returns (result, new_state). result = {"flagged": [...], "detail": {...},
    "events": [...]}: "flagged" is the latched set (never contains a stale
    camera); "events" lists this poll's transitions as {"cam", "kind":
    "enter"|"exit", "reason", ...}; a flagged or hit-run camera's detail also
    carries the evidence times (see EVIDENCE TIMES). Raises ValueError on
    missing shared input.
    """
    P = dict(PARAMS)
    P.update(p or {})
    state = state if isinstance(state, dict) else {}
    shared = _check_shared(shared)
    R = float(P["RECENT_H"]) * 3600.0
    horizon = now - R - float(P["MAX_LOOKBACK_D"]) * 86400.0
    link = float(shared["LINK_S"])
    wilson = shared["wilson"]
    band_of = _night_of(shared.get("NIGHT"))
    ev = sorted((float(t), c) for t, c in events if horizon - link <= float(t) <= now)
    cams = list(cams) if cams else sorted({c for _, c in ev})
    windows = _windows(shared, cams)
    cl = [x for x in _clusters(ev, link) if x[1] <= now - link]   # settled only
    gap_spans = _merge([[max(float(a), horizon), min(float(b), now)]
                        for a, b in gaps if float(b) > horizon and float(a) < now])
    by_cam = {}
    for t, c in ev:
        by_cam.setdefault(c, []).append(t)

    # Every camera's stale silences (last event -> next, longer than its window
    # once unobserved time is taken out), and when each last came BACK from one.
    silences, returning = {}, set()
    for c in cams:
        sil, prev = [], horizon
        for t in by_cam.get(c, []) + [now]:
            if (t - prev) - _measure(gap_spans, prev, t) > windows[c]:
                sil.append([prev, t])
            prev = t
        silences[c] = sil
        ends = [b for _, b in sil if b < now]
        if ends and now - ends[-1] < float(P["PARTNER_RETURN_H"]) * 3600.0:
            returning.add(c)

    detail, new_state, flagged, transitions = {}, {}, [], []
    for T in cams:
        st = _clean_state(state.get(T))
        since, entry = st["since"], st["entry"]
        hit_from, ok_from, held_from = st["hit_from"], st["ok_from"], st["held_from"]
        sil = silences[T]
        is_stale = (T in stale_now) if stale_now is not None else (
            bool(sil) and sil[-1][1] == now)
        if is_stale or T not in by_cam:
            if since is not None and not st["dormant"]:
                transitions.append({"cam": T, "kind": "exit", "reason": "stale"})
            detail[T] = {"status": "stale" if T in by_cam else "no events in lookback"}
            if since is not None:
                detail[T]["dormant_since"] = int(since)
            # The flag leaves (staleness outranks it) but its reference stays,
            # DORMANT: the flagged span stays out of the baseline, so a loss still
            # there on return is judged against the camera before it.
            new_state[T] = {"hit_from": None, "since": since, "entry": entry, "ok_from": None,
                            "held_from": None, "dormant": since is not None}
            continue
        dormant = st["dormant"]
        excl = _merge(sil + gap_spans)                       # both windows
        # The loss itself is never the reference: while flagged, everything from
        # the start of the window that convicted it is taken out of the BASELINE
        # (not out of the recent window, which judges it).
        flag_spans = [[since - R, now]] if since is not None else []
        excl_b = _merge(excl + flag_spans)
        b_end = now - R
        b_start = _back(excl_b, horizon, b_end, float(P["BASE_D"]) * 86400.0)
        n_start = _back(excl_b, b_start, b_end, float(P["NEAR_D"]) * 86400.0)
        base_h = max(1e-9, (b_end - b_start - _measure(excl_b, b_start, b_end)) / 3600.0)
        rec_h = max(1e-9, (R - _measure(excl, now - R, now)) / 3600.0)
        nB, kB, nR, kR, nN, kN = {}, {}, {}, {}, {}, {}
        own_b = own_r = 0
        for a, b, s in cl:
            if a < b_start:
                continue
            recent = a >= now - R
            if not recent and _inside(flag_spans, a):
                continue
            if T not in s and _inside(excl, a):
                continue
            if recent:
                n, k = nR, kR
                own_r += T in s
            else:
                n, k = nB, kB
                own_b += T in s
            for q in s:
                if q != T:
                    n[q] = n.get(q, 0) + 1
                    if T in s:
                        k[q] = k.get(q, 0) + 1
                    if not recent and n_start <= a < b_end:
                        nN[q] = nN.get(q, 0) + 1
                        if T in s:
                            kN[q] = kN.get(q, 0) + 1
        eligible, tests, best_any, back_now = [], [], None, []
        for q in cams:
            if q == T:
                continue
            n_b, k_b = nB.get(q, 0), kB.get(q, 0)
            n_r, k_r = nR.get(q, 0), kR.get(q, 0)
            lb = wilson(k_b, n_b)
            if best_any is None or lb > best_any[1]:
                best_any = (q, lb)
            if n_b < shared["MIN_PRE"] or k_b < shared["MIN_HITS"] or lb < shared["MIN_RATE"]:
                continue
            eligible.append(q)
            rate_h = n_b / base_h
            activity = (n_r / rec_h) / max(1e-9, rate_h)
            if q in returning:
                back_now.append(q)
                continue
            if n_r < P["MIN_RECENT"] or activity > P["CHATTY_X"]:
                continue
            n_n, k_n = nN.get(q, 0), kN.get(q, 0)
            near = (k_n / float(n_n)) if n_n >= P["MIN_NEAR"] else None
            tests.append({"partner": q, "k_b": k_b, "n_b": n_b, "lb": lb,
                          "k_r": k_r, "n_r": n_r, "near": near, "n_n": n_n,
                          "tail": binom_cdf(k_r, n_r, lb),
                          "ratio": (k_r / float(n_r)) / lb,
                          "activity": activity, "rate_h": rate_h})
        m = len(eligible)
        own_ratio = (own_r / rec_h) / max(1e-9, own_b / base_h) if own_b else None
        own_ok = own_ratio is None or own_ratio <= P["OWN_DROP"]
        passing = [x for x in tests
                   if x["tail"] * m < P["ALPHA"] and x["ratio"] <= P["EFFECT"]
                   and (x["near"] is None
                        or x["k_r"] / float(x["n_r"]) <= P["EFFECT_NEAR"] * x["near"])
                   ] if own_ok else []
        veto = [x for x in tests if passing and x not in passing
                and x["n_r"] >= P["VETO_MIN_N"]
                and binom_sf(x["k_r"], x["n_r"], P["EFFECT"] * x["lb"]) < P["VETO_ALPHA"]]
        hit = bool(passing) and not veto
        tests.sort(key=lambda x: x["tail"])
        best = tests[0] if tests else None
        p0 = min((1.0 - x["lb"]) ** x["n_r"] * m for x in tests) if tests else None
        min_loss = None
        for x in tests:
            cap = P["EFFECT"] * x["lb"]
            if x["near"] is not None:
                cap = min(cap, P["EFFECT_NEAR"] * x["near"])
            kmax = _max_convictable_k(x["n_r"], x["lb"], m, P["ALPHA"], cap)
            if kmax is not None and x["k_b"] > 0:
                loss = max(0.0, 1.0 - kmax / (x["k_b"] / float(x["n_b"]) * x["n_r"]))
                min_loss = loss if min_loss is None else min(min_loss, loss)

        exit_info = None
        if since is None:
            if hit:
                hit_from = now if hit_from is None else hit_from
                if now - hit_from >= P["ENTER_SPAN_S"] - P["POLL_JITTER_S"]:
                    b0 = min(passing, key=lambda x: x["tail"])     # smallest tail
                    since, hit_from, ok_from, held_from = now, None, None, None
                    entry = {"partner": b0["partner"], "lb": round(b0["lb"], 4),
                             "base": [b0["k_b"], b0["n_b"]],
                             "recent": [b0["k_r"], b0["n_r"]],
                             "p": _fmt_p(b0["tail"] * m),
                             "rate_h": round(b0["rate_h"], 4)}
                    # The exit's reference, frozen with the entry bound (see CLEAN
                    # REFERENCE): the conviction itself never reads it.
                    entry["clean"] = _clean_ref(cl, T, b0["partner"], b_start, b_end, excl,
                                                excl_b, flag_spans, shared, P, band_of,
                                                entry["lb"])
                    transitions.append({"cam": T, "kind": "enter", "reason": "hit",
                                        "partner": b0["partner"]})
            else:
                hit_from = None
        else:
            # A flag entered without a clean reference (by an earlier version of
            # this module) gets one now, from the baseline it is judged against
            # while flagged: the same 27 days before since - RECENT_H as at entry
            # (the open flag span is out of it), shorter only once the lookback
            # horizon cuts into it. So does one without day/night counts once the
            # caller passes NIGHT.
            if not _clean_ok(entry.get("clean"), band_of is not None):
                entry = dict(entry)
                entry["clean"] = _clean_ref(cl, T, entry["partner"], b_start, b_end, excl,
                                            excl_b, flag_spans, shared, P, band_of,
                                            float(entry["lb"]))
                # A new reference is a new bar: recovery evidence gathered under the
                # old one (an earlier version's, or one without the bands) does not
                # count toward EXIT_SPAN_S under it.
                ok_from = None
            # Who may judge a recovery: the entry partner against its FROZEN entry
            # references when it can re-test this poll; otherwise each other tested
            # partner against its OWN. Either way the bar is the LARGER of the
            # partner's bound over the whole baseline and its clean reference.
            ep, lb_e, rh_e = entry["partner"], float(entry["lb"]), _num(entry.get("rate_h"))
            n_re, k_re = nR.get(ep, 0), kR.get(ep, 0)
            chatty_e = rh_e is not None and rh_e > 0 and (n_re / rec_h) > P["CHATTY_X"] * rh_e
            if n_re >= P["MIN_RECENT"] and not chatty_e and ep not in returning:
                ce = entry["clean"]
                judges = [{"partner": ep, "k": k_re, "n": n_re, "lb": lb_e, "clean": ce["lb"],
                           "bands": ce}]
            else:
                judges = []
                for x in tests:
                    if x["partner"] == ep:
                        continue
                    c = _clean_ref(cl, T, x["partner"], b_start, b_end, excl, excl_b,
                                   flag_spans, shared, P, band_of, round(x["lb"], 4))
                    judges.append({"partner": x["partner"], "k": x["k_r"], "n": x["n_r"],
                                   "lb": x["lb"], "clean": c["lb"], "bands": c})
            for j in judges:
                j["ref"] = j["lb"] if j["clean"] is None else max(j["lb"], float(j["clean"]))
                rec_b = (_recent_bands(cl, T, j["partner"], now - R, excl, band_of)
                         if band_of else None)
                j["bands_ok"], j["band_info"] = _band_check(j["bands"], rec_b, shared, P)
            recov = [j for j in judges
                     if j["k"] / float(j["n"]) >= P["RECOVERED_RATIO"] * j["ref"]
                     and binom_sf(j["k"], j["n"], P["EFFECT"] * j["ref"]) < P["ALPHA_EXIT"]
                     and j["bands_ok"]]
            if hit or not recov:
                ok_from = None
            else:
                ok_from = now if ok_from is None else ok_from
            held_from = None if judges else (now if held_from is None else held_from)
            if judges:
                j = recov[0] if recov else judges[0]
                exit_info = {"partner": j["partner"], "recent": "%d/%d" % (j["k"], j["n"]),
                             "lb": round(j["lb"], 3),
                             "lb_clean": None if j["clean"] is None else round(j["clean"], 3),
                             "ref": round(j["ref"], 3)}
                if j["band_info"]:
                    exit_info.update(j["band_info"])
                else:
                    exit_info["bands"] = ("off: no day/night input" if band_of is None
                                          else "off: no band reference")
            if dormant:
                # Back from a stale spell: not flagged. A fresh hit span re-enters
                # with the SAME since (no second page, an ack still matches);
                # recovery evidence forgets the reference.
                held_from = None
                hit_from = (now if hit_from is None else hit_from) if hit else None
                if hit_from is not None and now - hit_from >= P["ENTER_SPAN_S"] - P["POLL_JITTER_S"]:
                    dormant, hit_from, ok_from = False, None, None
                    transitions.append({"cam": T, "kind": "enter", "reason": "resumed",
                                        "partner": entry["partner"]})
            if ok_from is not None and now - ok_from >= P["EXIT_SPAN_S"] - P["POLL_JITTER_S"]:
                j = recov[0]
                if not dormant:
                    transitions.append({"cam": T, "kind": "exit", "reason": "recovered",
                                        "partner": j["partner"],
                                        "recent": "%d/%d" % (j["k"], j["n"]),
                                        "lb": round(j["lb"], 3),
                                        "lb_clean": exit_info["lb_clean"],
                                        "ref": exit_info["ref"]})
                since, entry, ok_from, held_from, hit_from = None, None, None, None, None
                dormant = False
        new_state[T] = {"hit_from": hit_from, "since": since, "entry": entry,
                        "ok_from": ok_from, "held_from": held_from, "dormant": dormant}
        if since is not None and not dormant:
            flagged.append(T)
            status = "flagged"
        elif not tests:
            status = "untestable"
        else:
            status = "testable" if p0 < P["ALPHA"] else "underpowered"
        d = {"status": status, "partners": m,
             "own_ratio": round(own_ratio, 2) if own_ratio is not None else None}
        if best:
            d.update({"partner": best["partner"],
                      "recent": "%d/%d" % (best["k_r"], best["n_r"]),
                      "baseline": "%d/%d" % (best["k_b"], best["n_b"]),
                      "lb": round(best["lb"], 3), "p": _fmt_p(min(1.0, best["tail"] * m)),
                      "ratio": round(best["ratio"], 2),
                      "p0": _fmt_p(min(1.0, p0)),
                      "min_loss": round(min_loss, 2) if min_loss is not None else None})
        elif best_any:
            d.update({"best_rate_lb": round(best_any[1], 3), "partner": best_any[0]})
        if back_now:
            d["returning"] = sorted(back_now)
        if veto:
            d["veto"] = veto[0]["partner"]
        if since is not None and dormant:
            d["dormant_since"] = int(since)
            if hit_from is not None:
                d["hit_since"] = int(hit_from)
            if ok_from is not None:
                d["recovering_since"] = int(ok_from)
        elif since is not None:
            d["since"] = int(since)
            d["entry"] = {k: v for k, v in entry.items() if k != "rate_h"}
            if exit_info:
                d["exit_test"] = exit_info
            if ok_from is not None:
                d["recovering_since"] = int(ok_from)
            if held_from is not None:
                d["held_since"] = int(held_from)
        elif hit_from is not None:
            d["hit_since"] = int(hit_from)
        if (since is not None and not dormant) or hit_from is not None:
            # Flagged or in a hit run only (bounded payload). The partner is the
            # best tested one, whose recent/baseline counts this detail reports, so
            # the co-fire list always backs the count printed beside it (the
            # recovery judge differed on 572 of 1,212 real flagged polls); with
            # no partner tested, the judge, else (a held flag) the entry partner.
            co_p = (best["partner"] if best else exit_info["partner"] if exit_info
                    else (entry or {}).get("partner"))
            d.update(_evidence(T, by_cam.get(T, []), cl, now - R, link, co_p))
        d["_tests"] = tests            # full figures for calibration; strip before HA
        detail[T] = d
    return ({"flagged": sorted(flagged), "detail": detail, "events": transitions},
            new_state)
