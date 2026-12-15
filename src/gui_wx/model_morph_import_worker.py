from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
import threading
from typing import Literal

import wx

from src.core.model_morph_import import (
    ModelMorphImportError,
    ModelMorphImportResult,
    parse_model_morph_candidates,
)


class ModelImportCancelToken:
    """Thread-safe cancellation token for PMX / PMD model morph import."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._cancel_requested = False

    @property
    def cancel_requested(self) -> bool:
        with self._lock:
            return self._cancel_requested

    def request_cancel(self) -> None:
        with self._lock:
            self._cancel_requested = True


@dataclass(frozen=True)
class ModelMorphImportWorkerResult:
    job_id: int
    request_revision: int
    status: Literal["completed", "cancelled", "failed"]
    result: ModelMorphImportResult | None = None
    error_code: str | None = None
    error_message: str | None = None

    @property
    def succeeded(self) -> bool:
        return self.status == "completed" and self.result is not None


class _OnceGate:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._claimed = False

    def claim(self) -> bool:
        with self._lock:
            if self._claimed:
                return False
            self._claimed = True
            return True


class ModelMorphImportWorker(threading.Thread):
    """Run PMX / PMD model morph import outside the wxPython UI thread."""

    def __init__(
        self,
        *,
        job_id: int,
        request_revision: int,
        model_path: Path | str,
        result_callback: Callable[[ModelMorphImportWorkerResult], None],
        cancel_token: ModelImportCancelToken | None = None,
        call_after: Callable[..., None] = wx.CallAfter,
    ) -> None:
        super().__init__(name=f"model-morph-import-{job_id}", daemon=True)
        self.job_id = job_id
        self.request_revision = request_revision
        self.model_path = Path(model_path)
        self.result_callback = result_callback
        self.cancel_token = (
            cancel_token if cancel_token is not None else ModelImportCancelToken()
        )
        self.call_after = call_after
        self._once_gate = _OnceGate()

    def cancel(self) -> None:
        self.cancel_token.request_cancel()

    def _emit(self, worker_result: ModelMorphImportWorkerResult) -> None:
        if self._once_gate.claim():
            self.call_after(self.result_callback, worker_result)

    def run(self) -> None:
        if self.cancel_token.cancel_requested:
            self._emit(
                ModelMorphImportWorkerResult(
                    job_id=self.job_id,
                    request_revision=self.request_revision,
                    status="cancelled",
                    result=None,
                    error_code="cancelled",
                    error_message="Model import was cancelled",
                )
            )
            return

        try:
            import_result = parse_model_morph_candidates(
                self.model_path,
                cancel_check=lambda: self.cancel_token.cancel_requested,
            )
        except ModelMorphImportError as error:
            if error.error_code == "cancelled" or self.cancel_token.cancel_requested:
                self._emit(
                    ModelMorphImportWorkerResult(
                        job_id=self.job_id,
                        request_revision=self.request_revision,
                        status="cancelled",
                        result=None,
                        error_code="cancelled",
                        error_message="Model import was cancelled",
                    )
                )
            else:
                self._emit(
                    ModelMorphImportWorkerResult(
                        job_id=self.job_id,
                        request_revision=self.request_revision,
                        status="failed",
                        result=None,
                        error_code=error.error_code,
                        error_message=error.message,
                    )
                )
            return
        except Exception as error:
            self._emit(
                ModelMorphImportWorkerResult(
                    job_id=self.job_id,
                    request_revision=self.request_revision,
                    status="failed",
                    result=None,
                    error_code="unexpected_error",
                    error_message=str(error) or error.__class__.__name__,
                )
            )
            return

        if self.cancel_token.cancel_requested:
            self._emit(
                ModelMorphImportWorkerResult(
                    job_id=self.job_id,
                    request_revision=self.request_revision,
                    status="cancelled",
                    result=None,
                    error_code="cancelled",
                    error_message="Model import was cancelled",
                )
            )
            return

        self._emit(
            ModelMorphImportWorkerResult(
                job_id=self.job_id,
                request_revision=self.request_revision,
                status="completed",
                result=import_result,
                error_code=None,
                error_message=None,
            )
        )


def is_stale_model_import_result(
    worker_result: ModelMorphImportWorkerResult,
    *,
    active_job_id: int,
    active_revision: int,
) -> bool:
    return (
        worker_result.job_id != active_job_id
        or worker_result.request_revision != active_revision
    )


__all__ = [
    "ModelImportCancelToken",
    "ModelMorphImportWorker",
    "ModelMorphImportWorkerResult",
    "is_stale_model_import_result",
]
