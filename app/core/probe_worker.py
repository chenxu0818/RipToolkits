"""Background FFprobe worker shared by the demux and remux pages.

``probe_source`` spawns FFprobe and reads the whole stream table.  On a large
MKV or a Blu-ray playlist that takes long enough to freeze the window when it
runs on the GUI thread.  This worker runs it off-thread and hands the result
back through a signal; ``token`` is echoed unchanged so callers can discard a
stale answer after the user changed the input in the meantime.
"""

from __future__ import annotations

from PySide6.QtCore import QThread, Signal

from .demux import probe_source


class ProbeWorker(QThread):
    """Run a single probe off the GUI thread.

    ``result`` carries ``(token, tracks, chapters, duration, error, resolved)``.
    ``token`` is an opaque object owned by the caller (an int generation on the
    demux page, an ``(input, generation)`` tuple on the remux page).
    """

    result = Signal(object, object, object, float, str, str)

    def __init__(self, token, path: str, ffprobe: str, playlist_path: str = "", parent=None):
        super().__init__(parent)
        self.token = token
        self.path = path
        self.ffprobe = ffprobe
        self.playlist_path = playlist_path

    def run(self) -> None:
        try:
            tracks, chapters, duration, error, resolved = probe_source(
                self.path, self.ffprobe, self.playlist_path or None
            )
        except Exception as exc:  # a background probe must never crash the app
            tracks, chapters, duration = [], [], 0.0
            error = f"Probe error: {exc}"
            resolved = self.path
        self.result.emit(self.token, tracks, chapters, duration, error, resolved)
