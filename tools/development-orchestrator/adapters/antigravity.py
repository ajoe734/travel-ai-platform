from __future__ import annotations

import os
from pathlib import Path

from provider_credentials import antigravity_fingerprint, antigravity_models
from adapters.base import BaseAdapter, DeliveryCapability, DeliveryRequest, DeliveryResult
from adapters.file_inbox import FileInboxAdapter
from common import (
    ROTATION_FALLBACK_SLOT,
    agent_config_for,
    antigravity_rotation_config,
    apply_orchestrator_runtime_env,
    apply_worker_unit_env,
    background_process_pid,
    command_exists,
    config_path,
    delivery_workspace_root,
    new_runtime_id,
    runtime_env_overrides,
    runtime_log_path,
    worker_result_schema_path,
    select_rotation_model,
    spawn_background_process,
    to_bool,
)


# The Antigravity CLI ("agy") is the terminal-first surface for Antigravity agents.
# It runs the same Cascade language-server the IDE uses, headlessly, and supports a
# non-interactive single-shot mode: `agy --print [flags] "<prompt>"`.
DEFAULT_CLI = "agy"


def _provider_for_agent(config: dict, agent_id: str) -> tuple[str, dict, dict]:
    agent = agent_config_for(config, agent_id)
    provider_key = str(agent.get("provider") or "antigravity").strip() or "antigravity"
    provider = config.get("providers", {}).get(provider_key, {})
    return provider_key, provider, provider.get("antigravity", {})


def _runtime_env(settings: dict, *, ensure_dirs: bool = False) -> dict[str, str]:
    overrides = runtime_env_overrides(settings)
    env = os.environ.copy()
    env.update(overrides)
    if ensure_dirs:
        for key in ("HOME", "XDG_CONFIG_HOME", "XDG_CACHE_HOME", "XDG_DATA_HOME"):
            if overrides.get(key):
                Path(overrides[key]).mkdir(parents=True, exist_ok=True)
    return env


def _cli_path(config: dict, settings: dict) -> str | None:
    workspace_root = config_path(config, "status_file").parents[0]
    return command_exists(settings.get("cli") or DEFAULT_CLI, search_roots=[workspace_root])


def _include_directories(config: dict, settings: dict, workspace_root: Path) -> list[str]:
    include = settings.get("include_directories")
    directories: list[str] = []
    if include is True:
        directories.append(str(workspace_root))
    elif isinstance(include, list):
        directories.extend(str(v) for v in include if str(v).strip())
    elif isinstance(include, str) and include.strip():
        directories.append(include.strip())
    for value in settings.get("extra_include_directories", []) or []:
        text = str(value).strip()
        if text:
            directories.append(text)
    result: list[str] = []
    seen: set[str] = set()
    for value in directories:
        path = Path(value).expanduser()
        if not path.is_absolute():
            path = workspace_root / path
        # A stale --add-dir entry makes agy fail on startup, which surfaces as an
        # opaque worker death. Drop paths that no longer exist instead.
        if not path.is_dir():
            continue
        resolved = str(path)
        if resolved not in seen:
            seen.add(resolved)
            result.append(resolved)
    return result


def _fallback_to_inbox(adapter: "AntigravityAdapter", request: DeliveryRequest, note: str, *, hard_error: bool) -> DeliveryResult:
    fallback = FileInboxAdapter(config=adapter.config, provider_capabilities=adapter.provider_capabilities)
    result = fallback.deliver(request)
    result.adapter = adapter.name
    result.mode = "file_inbox"
    result.notes = f"{result.notes}. {note}"
    if hard_error:
        result.error = note
    return DeliveryResult(
        ok=result.ok,
        adapter=result.adapter,
        mode=result.mode,
        target=result.target,
        auto_delivered=result.auto_delivered,
        manual_confirmation_required=result.manual_confirmation_required,
        error=result.error,
        notes=result.notes,
        command=result.command,
        log_path=result.log_path,
        payload_path=result.payload_path,
        pid=result.pid,
        run_id=result.run_id,
        metadata=result.metadata,
    )


class AntigravityAdapter(BaseAdapter):
    name = "antigravity"

    def capability(self, agent_id: str) -> DeliveryCapability:
        provider_key, _, settings = _provider_for_agent(self.config, agent_id)
        cli = _cli_path(self.config, settings)
        fingerprint = antigravity_fingerprint(cli, settings)
        report = (self.provider_capabilities.get("providers") or {}).get(provider_key)
        supported = bool(fingerprint)
        if report is not None:
            supported = (
                supported
                and report.get("auth_ready") is True
                and (report.get("identity") or {}).get("fingerprint") == fingerprint
            )
        rotation = antigravity_rotation_config(settings)
        if supported and rotation["enabled"]:
            slot, model, cooling = select_rotation_model(self.config, provider_key, rotation)
            if cooling or (slot == ROTATION_FALLBACK_SLOT and model not in antigravity_models(cli, settings)):
                supported = False
        if supported:
            notes = f"Uses the verified Antigravity CLI `agy --print` (Cascade agent) for provider `{provider_key}`."
        elif cli:
            notes = (
                f"Antigravity CLI `agy` is installed but provider `{provider_key}` has no verified account or available model "
                "(run `agy` once to sign in). Delivery falls back to inbox until then."
            )
        else:
            notes = "Antigravity CLI `agy` is not installed (curl -fsSL https://antigravity.google/cli/install.sh | bash)."
        return DeliveryCapability(
            adapter=self.name,
            supported=bool(cli),
            requires_manual_confirmation=not supported,
            can_auto_deliver=supported,
            can_auto_approve_edits=supported,
            delivery_mode="antigravity" if supported else "file_inbox",
            verified="verified" if supported else ("partial" if cli else "unavailable"),
            host="Antigravity CLI" if cli else "Antigravity CLI + inbox fallback",
            notes=notes,
        )

    def deliver(self, request: DeliveryRequest) -> DeliveryResult:
        capability = self.capability(request.agent_id)
        if not capability.supported or not capability.can_auto_deliver:
            return _fallback_to_inbox(self, request, capability.notes, hard_error=not capability.supported)

        provider_key, provider, settings = _provider_for_agent(self.config, request.agent_id)
        cli = _cli_path(self.config, settings)
        if not cli:
            note = "Antigravity CLI was available during capability probing but is no longer resolvable before dispatch."
            return _fallback_to_inbox(self, request, note, hard_error=True)

        command = [cli]
        # An unattended lane cannot answer a permission prompt, so auto-approval
        # stays on: without it the worker blocks forever on the first tool call.
        # That decides *whether* tools run, not *what they may reach*, and those
        # are separable -- `agy` accepts both flags together.
        #
        # Sandboxing is therefore the default. Five of seven lanes were running
        # with approval disabled and no restriction of any kind, which is the
        # only enforcement surface they have: they carry no .claude/ settings
        # (a worktree checkout has none), and the MCP approval tool is never
        # consulted because auto-approval means nothing is ever asked. The deny
        # list in permission_broker.py reaches neither, so it protects the
        # chatbox session and nothing that actually edits files.
        #
        # A lane that genuinely needs an unrestricted terminal can set
        # `"sandbox": false`; an explicit false overrides this default without
        # a redeploy.
        if to_bool(settings.get("skip_permissions"), default=True):
            command.append("--dangerously-skip-permissions")
        if to_bool(settings.get("sandbox"), default=True):
            command.append("--sandbox")
        # Model rotation: when enabled, the shared cooldown file (written by the
        # supervisor on quota/capacity walls) decides which model this dispatch
        # uses. Primary ("") means the agy default (Gemini); the fallback is an
        # explicit model. Rotation owns model selection and overrides any
        # model_preference/model hint. See common.select_rotation_model.
        rotation = antigravity_rotation_config(settings)
        rotation_slot: str | None = None
        rotation_model: str | None = None
        if rotation["enabled"]:
            rotation_slot, rotation_model, both_cooling = select_rotation_model(
                self.config, provider_key, rotation
            )
            if both_cooling:
                note = (
                    "Antigravity model rotation: both the Gemini and fallback pools are "
                    "cooling down; deferring to inbox until one frees."
                )
                return _fallback_to_inbox(self, request, note, hard_error=False)
            model = str(rotation_model or "").strip()
            if rotation_slot == ROTATION_FALLBACK_SLOT and model not in antigravity_models(cli, settings):
                return _fallback_to_inbox(self, request, "Unverified Antigravity fallback model.", hard_error=True)
        else:
            model = str(request.metadata.get("model_preference") or settings.get("model") or "").strip()
        if model:
            command.extend(["--model", model])
        # Bound unattended tasks; CLI itself defaults to no print timeout.
        print_timeout = str(settings.get("print_timeout") or "1h").strip()
        if print_timeout:
            command.extend(["--print-timeout", print_timeout])
        # Default text output only ever surfaces the final line (e.g. a bare
        # "error: interrupted"), so a failed turn is indistinguishable from a
        # quiet one until the process exits. stream-json emits step_update
        # events as the turn progresses plus a final result event carrying an
        # explicit status, which worker_failure_detector.py's antigravity
        # branch relies on to recognize a structured ERROR even when the
        # process itself exits 0.
        output_format = str(settings.get("output_format") or "stream-json").strip()
        if output_format:
            command.extend(["--output-format", output_format])
        if request.task_id:
            command.extend(["--json-schema", str(worker_result_schema_path())])
        workspace_root = delivery_workspace_root(self.config, request.metadata)
        for directory in _include_directories(self.config, settings, Path(str(workspace_root))):
            command.extend(["--add-dir", directory])
        # In agy 1.1.1, --print is a string flag whose next argument is the
        # prompt. Keep it last so another flag cannot be consumed as the prompt.
        command.extend(["--print", request.message])

        run_id = new_runtime_id(provider_key)
        log_path = runtime_log_path(provider_key, request.agent_id)
        env = _runtime_env(settings, ensure_dirs=True)
        apply_orchestrator_runtime_env(env, self.config, request.metadata)
        worker_unit = apply_worker_unit_env(env, self.config, run_id, request.metadata)
        process, _ = spawn_background_process(command, cwd=workspace_root, log_path=log_path, env=env)

        return DeliveryResult(
            ok=True,
            adapter=self.name,
            mode="antigravity",
            target=agent_config_for(self.config, request.agent_id).get("display_name", request.agent_id),
            auto_delivered=True,
            manual_confirmation_required=False,
            notes=f"Antigravity CLI `agy --print` wake-up started in the background for provider `{provider_key}`.",
            command=command,
            log_path=str(log_path),
            pid=background_process_pid(process),
            run_id=run_id,
            metadata=(
                {"rotation_slot": rotation_slot, "rotation_model": rotation_model, "worker_unit": worker_unit}
                if rotation_slot
                else {"worker_unit": worker_unit}
            ),
        )
