"""eta.py - estimate the wheels time at a FILLED leg end, for build_legs.py.

A `route` or `chain` end names the airport but the trace never saw the
aircraft get there, so its t_on (t_off) is the last (first) SEEN airborne fix:
Athens to Heraklion reads as a 10-minute flight. This module estimates when the
wheels actually touched (left) the ground, with a 10-90% band, and writes them
NEXT TO the observed times, never over them.

How: every night, from that day's own legs seen ON THE GROUND at an end, hide
the end. Take the last fix H minutes before wheels-on (or the first H minutes
after wheels-off) for several H, note what a filler would know there --
distance to the airport, altitude, ground speed, vertical rate, how far the
track points off the airport, type class -- and the true remaining (elapsed)
time. Fit gradient-boosted models on that (median, and the 10th / 90th
percentiles), and apply them at the real last (first) fix of each filled end.
Training on the same day means wind and season are the day's own.

About a fifth of the airports, chosen by a hash of the code, are held out of
training; the scores on them go into legs_meta.json (`eta`), so every day says
how good its estimates were. Measured on 2026-11-29 the median error was about
1 min, the p90 5-8 min for arrivals 10-90 min out (better for departures),
turboprops about twice that, and the 10-90 band held the truth ~75% of the
time, not 80.

Commercial flights only: an airline callsign (three letters, then a digit) and
an airliner type class. Bizjets and GA fly to and from fields this was not
measured on, and are left without an estimate.

An estimate is dropped when it is more than MAX_HIDDEN_MIN from the seen fix
(beyond what was measured), or when it would put the landing after the same
aircraft's next takeoff (the takeoff before its previous landing).

Needs scikit-learn; build_legs.py runs without estimates when it is missing.
"""
import hashlib, math, re, time

import numpy as np

HORIZONS_MIN = (3, 5, 10, 15, 20, 30, 45, 60, 90)
GS_WINDOW_S = 90            # ground speed / vertical rate over at least this
MAX_HIDDEN_MIN = 120.0      # no estimate further than this from the seen fix
TRAIN_LEGS_MAX = 40_000     # per side; bounds the nightly fit time
HOLDOUT_SHARE = 3 / 16      # of airports, by the first hex digit of md5(code)
MIN_TRAIN_SAMPLES = 5_000   # per side; below it no model, no estimates
GS_KMH_RANGE = (80.0, 1400.0)

AIRLINE_CS = re.compile(r"^[A-Z]{3}[0-9]")
CLASSES = ("narrow", "regional", "wide", "turboprop")
TURBOPROP = {"AT43", "AT44", "AT45", "AT46", "AT72", "AT73", "AT75", "AT76",
             "DH8A", "DH8B", "DH8C", "DH8D", "SF34", "SB20", "JS41", "D328",
             "F50", "E120", "DHC6", "SW4", "L410", "AN24", "AN26", "Y12"}
REGIONAL = {"CRJ1", "CRJ2", "CRJ7", "CRJ9", "CRJX", "E135", "E145", "E45X",
            "E170", "E75L", "E75S", "E190", "E195", "E290", "E295", "BCS1",
            "BCS3", "B712", "RJ85", "RJ1H", "F70", "F100", "AJ27", "SU95"}
WIDE = ("A30", "A31F", "A33", "A34", "A35", "A38", "B74", "B76", "B77", "B78",
        "IL96", "MD11")
NARROW = ("A31", "A32", "A20N", "A21N", "A19N", "B73", "B38M", "B39M", "B3XM",
          "B75", "C919", "MD8", "MD9")
FEATURES = ("d_km", "alt_ft", "gs_kmh", "vs_fpm", "off_deg", "naive_min", "cls")
OUT_COLS = ("t_off_est", "t_off_lo", "t_off_hi", "t_on_est", "t_on_lo", "t_on_hi")


def type_class(t):
    """Airliner class of an ICAO type designator, None for anything else."""
    if not t:
        return None
    if t in TURBOPROP:
        return "turboprop"
    if t in REGIONAL:
        return "regional"
    if t.startswith(WIDE):
        return "wide"
    if t.startswith(NARROW):
        return "narrow"
    return None


def commercial(flight, typ):
    return bool(flight and AIRLINE_CS.match(flight)) and type_class(typ) is not None


def _km(la1, lo1, la2, lo2):
    p1, p2 = math.radians(la1), math.radians(la2)
    a = (math.sin((p2 - p1) / 2) ** 2
         + math.cos(p1) * math.cos(p2) * math.sin(math.radians(lo2 - lo1) / 2) ** 2)
    return 6371 * 2 * math.asin(math.sqrt(min(1.0, a)))


def _bearing(la1, lo1, la2, lo2):
    p1, p2 = math.radians(la1), math.radians(la2)
    dl = math.radians(lo2 - lo1)
    return math.degrees(math.atan2(
        math.sin(dl) * math.cos(p2),
        math.cos(p1) * math.sin(p2) - math.sin(p1) * math.cos(p2) * math.cos(dl))) % 360


def features(t, la, lo, al, i, side, apt, cls):
    """What a filler knows at fix i of one leg's airborne fixes (t in seconds,
    la/lo in degrees), for the arrival or departure end at `apt` (lat, lon).
    None when the speed is not a flight speed."""
    n = len(t)
    if side == "arr":                       # look BACK from the last seen fix
        j = int(np.searchsorted(t, t[i] - GS_WINDOW_S, side="right")) - 1
        a, b = max(min(j, i - 1), 0), i
    else:                                   # look AHEAD from the first seen fix
        j = int(np.searchsorted(t, t[i] + GS_WINDOW_S, side="left"))
        a, b = i, min(max(j, i + 1), n - 1)
    dt = t[b] - t[a]
    if dt <= 0:
        return None
    gs = _km(la[a], lo[a], la[b], lo[b]) / dt * 3600
    if not GS_KMH_RANGE[0] < gs < GS_KMH_RANGE[1]:
        return None
    trk = _bearing(la[a], lo[a], la[b], lo[b])
    want = (_bearing(la[i], lo[i], apt[0], apt[1]) if side == "arr"
            else _bearing(apt[0], apt[1], la[i], lo[i]))
    d = _km(la[i], lo[i], apt[0], apt[1])
    return (d, float(al[i]), gs, (al[b] - al[a]) / dt * 60,
            abs((trk - want + 180) % 360 - 180), d / gs * 60, float(CLASSES.index(cls)))


def _held_out(code):
    return int(hashlib.md5(code.encode()).hexdigest()[0], 16) < HOLDOUT_SHARE * 16


def _model(loss, q=None):
    from sklearn.ensemble import HistGradientBoostingRegressor
    kw = dict(loss=loss, max_iter=300, learning_rate=0.08, max_leaf_nodes=63,
              categorical_features=[FEATURES.index("cls")], early_stopping=False,
              random_state=0)
    if q is not None:
        kw["quantile"] = q
    return HistGradientBoostingRegressor(**kw)


def _airborne(con, pl_path, ids):
    """leg_id -> (t seconds, lat deg, lon deg, alt ft) of its airborne fixes."""
    import pyarrow as pa
    con.register("eta_ids", pa.table({"leg_id": pa.array(sorted(ids), pa.string())}))
    r = con.execute(f"""
        SELECT p.leg_id, p.t, p.lat, p.lon, p.alt FROM '{pl_path}' p
        JOIN eta_ids USING (leg_id) WHERE NOT p.on_ground
        ORDER BY p.leg_id, p.t""").fetchnumpy()
    con.unregister("eta_ids")
    lid = np.asarray(r["leg_id"], dtype=object)
    if not len(lid):
        return {}
    cut = np.flatnonzero(lid[1:] != lid[:-1]) + 1
    starts = np.concatenate(([0], cut))
    ends = np.concatenate((cut, [len(lid)]))
    t = np.asarray(r["t"], dtype=np.float64) / 10.0
    la = np.asarray(r["lat"], dtype=np.float64) / 1e5
    lo = np.asarray(r["lon"], dtype=np.float64) / 1e5
    al = np.asarray(r["alt"], dtype=np.float64)
    return {lid[s]: (t[s:e], la[s:e], lo[s:e], al[s:e]) for s, e in zip(starts, ends)}


def _samples(legs, pts, coords, side):
    """Hide-the-end samples from legs seen on the ground at `side`."""
    X, y, held = [], [], []
    for leg_id, apt_code, cls, wheels_ds in legs:
        p = pts.get(leg_id)
        apt = coords.get(apt_code)
        if p is None or apt is None or len(p[0]) < 3:
            continue
        t, la, lo, al = p
        T = wheels_ds / 10.0
        used = set()
        for h in HORIZONS_MIN:
            if side == "arr":
                i = int(np.searchsorted(t, T - h * 60, side="right")) - 1
                if i < 1:
                    continue
            else:
                i = int(np.searchsorted(t, T + h * 60, side="left"))
                if i >= len(t) - 1:
                    continue
            if i in used:
                continue
            used.add(i)
            f = features(t, la, lo, al, i, side, apt, cls)
            truth = (T - t[i]) / 60 if side == "arr" else (t[i] - T) / 60
            if f is None or truth <= 0:
                continue
            X.append(f); y.append(truth); held.append(_held_out(apt_code))
    return np.array(X), np.array(y), np.array(held, dtype=bool)


def estimate(con, pl_path, legs, coords, log=print):
    """Estimates for the filled ends of `legs`.

    legs: rows with leg_id, icao, flight, type, dep, arr, dep_src, arr_src,
    t_off, t_on (deciseconds, one base per aircraft). coords: ICAO -> (lat, lon).
    Returns ({leg_id: {col: deciseconds}}, meta for legs_meta.json)."""
    t_start = time.time()
    meta = {"model": "HistGradientBoosting median + q10/q90, fitted on this day",
            "holdout": f"airports with md5(code)[0] < {int(HOLDOUT_SHARE * 16):x}",
            "max_hidden_min": MAX_HIDDEN_MIN}
    com = [L for L in legs if commercial(L["flight"], L["type"])]

    # neighbours on the same aircraft bound the estimate
    by_ac = {}
    for L in legs:
        by_ac.setdefault(L["icao"], []).append(L)
    nxt_off, prv_on = {}, {}
    for ls in by_ac.values():
        ls.sort(key=lambda L: L["t_off"])
        for a, b in zip(ls, ls[1:]):
            nxt_off[a["leg_id"]] = b["t_off"]
            prv_on[b["leg_id"]] = a["t_on"]

    out = {}
    for side, wheels, src, apt_col in (("arr", "t_on", "arr_src", "arr"),
                                       ("dep", "t_off", "dep_src", "dep")):
        train = [L for L in com if L[src] == "ground" and L[apt_col] in coords
                 and L["dep"] != L["arr"]]
        train.sort(key=lambda L: hashlib.md5(L["leg_id"].encode()).digest())
        train = train[:TRAIN_LEGS_MAX]
        target = [L for L in com if L[src] in ("route", "chain") and L[apt_col] in coords
                  and L["dep"] != L["arr"]]
        pts = _airborne(con, pl_path, {L["leg_id"] for L in train + target})
        X, y, held = _samples([(L["leg_id"], L[apt_col], type_class(L["type"]), L[wheels])
                               for L in train], pts, coords, side)
        sm = {"train_legs": len(train), "samples": int(len(y)),
              "samples_held_out": int(held.sum()), "targets": len(target)}
        meta[side] = sm
        if (~held).sum() < MIN_TRAIN_SAMPLES or held.sum() == 0:
            sm["skipped"] = "too few training samples"
            log(f"  eta {side}: too few training samples ({len(y)}), no estimates")
            continue
        m = {k: _model(*a).fit(X[~held], y[~held]) for k, a in
             (("est", ("absolute_error",)), ("lo", ("quantile", 0.1)),
              ("hi", ("quantile", 0.9)))}

        # how good, on airports the models never saw
        Xt, yt = X[held], y[held]
        band = (yt >= 10) & (yt <= 90)
        if band.any():
            e = np.abs(m["est"].predict(Xt[band]) - yt[band])
            lo, hi = m["lo"].predict(Xt[band]), m["hi"].predict(Xt[band])
            sm["holdout_10_90min"] = {
                "n": int(band.sum()),
                "median_abs_err_min": round(float(np.median(e)), 2),
                "p90_abs_err_min": round(float(np.quantile(e, 0.9)), 2),
                "band_coverage": round(float(np.mean((yt[band] >= lo) & (yt[band] <= hi))), 3)}

        rows, feats = [], []
        for L in target:
            p = pts.get(L["leg_id"])
            if p is None or len(p[0]) < 2:
                continue
            t, la, lo_, al = p
            i = len(t) - 1 if side == "arr" else 0
            f = features(t, la, lo_, al, i, side, coords[L[apt_col]], type_class(L["type"]))
            if f is not None:
                rows.append(L); feats.append(f)
        n_far = n_conflict = 0
        if rows:
            F = np.array(feats)
            pr = np.sort(np.column_stack([m["lo"].predict(F), m["est"].predict(F),
                                          m["hi"].predict(F)]), axis=1)
            pr = np.clip(pr, 0.0, None) * 600          # minutes -> deciseconds
            for L, (lo, est, hi) in zip(rows, pr):
                if est > MAX_HIDDEN_MIN * 600:
                    n_far += 1
                    continue
                if side == "arr":
                    v = [L["t_on"] + int(round(x)) for x in (est, lo, hi)]
                    bound = nxt_off.get(L["leg_id"])
                    if bound is not None and v[0] >= bound:
                        n_conflict += 1
                        continue
                    if bound is not None:
                        v[2] = min(v[2], bound)
                else:
                    v = [L["t_off"] - int(round(x)) for x in (est, hi, lo)]
                    bound = prv_on.get(L["leg_id"])
                    if bound is not None and v[0] <= bound:
                        n_conflict += 1
                        continue
                    if bound is not None:
                        v[1] = max(v[1], bound)
                o = out.setdefault(L["leg_id"], {})
                pre = "t_on" if side == "arr" else "t_off"
                o[f"{pre}_est"], o[f"{pre}_lo"], o[f"{pre}_hi"] = v
        sm.update(estimated=sum(1 for o in out.values()
                                if f"{'t_on' if side == 'arr' else 't_off'}_est" in o),
                  no_features=len(target) - len(rows), beyond_max_hidden=n_far,
                  neighbour_conflict=n_conflict)
        h = sm.get("holdout_10_90min", {})
        log(f"  eta {side}: {sm['estimated']:,} of {len(target):,} filled ends estimated; "
            f"held-out median {h.get('median_abs_err_min')} min, "
            f"p90 {h.get('p90_abs_err_min')} min, band {h.get('band_coverage')}")
    meta["seconds"] = round(time.time() - t_start, 1)
    return out, meta
