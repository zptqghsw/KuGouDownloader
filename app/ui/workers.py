"""Background QRunnable helpers for non-blocking API calls."""

from __future__ import annotations

from typing import Any, Callable

from PySide6.QtCore import QObject, QRunnable, Signal


class WorkerSignals(QObject):
    result = Signal(object)
    error = Signal(str)
    finished = Signal()


class FunctionWorker(QRunnable):
    """Run any blocking Python callable on QThreadPool and emit result/error safely."""

    def __init__(self, fn: Callable[..., Any], *args: Any, **kwargs: Any) -> None:
        super().__init__()
        self.fn = fn
        self.args = args
        self.kwargs = kwargs
        self.signals = WorkerSignals()

    def _safe_emit(self, sig, *args: Any) -> None:
        try:
            sig.emit(*args)
        except RuntimeError:
            # Widget / signal owner may already be destroyed on window close
            pass

    def run(self) -> None:
        try:
            res = self.fn(*self.args, **self.kwargs)
            self._safe_emit(self.signals.result, res)
        except Exception as exc:
            msg = str(exc) or exc.__class__.__name__
            self._safe_emit(self.signals.error, msg)
        finally:
            self._safe_emit(self.signals.finished)
