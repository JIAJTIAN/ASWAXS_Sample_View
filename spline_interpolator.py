# spline_interpolator.py — Position path interpolation, no external dependencies.
# catmull_rom_resample() — centripetal Catmull-Rom with automatic sharp-corner detection.
#   Waypoints where the turn angle exceeds CORNER_ANGLE_DEG are treated as hard corners:
#   the path is split there and each sub-segment is resampled independently.
#   This prevents the loops/overshoots that occur at U-turns.
# No LAPACK: only numpy array arithmetic and numpy.interp.

import numpy as np

CORNER_ANGLE_DEG = 90.0   # turns sharper than this are treated as hard corners


# ── Shared helpers ─────────────────────────────────────────────────────────────

def _pts_from_positions(positions: list) -> np.ndarray:
    return np.array(
        [[float(p.get("x", 0)), float(p.get("y", 0)), float(p.get("z", 0))]
         for p in positions],
        dtype=float,
    )


def _arclen_resample(dense: np.ndarray, spacing: float) -> list:
    """Resample a dense point array at equal arc-length spacing.
    Each output dict includes nx/ny: the unit normal (90° CCW from tangent)
    computed from the dense curve's local tangent — not from neighbor dots."""
    diffs    = np.diff(dense, axis=0)
    seg_lens = np.sqrt((diffs ** 2).sum(axis=1))
    cum_len  = np.concatenate([[0.0], np.cumsum(seg_lens)])
    total    = cum_len[-1]

    if total < 1e-12:
        return [{"x": float(dense[0, 0]), "y": float(dense[0, 1]),
                 "z": float(dense[0, 2]), "nx": 0.0, "ny": 1.0}]

    sample_lens = np.arange(0.0, total + spacing * 0.5, spacing)
    sample_lens = np.clip(sample_lens, 0.0, total)

    x_out = np.interp(sample_lens, cum_len, dense[:, 0])
    y_out = np.interp(sample_lens, cum_len, dense[:, 1])
    z_out = np.interp(sample_lens, cum_len, dense[:, 2])

    # Tangent from dense curve — use central differences padded at endpoints
    tx_dense = np.gradient(dense[:, 0], cum_len)
    ty_dense = np.gradient(dense[:, 1], cum_len)
    tx_out = np.interp(sample_lens, cum_len, tx_dense)
    ty_out = np.interp(sample_lens, cum_len, ty_dense)
    lengths = np.sqrt(tx_out ** 2 + ty_out ** 2)
    lengths[lengths < 1e-12] = 1.0
    nx_out = -ty_out / lengths   # 90° CCW rotation of tangent
    ny_out =  tx_out / lengths

    return [{"x": float(x), "y": float(y), "z": float(z),
             "nx": float(nx), "ny": float(ny)}
            for x, y, z, nx, ny in zip(x_out, y_out, z_out, nx_out, ny_out)]


def _dedup_pts(pts: np.ndarray) -> np.ndarray:
    """Remove consecutive near-duplicate waypoints (within 20% of median segment length).
    Threshold is data-driven only — never depends on user spacing, so the master
    centerline is identical regardless of what resampling spacing is chosen."""
    if len(pts) < 2:
        return pts
    diffs = np.diff(pts, axis=0)
    dists = np.sqrt((diffs ** 2).sum(axis=1))
    nonzero = dists[dists > 1e-12]
    if not len(nonzero):
        return pts[:1]
    threshold = max(float(np.median(nonzero)) * 0.20, 1e-9)
    keep = np.ones(len(pts), dtype=bool)
    for i in range(1, len(pts)):
        if dists[i - 1] < threshold:
            keep[i] = False
    return pts[keep]


def _find_corners(pts: np.ndarray, corner_angle_deg: float) -> list[int]:
    """Return indices (1 … N-2) where the turn angle exceeds corner_angle_deg,
    or where consecutive segment lengths differ by more than 8x (extreme ratio
    also causes Catmull-Rom overshoot even at gentle angles)."""
    diffs = np.diff(pts, axis=0)
    seg_lens = np.sqrt((diffs ** 2).sum(axis=1))
    corners = []
    for i in range(1, len(pts) - 1):
        v1 = pts[i]     - pts[i - 1]
        v2 = pts[i + 1] - pts[i]
        n1 = seg_lens[i - 1]
        n2 = seg_lens[i]
        if n1 < 1e-12 or n2 < 1e-12:
            corners.append(i)
            continue
        cos_a = np.dot(v1, v2) / (n1 * n2)
        angle = float(np.degrees(np.arccos(np.clip(cos_a, -1.0, 1.0))))
        if angle >= corner_angle_deg:
            corners.append(i)
            continue
        # Extreme length ratio: one segment > 8× the other causes overshoot
        if max(n1, n2) / min(n1, n2) > 8.0:
            corners.append(i)
    return corners


def _catmull_rom_dense(pts: np.ndarray, samples_per_segment: int) -> np.ndarray:
    """
    Generate a dense point array along a centripetal Catmull-Rom spline through
    `pts`.  Assumes pts has NO sharp corners (caller splits first).
    """
    N = len(pts)
    if N < 2:
        return pts.copy()

    p_start = pts[0]  + (pts[0]  - pts[1])
    p_end   = pts[-1] + (pts[-1] - pts[-2])
    all_pts = np.vstack([p_start, pts, p_end])

    dense_list = []

    for i in range(1, len(all_pts) - 2):
        P0, P1, P2, P3 = all_pts[i-1], all_pts[i], all_pts[i+1], all_pts[i+2]

        def _knot(a, b):
            return np.sqrt(np.sqrt(np.sum((b - a) ** 2)))

        t0 = 0.0
        t1 = t0 + _knot(P0, P1)
        t2 = t1 + _knot(P1, P2)
        t3 = t2 + _knot(P2, P3)

        if abs(t2 - t1) < 1e-12:
            dense_list.append(P1.reshape(1, 3))
            continue

        endpoint = (i == len(all_pts) - 3)
        ts = np.linspace(t1, t2, samples_per_segment, endpoint=endpoint)
        t  = ts[:, None]

        def _lerp(ta, tb, Pa, Pb):
            if abs(tb - ta) < 1e-12:
                return np.tile(Pa, (len(ts), 1))
            return ((tb - t) * Pa + (t - ta) * Pb) / (tb - ta)

        A1 = _lerp(t0, t1, P0, P1)
        A2 = _lerp(t1, t2, P1, P2)
        A3 = _lerp(t2, t3, P2, P3)
        B1 = _lerp(t0, t2, A1, A2)
        B2 = _lerp(t1, t3, A2, A3)
        C  = _lerp(t1, t2, B1, B2)

        dense_list.append(C)

    return np.vstack(dense_list)


# ── Public API ─────────────────────────────────────────────────────────────────

def resample_polyline(positions: list, spacing: float) -> list:
    """Resample a polyline at equal arc-length spacing (straight segments, no smoothing)."""
    if spacing <= 0 or len(positions) < 2:
        return list(positions)
    pts = _pts_from_positions(positions)
    return _arclen_resample(pts, spacing)


def _build_dense_segments(positions: list,
                           samples_per_segment: int = 300) -> list:
    """Build the master high-res centerline as a list of dense numpy arrays
    (one per corner-split segment).  No dependency on user spacing — the same
    curve is produced regardless of what resampling interval will be used."""
    pts = _pts_from_positions(positions)
    pts = _dedup_pts(pts)
    N   = len(pts)
    if N < 1:
        return []
    if N < 2:
        return [pts]
    corner_indices = _find_corners(pts, CORNER_ANGLE_DEG)
    split_pts = sorted(set([0] + corner_indices + [N - 1]))
    segs = []
    for k in range(len(split_pts) - 1):
        i0 = split_pts[k]
        i1 = split_pts[k + 1]
        sub = pts[i0 : i1 + 1]
        segs.append(sub if len(sub) < 2 else _catmull_rom_dense(sub, samples_per_segment))
    return segs


def catmull_rom_dense_path(positions: list,
                            samples_per_segment: int = 300) -> list:
    """Return the high-resolution spline curve for display.
    NaN entries separate corner-split segments; use connect='finite' when plotting."""
    if len(positions) < 2:
        return list(positions)
    segs = _build_dense_segments(positions, samples_per_segment)
    result: list[dict] = []
    for k, dense in enumerate(segs):
        if k > 0:
            result.append({"x": float('nan'), "y": float('nan'), "z": 0.0})
        for r in dense:
            result.append({"x": float(r[0]), "y": float(r[1]), "z": float(r[2])})
    return result


def catmull_rom_resample(positions: list, spacing: float,
                         samples_per_segment: int = 300) -> list:
    """Resample the master spline at equal arc-length spacing.
    All segments are concatenated into one continuous path before resampling
    so that dot positions phase correctly across the whole path — no dots
    are pinned to segment-boundary corners."""
    if spacing <= 0 or len(positions) < 2:
        return list(positions)
    segs = _build_dense_segments(positions, samples_per_segment)
    if not segs:
        return list(positions[:1])
    # Concatenate dense arrays; adjacent segments share an endpoint — drop the
    # duplicate first row of each successive segment to avoid a zero-length step.
    combined = segs[0]
    for seg in segs[1:]:
        combined = np.vstack([combined, seg[1:] if len(seg) > 1 else seg])
    return _arclen_resample(combined, spacing)
