# position_tab.py — SamplePositionTab widget: position table, map, file I/O, and path interpolation.
# Debug entry point: check _refresh_table() combo signal wiring and _move_rows_to() gap math.
# External deps: none (spline_interpolator; station motor RBV read via station ref).

import os
import re
import copy
import json

from PyQt6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QLabel, QLineEdit, QPushButton,
    QCheckBox, QFileDialog, QMessageBox, QAbstractItemView,
    QDialog, QDialogButtonBox, QFrame, QHeaderView, QTableWidget, QTableWidgetItem,
    QComboBox, QSpinBox, QDoubleSpinBox, QFormLayout, QMenu, QToolButton,
    QStyledItemDelegate, QApplication, QInputDialog,
)
from PyQt6.QtCore import (
    Qt, pyqtSignal, QEvent, QItemSelectionModel,
)
from PyQt6.QtGui import QKeySequence, QShortcut

from position_models import POSITION_FIELDS, NUMERIC_FIELDS, ROLE_PRESETS, PositionRecord

# Fields shown in the table — group/solvent_group are data-model only (used by reducer export)
# name = sample name (FrameByFrame output name); role = experiment group.
# group/solvent_group/layout stay in the data model but are not shown.
_TABLE_FIELDS = [f for f in POSITION_FIELDS if f not in ("group", "solvent_group", "layout")]

_IDX_COL  = 0                                   # read-only "#" sequence column
_ROLE_COL = _TABLE_FIELDS.index("role") + 1    # shifted by the leading "#" column
_UNDO_LIMIT_LARGE = 5   # shallow undo history when list is large
_LARGE_THRESHOLD  = 1000


class _RoleDelegate(QStyledItemDelegate):
    """Shows a QComboBox only when a role cell is being edited (not permanently)."""

    def createEditor(self, parent, option, index):
        combo = QComboBox(parent)
        combo.addItems(ROLE_PRESETS)
        combo.setAutoFillBackground(True)
        return combo

    def setEditorData(self, editor, index):
        editor.setCurrentText(index.data(Qt.ItemDataRole.DisplayRole) or "")

    def setModelData(self, editor, model, index):
        model.setData(index, editor.currentText(), Qt.ItemDataRole.EditRole)

    def updateEditorGeometry(self, editor, option, index):
        editor.setGeometry(option.rect)
from position_io import (
    normalize_positions, blank_position, load_positions, save_positions,
    is_skipped, register_axis_names, check_names,
)
from position_map_widget import PositionMapWidget
from position_rack_builder import RackBuilderDialog
from spline_interpolator import catmull_rom_resample, catmull_rom_dense_path

_DIR = os.path.dirname(os.path.abspath(__file__))
_RECENT_FILE = os.path.join(_DIR, "recent_positions.json")
_RECENT_MAX  = 8


class SamplePositionTab(QWidget):
    positionsChanged = pyqtSignal(list)
    save_status      = pyqtSignal(str)

    def __init__(self, station=None, parent=None):
        super().__init__(parent)
        self._station          = station
        self._positions        = []
        self._updating         = False
        self._current_path     = None
        self._undo_stack: list  = []   # snapshots of _positions before each mutation
        self._redo_stack: list  = []
        self._axis_names: dict = {"x": "x", "y": "y", "z": "z"}
        self._cached_interp: list | None = None   # non-destructive overlay cache
        self._recent_files: list[str] = self._load_recent_files()
        self._build_ui()
        self._setup_undo_shortcuts()
        self.set_positions([])  # start empty; use Templates menu or Capture to add positions

    # ── Undo / Redo ────────────────────────────────────────────────────────

    _MAX_UNDO = 50

    def _push_undo(self):
        """Save current positions to undo stack before a mutation. Clears redo stack."""
        self._cached_interp = None
        self._on_interp_overlay_toggled()   # redraw overlay with new positions
        snapshot = copy.deepcopy(self._positions)
        # skip if nothing changed since last snapshot
        if self._undo_stack and self._undo_stack[-1] == snapshot:
            return
        self._undo_stack.append(snapshot)
        limit = _UNDO_LIMIT_LARGE if len(self._positions) > _LARGE_THRESHOLD else self._MAX_UNDO
        if len(self._undo_stack) > limit:
            self._undo_stack.pop(0)
        self._redo_stack.clear()

    def undo(self):
        if not self._undo_stack:
            return
        self._redo_stack.append(copy.deepcopy(self._positions))
        self.set_positions(self._undo_stack.pop())

    def redo(self):
        if not self._redo_stack:
            return
        self._undo_stack.append(copy.deepcopy(self._positions))
        self.set_positions(self._redo_stack.pop())

    def _setup_undo_shortcuts(self):
        QShortcut(QKeySequence("Ctrl+Z"), self).activated.connect(self.undo)
        QShortcut(QKeySequence("Ctrl+Y"), self).activated.connect(self.redo)
        QShortcut(QKeySequence("Ctrl+Shift+Z"), self).activated.connect(self.redo)

    # ── UI construction ────────────────────────────────────────────────────

    def _build_ui(self):
        main = QVBoxLayout(self)
        main.setContentsMargins(4, 4, 4, 4)
        main.setSpacing(4)

        # ── Row 1: file + list actions ──────────────────────────────────
        top = QHBoxLayout()
        top.setSpacing(4)

        # ── File dropdown ──────────────────────────────────────────────────
        file_btn = QToolButton()
        file_btn.setText("File ▾")
        file_btn.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        file_menu = QMenu(file_btn)
        self._file_menu = file_menu
        file_menu.addAction("New",      self._new)
        file_menu.addAction("Open…",    self._open)
        self._recent_menu = file_menu.addMenu("Open Recent")
        self._refresh_recent_menu()
        file_menu.addSeparator()
        file_menu.addAction("Save CSV\tCtrl+S",    self._save)
        file_menu.addAction("Save CSV As…",         self._save_as)
        file_menu.addAction("Save Selected As…",    self._save_selected_as)
        file_menu.addAction("Save Split CSV…",      self._save_as_split)
        file_btn.setMenu(file_menu)
        top.addWidget(file_btn)

        sep0 = QFrame(); sep0.setFrameShape(QFrame.Shape.VLine)
        sep0.setObjectName("toolSep"); top.addWidget(sep0)

        self.capture_btn = QPushButton("Capture Position")
        self.capture_btn.setObjectName("actionBtn")
        self.capture_btn.setToolTip("Add the current motor position to the list (after the selected row)")
        self.capture_btn.clicked.connect(self._capture_from_stage)
        top.addWidget(self.capture_btn)

        add_btn = QPushButton("＋ Blank Row")
        add_btn.setObjectName("greenBtn")
        add_btn.clicked.connect(self._add_row)
        top.addWidget(add_btn)

        del_btn = QPushButton("Delete")
        del_btn.setObjectName("redBtn")
        del_btn.clicked.connect(self._delete_selected)
        top.addWidget(del_btn)

        top.addStretch()
        main.addLayout(top)

        # ── Row 2: edit selected rows / generate from template ──────────
        edit_bar = QHBoxLayout()
        edit_bar.setSpacing(4)
        edit_bar.addWidget(QLabel("Role:"))
        self.bulk_role_combo = QComboBox()
        self.bulk_role_combo.addItems(ROLE_PRESETS)
        edit_bar.addWidget(self.bulk_role_combo)

        assign_btn = QPushButton("Assign")
        assign_btn.clicked.connect(self._assign_role)
        edit_bar.addWidget(assign_btn)

        edit_bar.addStretch()
        main.addLayout(edit_bar)

        tmpl_bar = QHBoxLayout()
        tmpl_bar.setSpacing(4)
        tmpl_bar.addWidget(QLabel("Template:"))
        self.template_combo = QComboBox()
        self.template_combo.addItems(["Freeform", "Capillary Linear", "Rack Builder", "Chip", "Grid Scan"])
        tmpl_bar.addWidget(self.template_combo)

        apply_tmpl_btn = QPushButton("Apply")
        apply_tmpl_btn.clicked.connect(self._apply_template)
        tmpl_bar.addWidget(apply_tmpl_btn)

        tmpl_bar.addStretch()
        main.addLayout(tmpl_bar)

        # ── Table fills the list panel; the map (with its options) is built as
        # a separate widget, self.map_panel, which the main window places in
        # its own tab. ─────────────────────────────────────────────────────
        self.table = QTableWidget(0, 1 + len(_TABLE_FIELDS))
        self.table.setHorizontalHeaderLabels(["#"] + list(_TABLE_FIELDS))
        # Spreadsheet-style: select cells, ranges, whole columns (column header)
        # or whole rows (row-number header). Selected rows are moved by dragging
        # their row number (or "#" cell), so dragging across cells still extends
        # the selection.
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectItems)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.table.setEditTriggers(
            QAbstractItemView.EditTrigger.DoubleClicked |
            QAbstractItemView.EditTrigger.EditKeyPressed |
            QAbstractItemView.EditTrigger.AnyKeyPressed)
        self.table.setAlternatingRowColors(True)
        self.table.horizontalHeader().setStretchLastSection(True)
        self.table.installEventFilter(self)
        self.table.viewport().installEventFilter(self)
        vh = self.table.verticalHeader()
        vh.viewport().installEventFilter(self)
        self._row_drag = None            # state of a row-move drag, see _row_drag_event
        self._drop_lines = []
        for host in (self.table.viewport(), vh.viewport()):
            line = QFrame(host)
            line.setStyleSheet("background:#1F6FEB;")
            line.hide()
            self._drop_lines.append(line)
        self.table.setToolTip(
            "Spreadsheet editing:\n"
            "• Select cells, drag a range, or click a column header for the whole column\n"
            "• Type a value + Enter → fills every selected cell in that column\n"
            "• In x/y/z type +=0.5, -=0.5, *=2 or /=2 to shift/scale each selected value\n"
            "• Ctrl+C / Ctrl+V copy and paste blocks (works with Excel)\n"
            "• Click row numbers on the left to select rows (Shift/Ctrl for several);\n"
            "  Delete removes selected rows\n"
            "• Drag the row number of a selected row to move all selected rows")
        self.table.setColumnWidth(_IDX_COL, 36)
        # Compact widths so every column fits the side panel without scrolling.
        _widths = {"name": 110, "x": 64, "y": 64, "z": 64, "role": 82}
        for _f, _w in _widths.items():
            self.table.setColumnWidth(_TABLE_FIELDS.index(_f) + 1, _w)
        self.table.horizontalHeader().setSectionResizeMode(_IDX_COL, QHeaderView.ResizeMode.Fixed)
        self.table.setItemDelegateForColumn(_ROLE_COL, _RoleDelegate(self.table))
        self.table.itemChanged.connect(self._item_changed)
        self.table.selectionModel().selectionChanged.connect(self._selection_changed)
        self.table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.table.customContextMenuRequested.connect(self._table_context_menu)
        main.addWidget(self.table, 1)

        self.map_widget = PositionMapWidget()
        self.map_widget.pointSelected.connect(self._select_row)
        self.map_widget.pointsSelected.connect(self._select_rows_from_map)
        self.map_widget.pointAddRequested.connect(self._add_from_map)
        self.map_widget.moveRequested.connect(self._move_to_position)
        self.map_widget.deleteRequested.connect(self._delete_selected)
        map_box = QWidget()
        self.map_panel = map_box
        mb = QVBoxLayout(map_box)
        mb.setContentsMargins(4, 4, 4, 4)
        mb.setSpacing(3)
        view_bar = QHBoxLayout()
        view_bar.setSpacing(6)
        view_bar.addWidget(QLabel("Map:"))
        self.show_arrows_cb = QCheckBox("Arrows")
        self.show_arrows_cb.setChecked(False)
        self.show_arrows_cb.toggled.connect(
            lambda v: self.map_widget.set_sequence_arrows_visible(v))
        view_bar.addWidget(self.show_arrows_cb)

        self.show_names_cb = QCheckBox("Names")
        self.show_names_cb.setChecked(True)
        self.show_names_cb.toggled.connect(
            lambda v: self.map_widget.set_names_visible(v))
        view_bar.addWidget(self.show_names_cb)

        self.click_add_cb = QCheckBox("Click-add")
        self.click_add_cb.setChecked(False)
        self.click_add_cb.toggled.connect(
            lambda v: self.map_widget.set_add_points_enabled(v))
        view_bar.addWidget(self.click_add_cb)

        view_bar.addSpacing(16)
        path_bar = view_bar
        path_bar.addWidget(QLabel("Path spacing (mm):"))
        self.interp_edit = QDoubleSpinBox()
        self.interp_edit.setRange(0.001, 100.0)
        self.interp_edit.setValue(1.0)
        self.interp_edit.setDecimals(3)
        self.interp_edit.setFixedWidth(75)
        self.interp_edit.valueChanged.connect(self._on_spacing_changed)
        path_bar.addWidget(self.interp_edit)

        self.interp_overlay_cb = QCheckBox("Show path")
        self.interp_overlay_cb.setChecked(False)
        self.interp_overlay_cb.toggled.connect(self._on_interp_overlay_toggled)
        path_bar.addWidget(self.interp_overlay_cb)

        self.interp_normals_cb = QCheckBox("Normals")
        self.interp_normals_cb.setChecked(True)
        self.interp_normals_cb.toggled.connect(self._on_interp_overlay_toggled)
        path_bar.addWidget(self.interp_normals_cb)

        self.save_interp_btn = QPushButton("Export…")
        self.save_interp_btn.setToolTip("Export the interpolated path to CSV/JSON — does NOT modify or save the raw waypoints")
        self.save_interp_btn.clicked.connect(self._save_interp_to_file)
        path_bar.addWidget(self.save_interp_btn)

        path_bar.addStretch()
        mb.addLayout(view_bar)
        mb.addWidget(self.map_widget, 1)

    # ── Public API ─────────────────────────────────────────────────────────

    def set_axis_names(self, x_name: str, y_name: str, z_name: str):
        """Update display names for x/y/z columns (e.g. 's_x', 's_y', 's_z')."""
        self._axis_names = {"x": x_name, "y": y_name, "z": z_name}
        register_axis_names(self._axis_names)
        labels = ["#"] + [self._axis_names.get(f, f) for f in _TABLE_FIELDS]
        self.table.setHorizontalHeaderLabels(labels)

    def positions(self) -> list:
        return normalize_positions(self._positions)

    def set_positions(self, positions):
        self._positions = normalize_positions(positions)
        self._refresh_table()
        self.map_widget.set_positions(self._positions)
        if self._positions:
            self.table.selectRow(0)
        self.positionsChanged.emit(self.positions())

    def load_positions(self, path):
        from pathlib import Path
        self.set_positions(load_positions(path))
        self._current_path = Path(path)
        self._add_recent(str(path))

    def save_positions(self, path):
        from pathlib import Path
        save_positions(path, self.positions(), axis_names=self._axis_names)
        self._current_path = Path(path)
        self._add_recent(str(path))

    # ── Recent files ───────────────────────────────────────────────────────

    def _load_recent_files(self) -> list[str]:
        try:
            with open(_RECENT_FILE) as f:
                data = json.load(f)
            return [p for p in data if os.path.exists(p)][:_RECENT_MAX]
        except Exception:
            return []

    def _save_recent_files(self):
        try:
            with open(_RECENT_FILE, 'w') as f:
                json.dump(self._recent_files, f, indent=2)
        except Exception:
            pass

    def _add_recent(self, path: str):
        path = os.path.abspath(path)
        if path in self._recent_files:
            self._recent_files.remove(path)
        self._recent_files.insert(0, path)
        self._recent_files = self._recent_files[:_RECENT_MAX]
        self._save_recent_files()
        self._refresh_recent_menu()

    def _refresh_recent_menu(self):
        self._recent_menu.clear()
        if not self._recent_files:
            self._recent_menu.addAction("(none)").setEnabled(False)
            return
        for path in self._recent_files:
            label = os.path.basename(path)
            act = self._recent_menu.addAction(label)
            act.setToolTip(path)
            act.setData(path)
            act.triggered.connect(lambda checked, p=path: self._open_recent(p))
        self._recent_menu.addSeparator()
        self._recent_menu.addAction("Clear Recent", self._clear_recent)

    def _open_recent(self, path: str):
        if not os.path.exists(path):
            QMessageBox.warning(self, "File Not Found", f"File no longer exists:\n{path}")
            self._recent_files = [p for p in self._recent_files if p != path]
            self._save_recent_files()
            self._refresh_recent_menu()
            return
        if not self._confirm_replace():
            return
        try:
            self.load_positions(path)
        except Exception as e:
            QMessageBox.critical(self, "Load Error", str(e))

    def _clear_recent(self):
        self._recent_files.clear()
        self._save_recent_files()
        self._refresh_recent_menu()

    # ── Capture from stage ─────────────────────────────────────────────────

    def _read_stage_xyz(self):
        """Current motor readbacks (x, y, z), or None after warning the user."""
        if self._station is None:
            QMessageBox.warning(self, "No Station", "Not connected to station.")
            return None
        try:
            return (float(self._station.x_motor.rbv_lbl.text()),
                    float(self._station.y_motor.rbv_lbl.text()),
                    float(self._station.z_motor.rbv_lbl.text()))
        except (ValueError, AttributeError):
            QMessageBox.warning(self, "No Readback", "Motor RBV not available.")
            return None

    def _update_row_from_stage(self, row: int):
        """Overwrite x/y/z of one row with the current motor position (name/role kept)."""
        if not (0 <= row < len(self._positions)):
            return
        xyz = self._read_stage_xyz()
        if xyz is None:
            return
        x, y, z = xyz
        self._apply_updates({(row, "x"): x, (row, "y"): y, (row, "z"): z})
        self.map_widget.set_selected_row(row)

    def _capture_from_stage(self):
        xyz = self._read_stage_xyz()
        if xyz is None:
            return
        x, y, z = xyz
        self._push_undo()
        rows = self._selected_rows()
        idx  = rows[-1] + 1 if rows else len(self._positions)
        self._positions.insert(idx, PositionRecord(
            x=x, y=y, z=z, role="Sample", layout="freeform",
        ).to_dict())
        self._positions = normalize_positions(self._positions)
        self.set_positions(self._positions)
        self._select_row(idx)

    # ── Interpolation overlay (non-destructive preview) ────────────────────

    def _interp_overlay_cache(self) -> tuple[list, list] | tuple[None, None]:
        """Compute and cache (dot_positions, dense_curve); return (None, None) on failure."""
        if not self._positions:
            return None, None
        spacing = self.interp_edit.value()
        if spacing <= 0:
            return None, None
        if not hasattr(self, '_cached_interp') or self._cached_interp is None:
            try:
                dots  = catmull_rom_resample(self._positions, spacing)
                curve = catmull_rom_dense_path(self._positions)
                self._cached_interp = (dots, curve)
            except Exception:
                self._cached_interp = None
        if self._cached_interp is None:
            return None, None
        return self._cached_interp

    def _on_spacing_changed(self):
        self._cached_interp = None
        self._on_interp_overlay_toggled()

    def _on_interp_overlay_toggled(self, _=None):
        if self.interp_overlay_cb.isChecked():
            dots, curve = self._interp_overlay_cache()
            self.map_widget.set_interpolated_path(
                dots, curve=curve, show_normals=self.interp_normals_cb.isChecked()
            )
        else:
            self.map_widget.set_interpolated_path(None)

    def _save_interp_to_file(self):
        if not self._positions:
            QMessageBox.warning(self, "No positions", "Add positions first.")
            return
        result, _ = self._interp_overlay_cache()
        if not result:
            QMessageBox.warning(self, "No data", "Could not compute interpolated path.")
            return
        path, _ = QFileDialog.getSaveFileName(
            self, "Save Interpolated Positions", "",
            "CSV (*.csv);;JSON (*.json)",
        )
        if not path:
            return
        try:
            if path.endswith(".json"):
                import json as _json
                with open(path, "w") as f:
                    _json.dump(result, f, indent=2)
            else:
                xn = self._axis_names.get("x", "x")
                yn = self._axis_names.get("y", "y")
                zn = self._axis_names.get("z", "z")
                with open(path, "w") as f:
                    f.write(f"{xn},{yn},{zn},nx,ny,role,name\n")
                    for p in result:
                        f.write(f"{p.get('x',0)},{p.get('y',0)},{p.get('z',0)},"
                                f"{p.get('nx',0)},{p.get('ny',0)},"
                                f"{p.get('role','Sample')},{p.get('name','')}\n")
        except Exception as e:
            QMessageBox.warning(self, "Save Error", str(e))

    # ── Table management ───────────────────────────────────────────────────

    def _refresh_table(self):
        self._updating = True
        self.table.setUpdatesEnabled(False)
        self.table.setRowCount(len(self._positions))
        for r, pos in enumerate(self._positions):
            # Existing items are updated in place (this also runs from inside
            # itemChanged, where replacing the edited item would be unsafe).
            # Column 0: read-only sequence number
            idx_item = self.table.item(r, 0)
            if idx_item is None:
                idx_item = QTableWidgetItem()
                idx_item.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable)
                idx_item.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
                self.table.setItem(r, 0, idx_item)
            idx_item.setText(str(r + 1))
            # Columns 1+: position fields
            for c, field in enumerate(_TABLE_FIELDS):
                text = str(pos.get(field, ""))
                item = self.table.item(r, c + 1)
                if item is None:
                    self.table.setItem(r, c + 1, QTableWidgetItem(text))
                elif item.text() != text:
                    item.setText(text)
        self.table.setUpdatesEnabled(True)
        self._updating = False

    def eventFilter(self, watched, event):
        if watched in (self.table.viewport(), self.table.verticalHeader().viewport()):
            if self._row_drag_event(watched, event):
                return True
        if watched in (self.table, self.table.viewport()):
            if event.type() == QEvent.Type.KeyPress:
                if event.matches(QKeySequence.StandardKey.Copy):
                    self._copy_cells()
                    return True
                if event.matches(QKeySequence.StandardKey.Paste):
                    self._paste_cells()
                    return True
                if event.key() in (Qt.Key.Key_Delete, Qt.Key.Key_Backspace):
                    # Only whole selected rows are deleted; a cell/column selection
                    # is never wiped by Delete (coordinates would silently become 0).
                    if self._full_selected_rows():
                        self._delete_selected()
                    return True
        return super().eventFilter(watched, event)

    def _item_changed(self, item):
        if self._updating:
            return
        row   = item.row()
        col   = item.column()
        if col == _IDX_COL:      # read-only sequence column — ignore
            return
        if row >= len(self._positions):
            return
        field = _TABLE_FIELDS[col - 1]  # offset by leading "#" column
        text  = item.text()
        # Fill every selected cell in this column when the edited cell is part
        # of a multi-cell selection (spreadsheet "type once, fill selection").
        rows = sorted({i.row() for i in self.table.selectedIndexes() if i.column() == col})
        if row not in rows:
            rows = [row]
        updates = {}
        for r in rows:
            if r >= len(self._positions):
                continue
            new = self._cell_value(field, text, self._positions[r].get(field))
            if new is None:          # invalid number: keep the old value
                continue
            updates[(r, field)] = new
        if not updates:
            QApplication.beep()
        self._apply_updates(updates)

    def _commit(self, selected_row: int | None = None):
        self._positions = normalize_positions(self._positions)
        self.map_widget.set_positions(self._positions)
        if selected_row is not None:
            self.map_widget.set_selected_row(selected_row)
        self.positionsChanged.emit(self.positions())

    def _selection_changed(self):
        rows = self._selected_rows()
        self.map_widget.set_selected_rows(rows)

    def _select_row(self, row: int):
        self.table.selectRow(row)
        self.map_widget.set_selected_row(row)

    def _select_rows_from_map(self, rows: list):
        sm = self.table.selectionModel()
        sm.clearSelection()
        for r in rows:
            idx = self.table.model().index(r, 0)
            sm.select(idx, QItemSelectionModel.SelectionFlag.Select |
                          QItemSelectionModel.SelectionFlag.Rows)
        if rows:
            self.table.scrollToItem(self.table.item(rows[0], 0))
            self.map_widget.set_selected_rows(rows)

    def _selected_rows(self) -> list:
        """Rows touched by the selection (any selected cell counts)."""
        return sorted({idx.row() for idx in self.table.selectionModel().selectedIndexes()})

    def _full_selected_rows(self) -> list:
        """Rows that are selected end to end (row-number header / Select All)."""
        return sorted({idx.row() for idx in self.table.selectionModel().selectedRows()})

    # ── Spreadsheet editing ────────────────────────────────────────────────

    _REL_OP = re.compile(r"^\s*([+\-*/])=\s*(.+)$")

    @classmethod
    def _cell_value(cls, field: str, text: str, old):
        """Value for one cell after entering *text*; None if invalid.

        Numeric columns accept a number, or a relative edit applied to the cell's
        own value: '+=0.5', '-=0.5', '*=2', '/=2'."""
        if field not in NUMERIC_FIELDS:
            return text
        m = cls._REL_OP.match(text)
        try:
            if m:
                op, arg = m.group(1), float(m.group(2))
                cur = float(old or 0.0)
                if op == "+":
                    return cur + arg
                if op == "-":
                    return cur - arg
                if op == "*":
                    return cur * arg
                return cur / arg if arg != 0 else None
            return float(text.strip())
        except (TypeError, ValueError):
            return None

    def _apply_updates(self, updates: dict, extra_rows: int = 0):
        """Apply {(row, field): value} as one undo step and keep the selection."""
        if not updates and not extra_rows:
            self._refresh_table_keep_selection()
            return
        self._push_undo()
        for _ in range(extra_rows):
            self._positions.append(blank_position(len(self._positions)))
        for (r, field), v in updates.items():
            if 0 <= r < len(self._positions):
                self._positions[r][field] = v
        self._positions = normalize_positions(self._positions)
        self._refresh_table_keep_selection()
        self.map_widget.set_positions(self._positions)
        self.map_widget.set_selected_rows(self._selected_rows())
        self.positionsChanged.emit(self.positions())

    def _refresh_table_keep_selection(self):
        sm = self.table.selectionModel()
        sel = sm.selection()
        cur = self.table.currentIndex()
        self._refresh_table()
        sm.select(sel, QItemSelectionModel.SelectionFlag.ClearAndSelect)
        if cur.isValid():
            sm.setCurrentIndex(cur, QItemSelectionModel.SelectionFlag.NoUpdate)

    def _selected_cells(self, editable_only: bool = True) -> list:
        return sorted((i.row(), i.column()) for i in self.table.selectedIndexes()
                      if not editable_only or i.column() != _IDX_COL)

    def _copy_cells(self):
        cells = self._selected_cells(editable_only=False)
        if not cells:
            return
        r0 = min(r for r, _ in cells); r1 = max(r for r, _ in cells)
        c0 = min(c for _, c in cells); c1 = max(c for _, c in cells)
        chosen = set(cells)
        lines = []
        for r in range(r0, r1 + 1):
            row = []
            for c in range(c0, c1 + 1):
                it = self.table.item(r, c)
                row.append(it.text() if (r, c) in chosen and it is not None else "")
            lines.append("\t".join(row))
        QApplication.clipboard().setText("\n".join(lines))

    def _paste_cells(self):
        text = QApplication.clipboard().text()
        if not text:
            return
        block = [ln.split("\t") for ln in text.rstrip("\r\n").replace("\r\n", "\n").split("\n")]
        cells = self._selected_cells()
        updates = {}
        bad = 0
        if len(block) == 1 and len(block[0]) == 1 and len(cells) > 1:
            # one value → fill every selected cell
            for r, c in cells:
                field = _TABLE_FIELDS[c - 1]
                v = self._cell_value(field, block[0][0], self._positions[r].get(field))
                if v is None:
                    bad += 1
                else:
                    updates[(r, field)] = v
            self._apply_updates(updates)
        else:
            if cells:
                r0, c0 = min(r for r, _ in cells), min(c for _, c in cells)
            else:
                cur = self.table.currentIndex()
                r0, c0 = (cur.row(), cur.column()) if cur.isValid() else (len(self._positions), 1)
            c0 = max(c0, 1)                         # never paste into "#"
            extra = max(0, r0 + len(block) - len(self._positions))
            for dr, vals in enumerate(block):
                for dc, val in enumerate(vals):
                    c = c0 + dc
                    if c > len(_TABLE_FIELDS):
                        break
                    r = r0 + dr
                    field = _TABLE_FIELDS[c - 1]
                    old = self._positions[r].get(field) if r < len(self._positions) else 0.0
                    v = self._cell_value(field, val, old)
                    if v is None:
                        bad += 1
                    else:
                        updates[(r, field)] = v
            self._apply_updates(updates, extra_rows=extra)
            # select the pasted block
            sm = self.table.selectionModel()
            sm.clearSelection()
            last_c = min(c0 + max(len(v) for v in block) - 1, len(_TABLE_FIELDS))
            from PyQt6.QtCore import QItemSelection
            sm.select(QItemSelection(self.table.model().index(r0, c0),
                                     self.table.model().index(r0 + len(block) - 1, last_c)),
                      QItemSelectionModel.SelectionFlag.ClearAndSelect)
        if bad:
            QMessageBox.warning(self, "Paste",
                                f"{bad} value(s) were not valid numbers and were skipped.")

    def _bulk_numeric(self, op: str):
        """Context-menu helper: add / multiply / set the selected x/y/z cells."""
        cells = [(r, c) for r, c in self._selected_cells()
                 if _TABLE_FIELDS[c - 1] in NUMERIC_FIELDS]
        if not cells:
            QMessageBox.information(self, "Edit Cells", "Select x, y or z cells first.")
            return
        titles = {"+": ("Add to Selected", "Add (use negative to subtract):", 0.0),
                  "*": ("Multiply Selected", "Multiply by:", 1.0),
                  "=": ("Set Selected", "Set value:", 0.0)}
        title, label, default = titles[op]
        val, ok = QInputDialog.getDouble(self, title, f"{label}\n({len(cells)} cells)",
                                         default, -1e9, 1e9, 4)
        if not ok:
            return
        text = f"{op}={val!r}" if op != "=" else repr(val)
        updates = {}
        for r, c in cells:
            field = _TABLE_FIELDS[c - 1]
            v = self._cell_value(field, text, self._positions[r].get(field))
            if v is not None:
                updates[(r, field)] = v
        self._apply_updates(updates)

    # ── Row move by drag ────────────────────────────────────────────────────
    # Press on the row number (or "#" cell) of a selected row and drag: every
    # selected row moves, as one block, to the gap under the blue line.
    # Pressing an unselected row number keeps the normal select behaviour.

    def _row_drag_event(self, watched, event) -> bool:
        vh = self.table.verticalHeader()
        on_header = watched is vh.viewport()
        et = event.type()
        if et == QEvent.Type.MouseButtonPress:
            if (event.button() != Qt.MouseButton.LeftButton
                    or event.modifiers() & (Qt.KeyboardModifier.ShiftModifier |
                                            Qt.KeyboardModifier.ControlModifier)):
                return False
            pos = event.position().toPoint()
            row = vh.logicalIndexAt(pos.y())
            if not on_header and self.table.columnAt(pos.x()) != _IDX_COL:
                return False
            rows = self._full_selected_rows()
            if row < 0 or row not in rows:
                return False
            self._row_drag = {"rows": rows, "press_row": row, "start": pos,
                              "active": False, "gap": None}
            return True                     # keep the selection as it is
        if self._row_drag is None:
            return False
        if et == QEvent.Type.MouseMove:
            pos = event.position().toPoint()
            d = self._row_drag
            if not d["active"]:
                if (pos - d["start"]).manhattanLength() < QApplication.startDragDistance():
                    return True
                d["active"] = True
                self.table.viewport().setCursor(Qt.CursorShape.ClosedHandCursor)
                vh.viewport().setCursor(Qt.CursorShape.ClosedHandCursor)
            h = vh.viewport().height()
            sb = self.table.verticalScrollBar()
            if pos.y() < 12:                # auto-scroll near the edges
                sb.setValue(sb.value() - 1)
            elif pos.y() > h - 12:
                sb.setValue(sb.value() + 1)
            d["gap"] = self._drop_gap(pos.y())
            self._show_drop_line(d["gap"])
            return True
        if et == QEvent.Type.MouseButtonRelease:
            d, self._row_drag = self._row_drag, None
            for line in self._drop_lines:
                line.hide()
            self.table.viewport().unsetCursor()
            vh.viewport().unsetCursor()
            if d["active"] and d["gap"] is not None:
                self._move_rows_to(d["rows"], d["gap"])
            else:                           # plain click on a selected row
                self._select_rows_from_map([d["press_row"]])
            return True
        return False

    def _drop_gap(self, y: int) -> int:
        """Insertion gap (0..rowCount) for a viewport y coordinate."""
        vh = self.table.verticalHeader()
        n = self.table.rowCount()
        row = vh.logicalIndexAt(y)
        if row < 0:
            return 0 if y < 0 or n == 0 or y < vh.sectionViewportPosition(0) else n
        mid = vh.sectionViewportPosition(row) + vh.sectionSize(row) / 2
        return row + 1 if y > mid else row

    def _show_drop_line(self, gap: int):
        vh = self.table.verticalHeader()
        n = self.table.rowCount()
        if n == 0:
            return
        if gap < n:
            y = vh.sectionViewportPosition(gap)
        else:
            y = vh.sectionViewportPosition(n - 1) + vh.sectionSize(n - 1)
        for line in self._drop_lines:
            line.setGeometry(0, max(0, y - 1), line.parentWidget().width(), 3)
            line.show()
            line.raise_()

    def _move_rows_to(self, rows: list, gap: int):
        """Move the given rows, as one block in their current order, to `gap`."""
        rows = sorted(r for r in set(rows) if 0 <= r < len(self._positions))
        if not rows:
            return
        moving = set(rows)
        block = [self._positions[r] for r in rows]
        rest = [p for i, p in enumerate(self._positions) if i not in moving]
        at = gap - sum(1 for r in rows if r < gap)
        new_rows = list(range(at, at + len(block)))
        if new_rows == rows:
            self._select_rows_from_map(rows)
            return
        self._push_undo()
        self._positions = normalize_positions(rest[:at] + block + rest[at:])
        self._refresh_table()
        self._select_rows_from_map(new_rows)
        self.map_widget.set_positions(self._positions)
        self.positionsChanged.emit(self.positions())

    def _assign_role(self):
        role = self.bulk_role_combo.currentText()
        rows = self._selected_rows()
        self._push_undo()
        for r in rows:
            self._positions[r]["role"] = role
        saved = rows[:]
        self._refresh_table()
        self._restore_selection(saved, saved[0] if saved else 0)
        self.positionsChanged.emit(self.positions())

    # ── Row operations ─────────────────────────────────────────────────────

    def _add_row(self):
        self._push_undo()
        rows = self._selected_rows()
        idx  = rows[-1] + 1 if rows else len(self._positions)
        self._positions.insert(idx, blank_position(idx))
        self._positions = normalize_positions(self._positions)
        self.set_positions(self._positions)
        self._select_row(idx)

    def _add_from_map(self, x: float, y: float):
        self._push_undo()
        rows = self._selected_rows()
        z    = float(self._positions[rows[0]].get("z", 0)) if rows else 0.0
        idx  = len(self._positions)
        self._positions.append(PositionRecord(
            x=x, y=y, z=z, role="Sample", layout="freeform",
        ).to_dict())
        self.set_positions(self._positions)
        self._select_row(idx)

    def _move_to_position(self, row: int):
        """Move X/Y motors to the position at the given row index."""
        if self._station is None:
            QMessageBox.warning(self, "No Station", "Not connected to station.")
            return
        if row < 0 or row >= len(self._positions):
            return
        pos = self._positions[row]
        self._station.x_motor.move_to(float(pos.get("x", 0)))
        self._station.y_motor.move_to(float(pos.get("y", 0)))

    def _table_context_menu(self, point):
        """Right-click context menu on the position table."""
        row = self.table.rowAt(point.y())
        if row < 0:
            return
        menu = QMenu(self)
        act_move = menu.addAction("Move to Position")
        sel_rows = self._selected_rows()
        act_upd = menu.addAction("Update with Current Position")
        act_upd.setToolTip("Replace x/y/z of the selected row with the motor readbacks")
        act_upd.setEnabled(len(sel_rows) == 1)
        menu.addSeparator()
        n_num = sum(1 for _, c in self._selected_cells()
                    if _TABLE_FIELDS[c - 1] in NUMERIC_FIELDS)
        act_add = menu.addAction(f"Add to Selected Cells… ({n_num})")
        act_mul = menu.addAction(f"Multiply Selected Cells… ({n_num})")
        act_set = menu.addAction(f"Set Selected Cells… ({n_num})")
        for a in (act_add, act_mul, act_set):
            a.setEnabled(n_num > 0)
        menu.addSeparator()
        act_copy  = menu.addAction("Copy\tCtrl+C")
        act_paste = menu.addAction("Paste\tCtrl+V")
        menu.addSeparator()
        n_sel = len(self._selected_rows())
        act_save = menu.addAction(f"Save Selected As… ({n_sel} rows)")
        act_save.setEnabled(n_sel > 0)
        chosen = menu.exec(self.table.viewport().mapToGlobal(point))
        if chosen == act_move:
            self._move_to_position(row)
        elif chosen == act_upd:
            self._update_row_from_stage(sel_rows[0])
        elif chosen == act_add:
            self._bulk_numeric("+")
        elif chosen == act_mul:
            self._bulk_numeric("*")
        elif chosen == act_set:
            self._bulk_numeric("=")
        elif chosen == act_copy:
            self._copy_cells()
        elif chosen == act_paste:
            self._paste_cells()
        elif chosen == act_save:
            self._save_selected_as()

    def _delete_selected(self):
        self._push_undo()
        rows = sorted(self._selected_rows(), reverse=True)
        if not rows:
            return
        target = min(rows)  # row to land on after deletion
        for r in rows:
            if 0 <= r < len(self._positions):
                self._positions.pop(r)
        self._positions = normalize_positions(self._positions)
        self._refresh_table()
        self.map_widget.set_positions(self._positions)
        self.positionsChanged.emit(self.positions())
        if self._positions:
            self._select_row(min(target, len(self._positions) - 1))

    def _duplicate_selected(self):
        self._push_undo()
        rows = self._selected_rows()
        if not rows:
            return
        r   = rows[-1]
        pos = dict(self._positions[r])
        pos["name"] = str(pos.get("name", "")) + "_copy"
        self._positions.insert(r + 1, pos)
        self.set_positions(self._positions)
        self._select_row(r + 1)

    def _move_selected(self, delta: int):
        self._push_undo()
        rows = self._selected_rows()
        if not rows:
            return
        if delta > 0:
            boundary = max(rows) + 1
            if boundary >= len(self._positions):
                return
            # Shift item just below the block to just above it
            self._positions.insert(min(rows), self._positions.pop(boundary))
            new_rows = [r + 1 for r in rows]
        else:
            boundary = min(rows) - 1
            if boundary < 0:
                return
            # Shift item just above the block to just below it
            self._positions.insert(max(rows), self._positions.pop(boundary))
            new_rows = [r - 1 for r in rows]
        self.set_positions(self._positions)
        self._restore_selection(new_rows, new_rows[0])

    # ── File operations ────────────────────────────────────────────────────

    def _new(self):
        if self._confirm_replace():
            self.set_positions([])

    def _open(self):
        path, _ = QFileDialog.getOpenFileName(
            self, "Open Positions", "",
            "All supported (*.csv *.json *.pos);;CSV (*.csv);;JSON (*.json);;POS (*.pos)",
        )
        if not path:
            return
        if not self._confirm_replace():
            return
        try:
            self.load_positions(path)
        except Exception as e:
            QMessageBox.critical(self, "Load Error", str(e))

    # One CSV serves EasyBluesky, FrameByFrame and this app (see position_io).
    _CSV_FILTER = "CSV (*.csv)"

    def _csv_path(self, title: str) -> str:
        start = str(self._current_path) if self._current_path else ""
        path, _ = QFileDialog.getSaveFileName(self, title, start, self._CSV_FILTER)
        if path and not path.lower().endswith(".csv"):
            path += ".csv"
        return path

    def _names_ok(self, positions, table_rows=None) -> bool:
        """Warn about names FrameByFrame can't use; True = go ahead and save.

        table_rows maps an index in `positions` to its table row (Save Selected).
        "Fix Names" cancels the save and selects the offending rows.
        """
        problems = check_names(positions,
                               [r + 1 for r in table_rows] if table_rows else None)
        if not problems:
            return True
        rows = [table_rows[i] if table_rows else i for i, _ in problems]
        lines = [f"Row {r + 1}: {msg}" for r, (_, msg) in zip(rows, problems)]
        shown = lines[:12]
        if len(lines) > 12:
            shown.append(f"… and {len(lines) - 12} more")
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Warning)
        box.setWindowTitle("Check Sample Names")
        box.setText(f"{len(problems)} name problem(s). FrameByFrame uses the name "
                    "as the output name, so measured rows need a unique, "
                    "non-blank, file-name-safe name.")
        box.setInformativeText("\n".join(shown))
        fix = box.addButton("Fix Names", QMessageBox.ButtonRole.RejectRole)
        box.addButton("Save Anyway", QMessageBox.ButtonRole.AcceptRole)
        box.setDefaultButton(fix)
        box.exec()
        if box.clickedButton() is fix:
            self._select_rows_from_map(sorted(set(rows)))
            return False
        return True

    def _report_saved(self, path, positions):
        n_skip = sum(1 for p in positions if is_skipped(p))
        msg = f"Saved {len(positions) - n_skip} positions"
        if n_skip:
            msg += f" (+{n_skip} Skip rows commented out)"
        msg += f" → {path}"
        win = self.window()
        if hasattr(win, "statusBar"):
            win.statusBar().showMessage(msg, 8000)
        self.save_status.emit(msg)

    def _save(self):
        """Save to the current CSV; asks for a file the first time."""
        if not self._names_ok(self._positions):
            return
        path = str(self._current_path) if self._current_path else ""
        if not path.lower().endswith(".csv"):     # never overwrite a JSON/POS source
            path = self._csv_path("Save Positions CSV")
            if not path:
                return
        try:
            self.save_positions(path)
            self._report_saved(path, self._positions)
        except Exception as e:
            QMessageBox.critical(self, "Save Error", str(e))

    def _save_as(self):
        if not self._names_ok(self._positions):
            return
        path = self._csv_path("Save Positions CSV As")
        if not path:
            return
        try:
            self.save_positions(path)
            self._report_saved(path, self._positions)
        except Exception as e:
            QMessageBox.critical(self, "Save Error", str(e))

    def _save_selected_as(self):
        rows = self._selected_rows()
        if not rows:
            QMessageBox.information(self, "Save Selected", "Select one or more rows first.")
            return
        rows = [r for r in rows if r < len(self._positions)]
        selected = [self._positions[r] for r in rows]
        if not self._names_ok(selected, table_rows=rows):
            return
        path = self._csv_path(f"Save {len(rows)} Selected Positions")
        if not path:
            return
        # Deliberately leaves _current_path alone so File > Save still writes the full list.
        try:
            save_positions(path, selected, axis_names=self._axis_names)
            self._add_recent(str(path))
            self._report_saved(path, selected)
        except Exception as e:
            QMessageBox.critical(self, "Save Error", str(e))

    def _save_as_split(self):
        positions = self.positions()
        if not positions:
            QMessageBox.warning(self, "No Positions", "No positions to save.")
            return
        if not self._names_ok(positions):
            return

        dlg = QDialog(self)
        dlg.setWindowTitle("Save Split CSV")
        form = QFormLayout(dlg)

        total_lbl = QLabel(f"Total points: {len(positions)}")
        form.addRow(total_lbl)

        chunk_spin = QSpinBox()
        chunk_spin.setRange(10, 10000)
        chunk_spin.setValue(200)
        chunk_spin.setSuffix(" pts / file")
        form.addRow("Points per file:", chunk_spin)

        preview_lbl = QLabel()
        form.addRow("Files to create:", preview_lbl)

        def _update():
            import math
            n = math.ceil(len(positions) / chunk_spin.value())
            preview_lbl.setText(str(n))
        chunk_spin.valueChanged.connect(_update)
        _update()

        bbox = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        bbox.accepted.connect(dlg.accept)
        bbox.rejected.connect(dlg.reject)
        form.addRow(bbox)

        if dlg.exec() != QDialog.DialogCode.Accepted:
            return

        path, _ = QFileDialog.getSaveFileName(
            self, "Save Split CSV — choose base filename", "", "CSV (*.csv)")
        if not path:
            return

        try:
            stem_path, ext = os.path.splitext(path)
            size = chunk_spin.value()
            n_files = 0
            for i in range(0, len(positions), size):
                n_files += 1
                save_positions(f"{stem_path}_{n_files:03d}{ext or '.csv'}",
                               positions[i:i + size], axis_names=self._axis_names)
            stem = os.path.splitext(os.path.basename(path))[0]
            QMessageBox.information(self, "Saved",
                f"Saved {len(positions)} points as {n_files} files:\n"
                f"{stem}_001.csv … {stem}_{n_files:03d}.csv")
        except Exception as e:
            QMessageBox.critical(self, "Save Error", str(e))

    # ── Templates ──────────────────────────────────────────────────────────

    def _apply_template(self):
        tmpl = self.template_combo.currentText()
        if tmpl == "Freeform":
            if not self._confirm_replace():
                return
            self.set_positions([blank_position(i) for i in range(5)])
        elif tmpl == "Capillary Linear":
            result = self._capillary_dialog()
            if result is not None:
                if not self._confirm_replace():
                    return
                self.set_positions(result)
        elif tmpl == "Rack Builder":
            dlg = RackBuilderDialog(self._positions if self._positions else None, parent=self)
            if dlg.exec() == QDialog.DialogCode.Accepted:
                self.set_positions(dlg.result_positions)
        elif tmpl == "Chip":
            if not self._confirm_replace():
                return
            self.set_positions([blank_position(i, layout="chip") for i in range(10)])
        elif tmpl == "Grid Scan":
            result = self._grid_dialog()
            if result is not None:
                if not self._confirm_replace():
                    return
                self.set_positions(result)

    def _capillary_dialog(self):
        dlg = QDialog(self)
        dlg.setWindowTitle("Capillary Linear Template")
        form = QFormLayout(dlg)

        count_spin = QSpinBox()
        count_spin.setRange(1, 200)
        count_spin.setValue(13)
        form.addRow("Count:", count_spin)

        spacing_spin = QDoubleSpinBox()
        spacing_spin.setRange(-999, 999)
        spacing_spin.setDecimals(3)
        spacing_spin.setValue(1.0)
        form.addRow("Spacing (mm):", spacing_spin)

        start_x = QDoubleSpinBox(); start_x.setRange(-9999, 9999); start_x.setDecimals(3)
        start_y = QDoubleSpinBox(); start_y.setRange(-9999, 9999); start_y.setDecimals(3)
        start_z = QDoubleSpinBox(); start_z.setRange(-9999, 9999); start_z.setDecimals(3)
        form.addRow("Start X (mm):", start_x)
        form.addRow("Start Y (mm):", start_y)
        form.addRow("Start Z (mm):", start_z)

        axis_combo = QComboBox()
        axis_combo.addItems(["x", "y"])
        form.addRow("Axis:", axis_combo)

        bbox = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        bbox.accepted.connect(dlg.accept)
        bbox.rejected.connect(dlg.reject)
        form.addRow(bbox)

        if dlg.exec() != QDialog.DialogCode.Accepted:
            return None

        n       = count_spin.value()
        spacing = spacing_spin.value()
        sx      = start_x.value()
        sy      = start_y.value()
        sz      = start_z.value()
        axis    = axis_combo.currentText()
        result  = []
        for i in range(n):
            x = sx + (i * spacing if axis == "x" else 0.0)
            y = sy + (i * spacing if axis == "y" else 0.0)
            result.append(PositionRecord(
                x=x, y=y, z=sz, role="Sample", layout="capillary_linear",
            ).to_dict())
        return result

    def _grid_dialog(self):
        # Read current motor positions as default start coordinates
        cur_x = cur_y = cur_z = 0.0
        try:
            if self._station is not None:
                cur_x = float(self._station.x_motor.rbv_lbl.text())
                cur_y = float(self._station.y_motor.rbv_lbl.text())
                cur_z = float(self._station.z_motor.rbv_lbl.text())
        except (ValueError, AttributeError):
            pass

        dlg = QDialog(self)
        dlg.setWindowTitle("Grid Scan Template")
        form = QFormLayout(dlg)

        def _dspin(lo=-9999, hi=9999, val=0.0, dec=3):
            s = QDoubleSpinBox()
            s.setRange(lo, hi); s.setDecimals(dec); s.setValue(val)
            return s

        x0s = _dspin(val=cur_x);  form.addRow("Start X  — left (mm):", x0s)
        y0s = _dspin(val=cur_y);  form.addRow("Start Y  — top  (mm):", y0s)
        cz  = _dspin(val=cur_z);  form.addRow("Z (mm):", cz)

        form.addRow(QLabel(""))   # spacer

        width  = _dspin(lo=0.001, hi=9999, val=2.0);  form.addRow("Width  X (mm):", width)
        height = _dspin(lo=0.001, hi=9999, val=2.0);  form.addRow("Height Y (mm):", height)
        step_x = _dspin(lo=0.001, hi=9999, val=0.1);  form.addRow("Step X (mm):", step_x)
        step_y = _dspin(lo=0.001, hi=9999, val=0.1);  form.addRow("Step Y (mm):", step_y)

        form.addRow(QLabel(""))

        snake_combo = QComboBox()
        snake_combo.addItems([
            "X-major snake  (rows →, alternate direction)",
            "X-major unidirectional  (rows →, same direction)",
            "Y-major snake  (columns ↓, alternate direction)",
            "Y-major unidirectional  (columns ↓, same direction)",
        ])
        form.addRow("Scan pattern:", snake_combo)

        # live point-count label
        count_lbl = QLabel()
        form.addRow("Points:", count_lbl)

        def _update_count():
            try:
                nx = max(1, round(width.value() / step_x.value()) + 1)
                ny = max(1, round(height.value() / step_y.value()) + 1)
                count_lbl.setText(f"{nx} × {ny} = {nx*ny}")
            except ZeroDivisionError:
                count_lbl.setText("—")

        for w in (width, height, step_x, step_y):
            w.valueChanged.connect(_update_count)
        _update_count()

        bbox = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        bbox.accepted.connect(dlg.accept)
        bbox.rejected.connect(dlg.reject)
        form.addRow(bbox)

        if dlg.exec() != QDialog.DialogCode.Accepted:
            return None

        nx = max(1, round(width.value() / step_x.value()) + 1)
        ny = max(1, round(height.value() / step_y.value()) + 1)
        x0 = x0s.value()
        y0 = y0s.value()
        dx = width.value()  / (nx - 1) if nx > 1 else 0.0
        dy = height.value() / (ny - 1) if ny > 1 else 0.0
        z  = cz.value()
        pattern = snake_combo.currentText()

        result = []
        n = 0
        if pattern.startswith("X-major"):
            snake = "snake" in pattern
            for j in range(ny):
                y = y0 + j * dy
                xs_row = (range(nx - 1, -1, -1) if (snake and j % 2 == 1)
                          else range(nx))
                for i in xs_row:
                    x = x0 + i * dx
                    result.append(PositionRecord(
                        x=round(x, 6), y=round(y, 6), z=round(z, 6),
                        role="Sample", layout="grid_scan",
                    ).to_dict())
                    n += 1
        else:
            snake = "snake" in pattern
            for i in range(nx):
                x = x0 + i * dx
                ys_col = (range(ny - 1, -1, -1) if (snake and i % 2 == 1)
                          else range(ny))
                for j in ys_col:
                    y = y0 + j * dy
                    result.append(PositionRecord(
                        x=round(x, 6), y=round(y, 6), z=round(z, 6),
                        role="Sample", layout="grid_scan",
                    ).to_dict())
                    n += 1
        return result

    def _confirm_replace(self) -> bool:
        if not self._positions:
            return True
        reply = QMessageBox.question(
            self, "Replace positions?",
            "This will replace all current positions. Continue?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        return reply == QMessageBox.StandardButton.Yes

    def _restore_selection(self, rows: list, primary: int):
        sm = self.table.selectionModel()
        sm.clearSelection()
        for r in rows:
            idx = self.table.model().index(r, 0)
            sm.select(
                idx,
                QItemSelectionModel.SelectionFlag.Select |
                QItemSelectionModel.SelectionFlag.Rows,
            )
        if 0 <= primary < self.table.rowCount():
            self.table.scrollToItem(self.table.item(primary, 0))
