"""Shared isolation fixtures for orchestrator runtime tests."""
from __future__ import annotations

import collections
import os
import shutil
import tempfile
from pathlib import Path
from unittest import mock

from control_plane.infra import worker_evidence


class DiskUsageIsolation:
    """Keep non-disk-guard runtime tests independent of host disk usage.

    Patches ``shutil.disk_usage`` with a healthy reading so runtime configs that
    auto-enable ``disk_guard`` (via ``paths.state_file``) do not read the host
    filesystem, while dedicated disk-guard tests can still override
    ``disk_usage_snapshot`` or ``shutil.disk_usage`` inside the test body.
    Safe when a test calls ``self.setUp()`` repeatedly inside ``subTest`` or
    registers ``mock.patch.stopall`` in ``addCleanup``.
    """

    _DiskUsage = collections.namedtuple("usage", ["total", "used", "free"])
    HEALTHY_DISK_USAGE = _DiskUsage(
        total=100 * (1024 ** 3),
        used=30 * (1024 ** 3),
        free=70 * (1024 ** 3),
    )

    def setUp(self) -> None:
        super().setUp()
        existing = getattr(self, "_disk_usage_patch", None)
        if existing is not None:
            existing.stop()
            self._disk_usage_patch = None
        disk_patch = mock.patch.object(
            shutil,
            "disk_usage",
            return_value=self.HEALTHY_DISK_USAGE,
        )
        disk_patch.start()
        self._disk_usage_patch = disk_patch
        if not getattr(self, "_disk_usage_cleanup_registered", False):
            self._disk_usage_cleanup_registered = True
            self.addCleanup(self._stop_disk_usage_isolation)

    def _stop_disk_usage_isolation(self) -> None:
        disk_patch = getattr(self, "_disk_usage_patch", None)
        self._disk_usage_patch = None
        self._disk_usage_cleanup_registered = False
        if disk_patch is not None:
            disk_patch.stop()


class DispatchEnvironmentIsolation:
    """Keep the invoking worker's dispatch context out of isolated test boards."""

    def setUp(self) -> None:
        super().setUp()
        environ = {
            key: value
            for key, value in os.environ.items()
            if key != "ORCH_RUN_ID" and not key.startswith("ORCH_DISPATCH_")
        }
        # Restore the inherited context even after setup or test failure. Tests
        # for dispatch fencing can still supply their own explicit context.
        env_patch = mock.patch.dict(os.environ, environ, clear=True)
        env_patch.start()
        self.addCleanup(env_patch.stop)


class EvidenceOutputIsolation:
    """Keep worker-failure evidence out of the canonical runtime during tests."""

    def setUp(self) -> None:
        super().setUp()
        self._evidence_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self._evidence_dir.cleanup)
        self._evidence_path_patch = mock.patch.object(
            worker_evidence,
            "evidence_path",
            side_effect=lambda run_id, config=None: Path(self._evidence_dir.name) / f"{run_id}.json",
        )
        self._evidence_path_patch.start()
        self.addCleanup(self._evidence_path_patch.stop)
