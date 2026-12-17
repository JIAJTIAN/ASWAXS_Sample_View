# position_io.py — All position load/save/export functions for CSV, JSON, and POS formats.
# Debug entry point: check _canonical_field output and _split_row parsing for malformed CSVs.
# External deps: none.

import os
import json
import csv
import re

from position_models import (
    _flt,
    PositionRecord,
    POSITION_FIELDS,
    NUMERIC_FIELDS,
    DEFAULT_ROLE,
    DEFAULT_LAYOUT,
    CSV_ALIASES,
)


def normalize_positions(rows: list) -> list:
    return [r.to_dict() if isinstance(r, PositionRecord)
            else PositionRecord.from_mapping(r, index=i).to_dict()
            for i, r in enumerate(rows)]


def blank_position(index: int = 0, *, layout: str = DEFAULT_LAYOUT) -> dict:
    return PositionRecord(layout=layout).to_dict()


# Configured motor names (e.g. Cam_z) written as CSV headers; see register_axis_names.
_AXIS_ALIASES: dict = {}


def register_axis_names(axis_names: dict) -> None:
    """Let the reader map this station's motor-name headers back to x/y/z."""
    for key, name in (axis_names or {}).items():
        k = str(name).strip().lower().replace(" ", "_").replace("-", "_")
        if k and key in ("x", "y", "z"):
            _AXIS_ALIASES[k] = key


def _canonical_field(v: str) -> str:
    k = v.strip().lstrip("#").lower().replace(" ", "_").replace("-", "_")
    return _AXIS_ALIASES.get(k) or CSV_ALIASES.get(k, k)


def _split_row(v: str) -> list:
    if "," in v:
        rows = list(csv.reader([v]))[0]
        return [x.strip() for x in rows]
    return [x for x in re.split(r'[\t,; ]+', v.strip()) if x]


def _layout_from_header(header: list) -> str:
    cf = [_canonical_field(h) for h in header]
    has_xyz    = any(f in cf for f in ("x", "y", "z"))
    has_normal = any(f.startswith("normal") for f in cf)
    if has_xyz and has_normal:
        return "blender_interpolated"
    return "freeform"


def _role_from_header(header: list) -> str:
    cf = [_canonical_field(h) for h in header]
    if any(f.startswith("normal") for f in cf):
        return "Interpolated"
    return "Sample"


def _load_csv(path) -> list:
    result = []
    header = None
    default_layout = "freeform"
    default_role   = "Sample"
    with open(path, newline='', encoding='utf-8-sig', errors='replace') as f:
        for line in f:
            stripped = line.rstrip('\n').strip()
            if not stripped:
                continue
            if stripped.startswith('#'):
                skipped = _parse_skip_comment(stripped)
                if skipped is not None:              # a row saved as skipped
                    skipped.setdefault("layout", default_layout)
                    result.append(skipped)
                    continue
                raw_parts = _split_row(stripped.lstrip('#').strip())
                canonical = [_canonical_field(h) for h in raw_parts]
                # a '#' line is the header only before one was found, and only
                # if it names the x and y columns; any other '#' line is a comment
                if header is None and "x" in canonical and "y" in canonical:
                    header = canonical
                    default_layout = _layout_from_header(raw_parts)
                    default_role   = _role_from_header(raw_parts)
                continue
            parts = _split_row(stripped)
            if not parts:
                continue
            # detect a header row written without '#' (e.g. by _save_csv / DictWriter)
            if header is None:
                canonical = [_canonical_field(p) for p in parts]
                if "x" in canonical and "y" in canonical:
                    header = canonical
                    default_layout = _layout_from_header(parts)
                    default_role   = _role_from_header(parts)
                    continue
            if header:
                row = {header[i]: parts[i] for i in range(min(len(header), len(parts)))}
            else:
                row = {}
                for i, f in enumerate(["x", "y", "z"]):
                    if i < len(parts):
                        row[f] = parts[i]
            row.setdefault("layout", default_layout)
            row.setdefault("role",   default_role)
            result.append(row)
    return normalize_positions(result)


# The one positions CSV is read by three programs:
#   * EasyBluesky "Load from CSV…" (csv.DictReader; columns named exactly like a
#     motor become position lists, empty cells are dropped, '#' is NOT special);
#   * FrameByFrame / the plan (lines starting with '#' are ignored);
#   * SampleStation itself (restores the skipped rows).
# Skipped rows are therefore written as ONE comment cell followed by empty cells:
#   "# Skip: name=PTFE | s_x=1.0 | s_y=2.0 | s_z=0.0 | role=Skip | note=…,,,,,,,"
# EasyBluesky sees empty motor cells and leaves the row out; FrameByFrame sees a
# comment line; SampleStation parses the key=value pairs back.
CSV_FIELDS = ["name", "x", "y", "z", "role", "group", "solvent_group", "note"]
SKIP_ROLES = {"skip"}
_SKIP_PREFIX = "# Skip:"


# Characters that would break the single comment cell are percent-encoded
# (lossless; decoded again by _parse_skip_comment).
_COMMENT_ESC = {"%": "%25", ",": "%2C", "|": "%7C", '"': "%22", "\n": "%0A", "\r": "%0D"}


def _comment_safe(v) -> str:
    return "".join(_COMMENT_ESC.get(c, c) for c in str(v).strip())


def _comment_unescape(v: str) -> str:
    return re.sub(r"%(25|2C|7C|22|0A|0D)", lambda m: chr(int(m.group(1), 16)), v)


def is_skipped(pos: dict) -> bool:
    return str(pos.get("role", "")).strip().lower() in SKIP_ROLES


# Roles FrameByFrame gives no group number (UV-Vis path points); their names are
# not used as output names, so they are exempt from the name checks below.
UNGROUPED_ROLES = {"inlet", "outlet", "channel", "observation", "interpolated"}
_BAD_NAME_CHARS = set('\\/:*?"<>|')


def check_names(positions: list, row_numbers: list | None = None) -> list:
    """Problems with the names of the rows FrameByFrame will measure.

    FrameByFrame uses `name` as the output/slot name, so measured rows need a
    unique, non-blank, file-name-safe name. Returns [(row_index, message), ...]
    with 0-based indices into `positions`; empty when everything is fine.
    row_numbers: 1-based row numbers to quote in messages (default i + 1).
    """
    label = (lambda i: row_numbers[i]) if row_numbers else (lambda i: i + 1)
    problems = []
    seen = {}
    for i, pos in enumerate(positions):
        if is_skipped(pos):
            continue
        name = str(pos.get("name", "") or "")
        stripped = name.strip()
        if stripped.startswith("#"):
            # the name is the first cell: the whole row would become a comment
            problems.append((i, f"name '{name}' starts with '#': the row would be ignored"))
            continue
        if str(pos.get("role", "")).strip().lower() in UNGROUPED_ROLES:
            continue
        if not stripped:
            problems.append((i, "name is blank"))
            continue
        bad = sorted({c for c in stripped if c in _BAD_NAME_CHARS or ord(c) < 32})
        if bad:
            shown = " ".join(repr(c)[1:-1] for c in bad)
            problems.append((i, f"name '{stripped}' has characters not allowed in file names: {shown}"))
        elif stripped != name or stripped.endswith("."):
            problems.append((i, f"name '{name}' has leading/trailing spaces or a trailing dot"))
        key = stripped.lower()                 # Windows file names ignore case
        if key in seen:
            problems.append((i, f"name '{stripped}' is also used by row {label(seen[key])}"))
        else:
            seen[key] = i
    return problems


def _save_csv(path, positions, axis_names: dict | None = None) -> None:
    """axis_names maps internal key → display name, e.g. {"x": "s_x", "y": "s_y", "z": "s_z"}."""
    positions = normalize_positions(positions)
    names = axis_names or {}
    fieldnames = [names.get(f, f) for f in CSV_FIELDS]
    with open(path, 'w', newline='', encoding='utf-8') as f:
        writer = csv.writer(f)
        writer.writerow(fieldnames)          # plain header: EasyBluesky needs it first
        for pos in positions:
            if is_skipped(pos):
                body = " | ".join(f"{names.get(k, k)}={_comment_safe(pos.get(k, ''))}"
                                  for k in CSV_FIELDS
                                  if k in ("name", "x", "y", "z", "role") or pos.get(k))
                writer.writerow([f"{_SKIP_PREFIX} {body}"] + [""] * (len(fieldnames) - 1))
            else:
                writer.writerow([pos.get(k, "") for k in CSV_FIELDS])


def _parse_skip_comment(line: str) -> dict | None:
    """Inverse of the skipped-row comment written by _save_csv."""
    first = line.split(",", 1)[0].strip()
    if not first.startswith(_SKIP_PREFIX):
        return None
    row = {}
    for part in first[len(_SKIP_PREFIX):].split("|"):
        if "=" in part:
            k, v = part.split("=", 1)
            row[_canonical_field(k)] = _comment_unescape(v.strip())
    if "x" not in row or "y" not in row:
        return None
    row.setdefault("role", "Skip")
    return row


def _load_json(path) -> list:
    with open(path, encoding='utf-8') as f:
        data = json.load(f)
    if isinstance(data, dict):
        rows = data.get("positions", [])
    else:
        rows = data
    return normalize_positions(rows)


def _save_json(path, positions) -> None:
    with open(path, 'w', encoding='utf-8') as f:
        json.dump(
            {"schema": "aswaxs-sample-position-v1",
             "positions": normalize_positions(positions)},
            f, indent=2,
        )


def _load_pos(path) -> list:
    result = []
    header = None
    with open(path, encoding='utf-8', errors='replace') as f:
        for line in f:
            stripped = line.strip()
            if not stripped:
                continue
            if stripped.startswith('#'):
                header = stripped.lstrip('#').split()
                continue
            parts = (stripped.split() if ',' not in stripped
                     else [x.strip() for x in stripped.split(',')])
            if not parts:
                continue
            row: dict = {}
            if header and len(header) == len(parts):
                row = {_canonical_field(header[i]): parts[i] for i in range(len(parts))}
            else:
                for i, f in enumerate(["x", "y", "z"]):
                    if i < len(parts):
                        row[f] = parts[i]
            row.setdefault("layout", "pos")
            result.append(row)
    return normalize_positions(result)


def _save_pos(path, positions) -> None:
    positions = normalize_positions(positions)
    with open(path, 'w', encoding='utf-8') as f:
        f.write("# x y z\n")
        for pos in positions:
            f.write(f"{float(pos['x']):.6f} {float(pos['y']):.6f} {float(pos['z']):.6f}\n")


def load_positions(path) -> list:
    path = str(path)
    suffix = os.path.splitext(path)[1].lower()
    if suffix == '.json':
        return _load_json(path)
    elif suffix == '.pos':
        return _load_pos(path)
    else:
        return _load_csv(path)


def save_positions(path, positions: list, axis_names: dict | None = None) -> None:
    path = str(path)
    suffix = os.path.splitext(path)[1].lower()
    if suffix == '.json':
        _save_json(path, positions)
    elif suffix == '.pos':
        _save_pos(path, positions)
    else:
        _save_csv(path, positions, axis_names=axis_names)


def export_bluesky_csv(path, positions: list) -> None:
    positions = normalize_positions(positions)
    fieldnames = ["s_x", "s_y", "s_z", "name", "role", "layout",
                  "group", "solvent_group", "note"]
    with open(path, 'w', newline='', encoding='utf-8') as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        for pos in positions:
            writer.writerow({
                "s_x": pos["x"], "s_y": pos["y"], "s_z": pos["z"],
                "name": pos["name"], "role": pos["role"], "layout": pos["layout"],
                "group": pos["group"], "solvent_group": pos["solvent_group"],
                "note": pos["note"],
            })


def export_bluesky_csv_split(base_path: str, positions: list, chunk_size: int) -> int:
    """Split positions into chunks and export as numbered CSV files.

    Returns the number of files written.
    Files are named  <stem>_001.csv, <stem>_002.csv, …
    """
    import os
    stem, ext = os.path.splitext(str(base_path))
    if not ext:
        ext = '.csv'
    positions = normalize_positions(positions)
    n_files = 0
    for i in range(0, len(positions), chunk_size):
        chunk = positions[i : i + chunk_size]
        path = f"{stem}_{n_files + 1:03d}{ext}"
        export_bluesky_csv(path, chunk)
        n_files += 1
    return n_files


def export_reducer_pairs_csv(path, positions: list) -> None:
    positions = normalize_positions(positions)
    fieldnames = ["name", "sample_group", "solvent_group",
                  "sample_x", "sample_y", "sample_z", "role"]
    with open(path, 'w', newline='', encoding='utf-8') as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        for pos in positions:
            if str(pos.get("role", "")).strip() == "Sample":
                writer.writerow({
                    "name":          pos["name"],
                    "sample_group":  pos.get("group", ""),
                    "solvent_group": pos["solvent_group"],
                    "sample_x":      pos["x"],
                    "sample_y":      pos["y"],
                    "sample_z":      pos["z"],
                    "role":          pos["role"],
                })
