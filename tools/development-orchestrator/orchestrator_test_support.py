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


class ResourceGuardInputIsolation:
    """Keep general runtime tests independent of host cgroup/memory probes.

    Patches only the host probe inputs read by ``maintain_resource_guard`` on
    ``control_plane.runtime.supervisor_runtime`` without disabling
    ``resource_guard``, changing thresholds, or mocking ``maintain_resource_guard``
    itself. Tests can still populate ``state["resource_guard"]``, override the
    probes, or mock ``maintain_resource_guard`` directly. Safe when
    ``self.setUp()`` is called repeatedly inside ``subTest`` loops.
    """

    HEALTHY_HOST_AVAILABLE_BYTES = 16 * (1024 ** 3)
    HEALTHY_MEMORY_PRESSURE_AVG10 = 0.0

    def setUp(self) -> None:
        super().setUp()
        from control_plane.runtime import supervisor_runtime as _supervisor_runtime

        self._stop_resource_guard_input_patches()
        patches = (
            mock.patch.object(_supervisor_runtime, "_current_cgroup_path", return_value=None),
            mock.patch.object(
                _supervisor_runtime,
                "_host_available_memory_bytes",
                return_value=self.HEALTHY_HOST_AVAILABLE_BYTES,
            ),
            mock.patch.object(
                _supervisor_runtime,
                "_read_memory_pressure_avg10",
                return_value=self.HEALTHY_MEMORY_PRESSURE_AVG10,
            ),
        )
        for patch in patches:
            patch.start()
        self._resource_guard_input_patches = patches
        if not getattr(self, "_resource_guard_cleanup_registered", False):
            self._resource_guard_cleanup_registered = True
            self.addCleanup(self._stop_resource_guard_input_isolation)

    def _stop_resource_guard_input_patches(self) -> None:
        patches = getattr(self, "_resource_guard_input_patches", None)
        self._resource_guard_input_patches = None
        if patches:
            for patch in reversed(patches):
                patch.stop()

    def _stop_resource_guard_input_isolation(self) -> None:
        self._stop_resource_guard_input_patches()
        self._resource_guard_cleanup_registered = False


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
