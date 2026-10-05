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
    """Resample a dense point array at equal arc-length spacing."""
    diffs    = np.diff(dense, axis=0)
    seg_lens = np.sqrt((diffs ** 2).sum(axis=1))
    cum_len  = np.concatenate([[0.0], np.cumsum(seg_lens)])
    total    = cum_len[-1]

    if total < 1e-12:
        return [{"x": float(dense[0, 0]), "y": float(dense[0, 1]), "z": float(dense[0, 2])}]

    sample_lens = np.arange(0.0, total + spacing * 0.5, spacing)
    sample_lens = np.clip(sample_lens, 0.0, total)

    x_out = np.interp(sample_lens, cum_len, dense[:, 0])
    y_out = np.interp(sample_lens, cum_len, dense[:, 1])
    z_out = np.interp(sample_lens, cum_len, dense[:, 2])

    return [{"x": float(x), "y": float(y), "z": float(z)}
            for x, y, z in zip(x_out, y_out, z_out)]


def _find_corners(pts: np.ndarray, corner_angle_deg: float) -> list[int]:
    """Return indices (1 … N-2) where the turn angle exceeds corner_angle_deg."""
    corners = []
    for i in range(1, len(pts) - 1):
        v1 = pts[i]     - pts[i - 1]
        v2 = pts[i + 1] - pts[i]
        n1 = np.sqrt(np.sum(v1 ** 2))
        n2 = np.sqrt(np.sum(v2 ** 2))
        if n1 < 1e-12 or n2 < 1e-12:
            corners.append(i)
            continue
        cos_a = np.dot(v1, v2) / (n1 * n2)
        angle = float(np.degrees(np.arccos(np.clip(cos_a, -1.0, 1.0))))
        if angle >= corner_angle_deg:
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
    if N == 2:
        # Straight segment — just return the two endpoints; caller resamples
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


def catmull_rom_resample(positions: list, spacing: float,
                         samples_per_segment: int = 300) -> list:
    """
    Fit a centripetal Catmull-Rom spline through waypoints, then resample at
    equal arc-length spacing.

    Sharp corners (turn angle > CORNER_ANGLE_DEG) are treated as hard breaks:
    the path is split at those waypoints and each sub-segment is splined
    independently, then the results are concatenated.  This prevents the
    loops/overshoots that Catmull-Rom produces at U-turns.
    """
    if spacing <= 0 or len(positions) < 2:
        return list(positions)

    pts = _pts_from_positions(positions)
    N   = len(pts)

    if N == 2:
        return resample_polyline(positions, spacing)

    # Split at sharp corners
    corner_indices = _find_corners(pts, CORNER_ANGLE_DEG)
    split_pts = sorted(set([0] + corner_indices + [N - 1]))

    result: list[dict] = []

    for k in range(len(split_pts) - 1):
        i0 = split_pts[k]
        i1 = split_pts[k + 1]
        sub = pts[i0 : i1 + 1]   # inclusive on both ends

        if len(sub) == 1:
            result.append({"x": float(sub[0, 0]), "y": float(sub[0, 1]),
                           "z": float(sub[0, 2])})
            continue

        dense   = _catmull_rom_dense(sub, samples_per_segment)
        sampled = _arclen_resample(dense, spacing)

        if k < len(split_pts) - 2:
            # Drop the last point — it's the corner, and the next segment starts there
            result.extend(sampled[:-1])
        else:
            result.extend(sampled)

    return result
