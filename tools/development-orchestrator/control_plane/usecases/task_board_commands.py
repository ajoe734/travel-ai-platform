from __future__ import annotations

import hashlib
import importlib.util
import os
import sys
import threading
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType
from typing import Any, Callable, Iterator, Mapping

from control_plane.infra.task_board_repo import task_board_transaction
from control_plane.infra.review_source import task_is_dispatch_eligible_for_agent


TaskBoardHandler = Callable[[dict[str, Any], list[str]], Any]


@dataclass(frozen=True)
class TaskBoardCommandRuntime:
    status_file: Path
    load_state: Callable[[], dict[str, Any]]
    save_state: Callable[[dict[str, Any]], None]
    sync_all: Callable[[dict[str, Any]], None]
    read_only_commands: Mapping[str, TaskBoardHandler]
    mutation_commands: Mapping[str, TaskBoardHandler]


@dataclass(frozen=True)
class TaskBoardCommandResult:
    returncode: int
    stdout: str = ""
    stderr: str = ""
    payload: Any = None

    @property
    def ok(self) -> bool:
        return self.returncode == 0

    @property
    def error(self) -> str:
        return self.stderr.strip() or self.stdout.strip() or "unknown error"


class TaskBoardCommandExecutor:
    """Canonical transaction boundary for every task-board command."""

    def __init__(self, runtime: TaskBoardCommandRuntime) -> None:
        self.runtime = runtime

    def execute(self, command: str, args: list[str]) -> int:
        self.execute_with_result(command, args)
        return 0

    def execute_with_result(self, command: str, args: list[str]) -> Any:
        handler = self.runtime.read_only_commands.get(command)
        if handler is not None:
            # The repository replaces the JSON atomically; readers need no writable lock.
            return handler(self.runtime.load_state(), args)

        handler = self.runtime.mutation_commands.get(command)
        if handler is None:
            raise SystemExit(f"Unknown command: {command}")

        with task_board_transaction(self.runtime.status_file):
            state = self.runtime.load_state()
            state_before = deepcopy(state)
            self._guard_worker_command(state, command, args)
            result = handler(state, args)
            self._record_worker_outcome(state, command, args)
            try:
                self.runtime.sync_all(state)
            except Exception:
                self.runtime.save_state(state_before)
                raise
        return result

    @staticmethod
    def _guard_worker_command(state: dict[str, Any], command: str, args: list[str]) -> None:
        role = os.environ.get("ORCH_DISPATCH_ROLE", "")
        if role not in {"owner", "reviewer"} or not os.environ.get("ORCH_RUN_ID"):
            return
        task_id = os.environ.get("ORCH_DISPATCH_TASK_ID", "")
        if command not in {"start", "progress", "note", "handoff", "approve", "reopen", "blocker", "system-block", "record-acceptance", "request-acceptance-review", "decline-acceptance-review"}:
            raise SystemExit("Dispatched workers must use their assigned task lifecycle commands")
        if not args or args[0] != task_id:
            raise SystemExit("Dispatched worker cannot mutate a different task")
        task = next((t for t in state.get("tasks", []) if t.get("id") == task_id), {})
        agent = os.environ.get("ORCH_DISPATCH_AGENT", "")
        if task.get(role) != agent or not task_is_dispatch_eligible_for_agent(
            task, agent, role, reopening=command == "reopen",
        ):
            raise SystemExit("Worker assignment changed; discard stale attempt")
        request = task.get("acceptance_review_request")
        # Match command_reopen's request-consuming path, before it can append
        # a resolution log or clear the frozen candidate/acceptance evidence.
        acceptance_review_reopen = (
            command == "reopen" and task.get("status") == "acceptance" and request is not None
            and (not isinstance(request, dict) or request.get("state") not in ("declined", "reopened"))
        )
        if command in {"request-acceptance-review", "decline-acceptance-review"} or acceptance_review_reopen:
            if os.environ.get("AI_NAME", "") != agent:
                raise SystemExit("Acceptance review command actor must match the dispatched agent")
            if command == "decline-acceptance-review" and role != "reviewer":
                raise SystemExit("Only a reviewer dispatch can decline acceptance review")
            if acceptance_review_reopen and role != "reviewer":
                raise SystemExit("Only a reviewer dispatch can reopen acceptance review")
        if role == "reviewer":
            for key in ("candidate_sha", "candidate_generation"):
                if str(task.get(key) or "") != os.environ.get(f"ORCH_DISPATCH_{key.upper()}", ""):
                    raise SystemExit("Review candidate changed; discard stale attempt")

    @staticmethod
    def _record_worker_outcome(state: dict[str, Any], command: str, args: list[str]) -> None:
        # Store evidence with the canonical transaction, never infer success from
        # the activity log (which may survive a rolled-back command).
        outcomes = {"handoff": "advanced", "approve": "advanced", "reopen": "advanced",
                    "request-acceptance-review": "progress", "decline-acceptance-review": "advanced",
                    "progress": "progress", "blocker": "blocked", "system-block": "blocked"}
        run_id = os.environ.get("ORCH_RUN_ID", "")
        if not run_id or command not in outcomes or not args:
            return
        task = next((t for t in state.get("tasks", []) if t.get("id") == args[0]), None)
        if task is None:
            return
        receipts = task.setdefault("worker_outcomes", {})
        previous = receipts.get(run_id) or {}
        if previous.get("outcome") == "advanced":
            return
        receipts[run_id] = {"outcome": outcomes[command], "command": command,
                            "agent": os.environ.get("ORCH_DISPATCH_AGENT") or os.environ.get("AI_NAME", ""),
                            "role": os.environ.get("ORCH_DISPATCH_ROLE", ""),
                            "candidate_sha": task.get("candidate_sha"),
                            "candidate_generation": task.get("candidate_generation"),
                            "summary": str(args[-1]), "at": task.get("last_update")}
        # Bound task history; one receipt per run, newer entries survive restart.
        while len(receipts) > 32:
            receipts.pop(next(iter(receipts)))


_MODULE_CACHE: dict[tuple[str, str], ModuleType] = {}
_MODULE_CACHE_LOCK = threading.Lock()
TASK_BOARD_SCRIPT = Path(__file__).resolve().parents[2] / "bin" / "ai_status.py"


@contextmanager
def _temporary_environ(values: Mapping[str, str]) -> Iterator[None]:
    previous = {key: os.environ.get(key) for key in values}
    os.environ.update(values)
    try:
        yield
    finally:
        for key, value in previous.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def _load_task_board_module(status_root: Path, script: Path) -> ModuleType:
    key = (str(status_root.resolve()), str(script.resolve()))
    with _MODULE_CACHE_LOCK:
        cached = _MODULE_CACHE.get(key)
        if cached is not None:
            return cached

        digest = hashlib.sha256("\0".join(key).encode("utf-8")).hexdigest()[:16]
        module_name = f"_drts_task_board_{digest}"
        spec = importlib.util.spec_from_file_location(module_name, script)
        if spec is None or spec.loader is None:
            raise RuntimeError(f"Unable to load task-board module at {script}")
        module = importlib.util.module_from_spec(spec)
        sys.modules[module_name] = module
        try:
            with _temporary_environ({"AI_STATUS_ROOT": str(status_root)}):
                spec.loader.exec_module(module)
        except Exception:
            sys.modules.pop(module_name, None)
            raise
        _MODULE_CACHE[key] = module
        return module


def run_task_board_command(
    config: dict[str, Any],
    command: str,
    args: list[str] | tuple[str, ...] = (),
    *,
    environ: Mapping[str, str] | None = None,
) -> TaskBoardCommandResult:
    """Invoke the canonical task-board command path without a subprocess."""

    paths = config.get("paths", {})
    status_value = paths.get("status_file")
    if not status_value:
        return TaskBoardCommandResult(2, stderr="Missing paths.status_file")
    status_file = Path(str(status_value)).expanduser().resolve()
    status_root = status_file.parent
    script = TASK_BOARD_SCRIPT
    if not script.exists():
        return TaskBoardCommandResult(2, stderr=f"Status command module not found at {script}")

    command_env = {str(key): str(value) for key, value in (environ or {}).items()}
    try:
        module = _load_task_board_module(status_root, script)
        with _temporary_environ(command_env):
            payload = module.execute_command(command, list(map(str, args)))
        return TaskBoardCommandResult(0, payload=payload)
    except SystemExit as exc:
        code = exc.code if isinstance(exc.code, int) else 1
        message = str(exc.code) if exc.code and not isinstance(exc.code, int) else ""
        return TaskBoardCommandResult(code, stderr=message)
    except Exception as exc:
        return TaskBoardCommandResult(1, stderr=f"{type(exc).__name__}: {exc}")
