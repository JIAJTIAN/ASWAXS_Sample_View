# beam_ioc.py — In-process soft IOC that publishes beam-centre pixel coordinates.
# PVs (readable by any EPICS client on the local network):
#   ASWAXS:Beam:X   — beam centre column (pixel)
#   ASWAXS:Beam:Y   — beam centre row    (pixel)
# Start with BeamIOC(); update with set_beam(x, y).

import threading

try:
    from pcaspy import SimpleServer, Driver as _Driver
    _PCASPY_OK = True
except ImportError:
    _PCASPY_OK = False
    _Driver = object  # fallback base so the class definition below doesn't fail

_PREFIX  = "ASWAXS:"
_DB = {
    "Beam:X": {"type": "float", "prec": 1, "unit": "px", "desc": "Beam centre X (pixel)"},
    "Beam:Y": {"type": "float", "prec": 1, "unit": "px", "desc": "Beam centre Y (pixel)"},
}


class _BeamDriver(_Driver):
    def __init__(self):
        super().__init__()


class BeamIOC:
    """Thin wrapper around pcaspy.  Call set_beam(x, y) from the GUI thread."""

    def __init__(self):
        self._driver: _BeamDriver | None = None
        self._running = False
        if not _PCASPY_OK:
            print("[BeamIOC] pcaspy not available — local PVs disabled")
            return
        try:
            server = SimpleServer()
            server.createPV(_PREFIX, _DB)
            self._driver = _BeamDriver()
            t = threading.Thread(target=self._run, args=(server,), daemon=True)
            t.start()
            self._running = True
            print(f"[BeamIOC] PVs active: {_PREFIX}Beam:X / {_PREFIX}Beam:Y")
        except Exception as e:
            print(f"[BeamIOC] Failed to start: {e}")

    def set_beam(self, x: float, y: float):
        if self._driver is None:
            return
        self._driver.setParam("Beam:X", float(x))
        self._driver.setParam("Beam:Y", float(y))
        self._driver.updatePVs()

    @staticmethod
    def _run(server):
        import time
        while True:
            server.process(0.1)
            time.sleep(0.0)
