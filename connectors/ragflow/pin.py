"""RAGFlow v1.1.0 正式版本固定、映像摘要與部署設定驗證器（僅使用標準函式庫）。

所有摘要與發布中繼資料均直接核對自：
- GitHub release ``infiniflow/ragflow`` tag ``v1.1.0``
  （commit ``43ee1ef65c11b15f6979c7a487fed7cc47a3da98``，published ``2026-12-07T11:54:31Z``）
- Docker Hub Registry v2 OCI Index manifests

禁止使用浮動 ``latest`` 標籤或未附 ``@sha256:`` 摘要之映像；本模組不宣稱已完成
容器 OS／二進位 Trivy/Syft 掃描或 GCP 正式環境部署實測。
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import ipaddress
import re
from typing import Any

_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}\Z")
_SHA256_DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{64}\Z")
_IMAGE_PIN_RE = re.compile(
    r"^(?P<repo>[a-z0-9][a-z0-9._/-]*):(?P<tag>[A-Za-z0-9_][A-Za-z0-9._-]*)"
    r"@(?P<digest>sha256:[0-9a-f]{64})\Z"
)
_FORBIDDEN_DEFAULT_SECRETS = (
    "infini_rag_flow",
    "Infini_Rag@123",
    "infini_rag_flow_OS_01",
    "eng02-ci-only",
)


class EnginePinError(ValueError):
    """映像標籤、摘要或部署設定違反版本固定或安全基線。"""


@dataclass(frozen=True)
class ImagePin:
    """單一容器映像的不可變版本與 OCI 摘要紀錄。"""

    role: str
    repository: str
    tag: str
    digest: str
    license: str
    platform_digests: Mapping[str, str] = ()  # type: ignore[assignment]
    optional_profile: str | None = None
    notes: str = ""

    def __post_init__(self) -> None:
        if not self.role or not self.repository or not self.tag:
            raise EnginePinError("映像固定欄位不可為空")
        if self.tag.lower() == "latest":
            raise EnginePinError(f"禁用浮動 latest 標籤: {self.repository}:{self.tag}")
        if not _SHA256_DIGEST_RE.fullmatch(self.digest):
            raise EnginePinError(f"映像摘要格式錯誤: {self.repository}:{self.tag} -> {self.digest}")
        if isinstance(self.platform_digests, Mapping):
            normalized = dict(self.platform_digests)
        else:
            normalized = dict(self.platform_digests)
        for plat, pdigest in normalized.items():
            if not _SHA256_DIGEST_RE.fullmatch(pdigest):
                raise EnginePinError(f"平台映像摘要格式錯誤: {plat} -> {pdigest}")
        object.__setattr__(self, "platform_digests", normalized)

    @property
    def pinned_ref(self) -> str:
        return f"{self.repository}:{self.tag}@{self.digest}"


@dataclass(frozen=True)
class EnginePinManifest:
    """RAGFlow 引擎與相依服務之正式版本固定清單。"""

    engine: str
    repository: str
    release: str
    commit_sha: str
    published_at: str
    license: str
    api_contract_version: str
    api_contract_basis: str
    primary_image: ImagePin
    dependencies: tuple[ImagePin, ...]
    required_endpoints: tuple[str, ...]
    deprecated_or_forbidden_endpoints: tuple[str, ...]
    security_scan_status: str = "ADVISORIES_REVIEWED_CONTAINER_SCAN_PENDING"

    @property
    def image_digest(self) -> str:
        return self.primary_image.digest

    @property
    def all_images(self) -> tuple[ImagePin, ...]:
        return (self.primary_image, *self.dependencies)

    def pinned_refs_by_repo(self) -> dict[str, str]:
        return {img.repository: img.pinned_ref for img in self.all_images}

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": "1.0",
            "engine": self.engine,
            "repository": self.repository,
            "release": self.release,
            "commit_sha": self.commit_sha,
            "published_at": self.published_at,
            "license": self.license,
            "api_contract_version": self.api_contract_version,
            "api_contract_basis": self.api_contract_basis,
            "security_scan_status": self.security_scan_status,
            "primary_image": {
                "role": self.primary_image.role,
                "repository": self.primary_image.repository,
                "tag": self.primary_image.tag,
                "digest": self.primary_image.digest,
                "pinned_ref": self.primary_image.pinned_ref,
                "license": self.primary_image.license,
                "platform_digests": dict(self.primary_image.platform_digests),
                "notes": self.primary_image.notes,
            },
            "dependencies": [
                {
                    "role": dep.role,
                    "repository": dep.repository,
                    "tag": dep.tag,
                    "digest": dep.digest,
                    "pinned_ref": dep.pinned_ref,
                    "license": dep.license,
                    "optional_profile": dep.optional_profile,
                    "notes": dep.notes,
                }
                for dep in self.dependencies
            ],
            "required_endpoints": list(self.required_endpoints),
            "deprecated_or_forbidden_endpoints": list(self.deprecated_or_forbidden_endpoints),
        }


RAGFLOW_V1_1_0_PIN = EnginePinManifest(
    engine="ragflow",
    repository="https://github.com/infiniflow/ragflow",
    release="v1.1.0",
    commit_sha="43ee1ef65c11b15f6979c7a487fed7cc47a3da98",
    published_at="2026-12-07T11:54:31Z",
    license="Apache-2.0",
    api_contract_version="ragflow-http-v1",
    api_contract_basis=(
        "infiniflow/ragflow tag v1.1.0 "
        "(commit 43ee1ef65c11b15f6979c7a487fed7cc47a3da98) "
        "docs/references/http_api_reference.md REST API v1"
    ),
    primary_image=ImagePin(
        role="ragflow-server",
        repository="infiniflow/ragflow",
        tag="v1.1.0",
        digest="sha256:98de5858713e8194747a555876b4eaceb66af961f21926fe510948bcb325e1fc",
        license="Apache-2.0",
        platform_digests={
            "linux/amd64": "sha256:e469f9b718d006ca22c92cb8dc6e030a60ca59896411c697797c8d09ffd80b47",
            "linux/arm64": "sha256:1367a1be5b5cc0197fc2be9680ab608d6e7f8ffa3265acb1d700edc944bd8ba2",
        },
        notes=(
            "Unified multi-arch Go+Python release; DeepDoc ONNX Runtime 1.29.0 runs in-process on CPU. "
            "No v1.1.0-slim image exists upstream (404 on Docker Hub)."
        ),
    ),
    dependencies=(
        ImagePin(
            role="doc-engine-default",
            repository="opensearchproject/opensearch",
            tag="3.9.0",
            digest="sha256:3bf4fe26aeb9f7b03c0ebcb1302bb24e855ee6b89fd926d26a71a83ef6f7e076",
            license="Apache-2.0",
            optional_profile="opensearch",
            notes="Recommended default doc engine to avoid Elastic License 2.0 / SSPL obligations.",
        ),
        ImagePin(
            role="doc-engine-optional-es",
            repository="elasticsearch",
            tag="8.11.3",
            digest="sha256:58a3a280935d830215802322e9a0373faaacdfd646477aa7e718939c2f29292a",
            license="Elastic-2.0 OR SSPL-1.0",
            optional_profile="elasticsearch",
            notes="Upstream default doc engine; requires legal review for SaaS/managed hosting.",
        ),
        ImagePin(
            role="doc-engine-optional-infinity",
            repository="infiniflow/infinity",
            tag="v0.7.5-x64-v3",
            digest="sha256:1ef4343acd44e99162d70a8ce45a73c235a5ec1cfa5e53a3a0a638b1cc17ece8",
            license="Apache-2.0",
            optional_profile="infinity",
            notes="x86-64 AVX2/v3 only; verify host CPU flags before enabling.",
        ),
        ImagePin(
            role="metadata-db",
            repository="mysql",
            tag="8.0.40",
            digest="sha256:d58ac93387f644e4e040c636b8f50494e78e5afc27ca0a87348b2f577da2b7ff",
            license="GPL-2.0-only",
            notes="GCP production should use managed Cloud SQL MySQL 8.0 instead of bundled container.",
        ),
        ImagePin(
            role="object-storage",
            repository="pgsty/silo",
            tag="RELEASE.2026-08-06T00-00-00Z",
            digest="sha256:29a498b24669cae1fed11c1a2fb2b3d73c68829a0a9c0b14e71b386671d38fac",
            license="AGPL-3.0",
            notes="S3-compatible object store; GCP production should use Cloud Storage (GCS) per isolation boundary.",
        ),
        ImagePin(
            role="cache-queue",
            repository="apache/kvrocks",
            tag="2.16.0",
            digest="sha256:9e632c317c83c80d92f1c9d22ac6aa9f64d149e1f04ff2af5f15a5768a01c4b7",
            license="Apache-2.0",
            notes="Redis-protocol RocksDB-backed cache/queue used by Go services in v1.1.0.",
        ),
        ImagePin(
            role="message-broker",
            repository="nats",
            tag="2.14.2",
            digest="sha256:bbfbb6c4cdaeb8a2e3ca57d3de30463a66a6c5181f324f3b680bcf858833d377",
            license="Apache-2.0",
            notes="Internal message queue between RAGFlow API server and ingestion workers.",
        ),
    ),
    required_endpoints=(
        "POST /api/v1/datasets",
        "POST /api/v1/datasets/{dataset_id}/documents",
        "PATCH /api/v1/datasets/{dataset_id}/documents/{document_id}",
        "GET /api/v1/datasets/{dataset_id}/documents?id={document_id}",
        "DELETE /api/v1/datasets/{dataset_id}/documents",
        "POST /api/v1/datasets/{dataset_id}/chunks",
        "DELETE /api/v1/datasets/{dataset_id}/chunks",
        "POST /api/v1/retrieval",
        "GET /api/v1/system/healthz",
    ),
    deprecated_or_forbidden_endpoints=(
        "GET /v1/system/healthz",
        "POST /api/v1/chats/{chat_id}/completions",
        "POST /api/v1/chat/completions",
        "POST /api/v1/agents/chat/completions",
        "POST /api/v1/openai/{chat_id}/chat/completions",
        "PUT /api/v1/datasets/{dataset_id}/documents/{document_id}/chunks/{chunk_id}",
    ),
)


def validate_image_ref(image_ref: str) -> tuple[str, str, str]:
    """驗證映像參照必須固定版本標籤與 ``@sha256:`` 摘要且禁用 ``latest``。"""
    if not isinstance(image_ref, str) or not image_ref.strip():
        raise EnginePinError("image 參照不可為空")
    candidate = image_ref.strip().strip("'\"")
    if re.search(r":latest(?:@|\Z)", candidate, re.IGNORECASE):
        raise EnginePinError(f"禁用浮動 latest 標籤: {candidate}")
    if "nightly" in candidate.lower():
        raise EnginePinError(f"禁用浮動 nightly 映像: {candidate}")
    match = _IMAGE_PIN_RE.fullmatch(candidate)
    if not match:
        raise EnginePinError(f"映像必須同時固定 tag 與 @sha256 摘要: {candidate}")
    return match.group("repo"), match.group("tag"), match.group("digest")


def validate_compose_file_pins(text: str, *, source_name: str = "docker-compose") -> list[str]:
    """靜態檢查 Compose 檔之映像摘要、禁用特權模式與預設弱密碼。"""
    if not isinstance(text, str) or not text.strip():
        raise EnginePinError(f"{source_name} 內容不可為空")
    found_images: list[str] = []
    for lineno, raw_line in enumerate(text.splitlines(), start=1):
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if re.match(r"^privileged\s*:\s*true\b", stripped, re.IGNORECASE):
            raise EnginePinError(f"{source_name}:{lineno} 禁止 privileged: true")
        for secret in _FORBIDDEN_DEFAULT_SECRETS:
            if secret in stripped:
                raise EnginePinError(f"{source_name}:{lineno} 禁止使用上游預設密碼 ({secret})")
        if stripped.startswith("image:"):
            value = stripped.split(":", 1)[1].strip()
            # 去除行內 YAML 註解（僅在空白加 # 後）
            if " #" in value:
                value = value.split(" #", 1)[0].strip()
            validate_image_ref(value)
            found_images.append(value.strip("'\""))
        if "sandbox-executor-manager" in stripped:
            raise EnginePinError(f"{source_name}:{lineno} 禁止啟用 sandbox-executor-manager")
    if not found_images:
        raise EnginePinError(f"{source_name} 未找到任何已固定之 image 宣告")
    return found_images


def validate_engine_pin_json(
    data: Mapping[str, Any],
    *,
    expected: EnginePinManifest = RAGFLOW_V1_1_0_PIN,
) -> None:
    """驗證 ``deploy/ragflow/engine-pin.json`` 與權威固定常數一致。"""
    if not isinstance(data, Mapping):
        raise EnginePinError("engine-pin JSON 必須為物件")
    if data.get("engine") != expected.engine:
        raise EnginePinError("engine 名稱不符")
    if data.get("release") != expected.release:
        raise EnginePinError(f"release 不符: {data.get('release')!r} != {expected.release!r}")
    commit_sha = data.get("commit_sha")
    if not isinstance(commit_sha, str) or commit_sha != expected.commit_sha:
        raise EnginePinError("commit_sha 不符")
    if not re.fullmatch(r"^[0-9a-f]{40}\Z", commit_sha):
        raise EnginePinError("commit_sha 必須為 40 碼小寫十六進位")
    if data.get("license") != expected.license:
        raise EnginePinError("license 不符")
    if data.get("api_contract_version") != expected.api_contract_version:
        raise EnginePinError("api_contract_version 不符")

    primary = data.get("primary_image")
    if not isinstance(primary, Mapping):
        raise EnginePinError("缺少 primary_image")
    validate_image_ref(str(primary.get("pinned_ref", "")))
    if primary.get("pinned_ref") != expected.primary_image.pinned_ref:
        raise EnginePinError("primary_image pinned_ref 不符")
    if primary.get("digest") != expected.primary_image.digest:
        raise EnginePinError("primary_image digest 不符")
    if dict(primary.get("platform_digests", {})) != dict(expected.primary_image.platform_digests):
        raise EnginePinError("primary_image platform_digests 不符")

    deps = data.get("dependencies")
    if not isinstance(deps, list) or len(deps) != len(expected.dependencies):
        raise EnginePinError("dependencies 數量不符")
    expected_by_repo = {d.repository: d for d in expected.dependencies}
    seen_repos: set[str] = set()
    for dep in deps:
        if not isinstance(dep, Mapping):
            raise EnginePinError("dependency 必須為物件")
        repo = str(dep.get("repository", ""))
        if repo in seen_repos or repo not in expected_by_repo:
            raise EnginePinError(f"未知或重複的 dependency repository: {repo}")
        seen_repos.add(repo)
        validate_image_ref(str(dep.get("pinned_ref", "")))
        exp = expected_by_repo[repo]
        if dep.get("pinned_ref") != exp.pinned_ref or dep.get("digest") != exp.digest:
            raise EnginePinError(f"dependency digest 不符: {repo}")

    if list(data.get("required_endpoints", [])) != list(expected.required_endpoints):
        raise EnginePinError("required_endpoints 不符")
    if list(data.get("deprecated_or_forbidden_endpoints", [])) != list(
        expected.deprecated_or_forbidden_endpoints
    ):
        raise EnginePinError("deprecated_or_forbidden_endpoints 不符")


_ENV_INTERP_RE = re.compile(
    r"\$\{(?P<name>[A-Za-z_][A-Za-z0-9_]*)(?:(?P<op>:?[-?])(?P<arg>[^}]*))?\}"
)
_SHARED_DB_DEFAULT = "rag_flow"
_SHARED_HTTP_PORT = "9380"
_REQUIRED_DEDICATED_VOLUMES = (
    "ragflow_logs",
    "opensearch_data",
    "es_data",
    "infinity_data",
    "mysql_data",
    "object_store_data",
    "kvrocks_data",
)


def parse_env_file(text: str) -> dict[str, str]:
    """解析 ``.env`` 格式文字為鍵值字典（純標準函式庫，不執行 shell 展開）。"""
    env: dict[str, str] = {}
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if "=" not in line:
            raise EnginePinError(f"無效的 env 行: {raw_line!r}")
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ('"', "'"):
            val = val[1:-1]
        if not key:
            raise EnginePinError(f"env 鍵名不可為空: {raw_line!r}")
        env[key] = val
    return env


def _strip_yaml_scalar(value: str) -> str:
    text = value.strip()
    if " #" in text:
        text = text.split(" #", 1)[0].strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in ('"', "'"):
        text = text[1:-1]
    return text


def _interpolate_compose_string(raw: str, env: Mapping[str, str], *, source_name: str) -> str:
    def _replace(match: re.Match[str]) -> str:
        name = match.group("name")
        op = match.group("op")
        arg = match.group("arg") or ""
        val = env.get(name)
        if op == ":?":
            if val is None or val == "":
                raise EnginePinError(f"{source_name} 缺少必填環境變數 {name}: {arg}")
            return val
        if op == "?":
            if val is None:
                raise EnginePinError(f"{source_name} 缺少必填環境變數 {name}: {arg}")
            return val
        if op == ":-":
            return arg if (val is None or val == "") else val
        if op == "-":
            return arg if val is None else val
        return "" if val is None else val

    return _ENV_INTERP_RE.sub(_replace, raw).replace("$$", "$")


def _parse_compose_subset(text: str, *, source_name: str) -> dict[str, Any]:
    """解析 RAGFlow Compose 藍圖使用之 YAML 子集（含 ``!override`` 標籤），不依賴 PyYAML。"""
    services: dict[str, dict[str, Any]] = {}
    networks: dict[str, dict[str, Any]] = {}
    volumes: dict[str, dict[str, Any]] = {}
    secrets: dict[str, dict[str, Any]] = {}
    override_paths: set[tuple[str, str, str]] = set()

    section: str | None = None
    entity: str | None = None
    field: str | None = None

    for lineno, raw_line in enumerate(text.splitlines(), start=1):
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if "\t" in raw_line[: len(raw_line) - len(raw_line.lstrip(" "))]:
            raise EnginePinError(f"{source_name}:{lineno} 縮排禁止使用 tab")
        indent = len(raw_line) - len(raw_line.lstrip(" "))

        if indent == 0:
            if not stripped.endswith(":"):
                continue
            section = stripped[:-1].strip()
            entity = None
            field = None
            continue

        if section == "services":
            if indent == 2 and stripped.endswith(":"):
                entity = stripped[:-1].strip()
                services.setdefault(entity, {"environment": {}, "labels": {}, "ports": [], "secrets": []})
                field = None
                continue
            if entity is None:
                continue
            svc = services[entity]
            if indent == 4 and ":" in stripped:
                key, rest = stripped.split(":", 1)
                key = key.strip()
                rest = rest.strip()
                has_override = False
                if rest == "!override":
                    has_override = True
                    rest = ""
                elif rest.startswith("!override "):
                    has_override = True
                    rest = rest[len("!override ") :].strip()
                if has_override:
                    override_paths.add(("services", entity, key))
                field = key
                if rest:
                    svc[key] = _strip_yaml_scalar(rest)
                elif key in ("ports", "secrets"):
                    svc[key] = []
                elif key in ("environment", "labels"):
                    svc.setdefault(key, {})
                continue
            if indent >= 6 and field is not None:
                if field in ("ports", "secrets") and stripped.startswith("- "):
                    svc[field].append(_strip_yaml_scalar(stripped[2:]))
                elif field in ("environment", "labels") and ":" in stripped:
                    ek, ev = stripped.split(":", 1)
                    svc[field][ek.strip()] = _strip_yaml_scalar(ev)
        elif section in ("networks", "volumes", "secrets"):
            target = {"networks": networks, "volumes": volumes, "secrets": secrets}[section]
            if indent == 2 and ":" in stripped:
                ek, rest = stripped.split(":", 1)
                entity = ek.strip()
                target.setdefault(entity, {})
                rest = rest.strip()
                if rest and rest != "{}":
                    target[entity]["_value"] = _strip_yaml_scalar(rest)
                field = None
                continue
            if indent == 4 and entity is not None and ":" in stripped:
                ek, ev = stripped.split(":", 1)
                target[entity][ek.strip()] = _strip_yaml_scalar(ev)

    return {
        "services": services,
        "networks": networks,
        "volumes": volumes,
        "secrets": secrets,
        "_override_paths": override_paths,
    }


def render_dedicated_tenant_compose_config(
    base_text: str,
    override_text: str,
    env: Mapping[str, str],
) -> dict[str, Any]:
    """依 Docker Compose 合併規則（list 預設 append，``!override`` 整列替換）模擬最終配置。"""
    base = _parse_compose_subset(base_text, source_name="docker-compose.isolated.yml")
    over = _parse_compose_subset(override_text, source_name="docker-compose.dedicated-tenant.yml")
    override_paths: set[tuple[str, str, str]] = over["_override_paths"]

    merged_services: dict[str, dict[str, Any]] = {}
    for svc_name, base_svc in base["services"].items():
        merged_services[svc_name] = {
            k: (list(v) if isinstance(v, list) else dict(v) if isinstance(v, dict) else v)
            for k, v in base_svc.items()
        }

    for svc_name, over_svc in over["services"].items():
        target = merged_services.setdefault(
            svc_name, {"environment": {}, "labels": {}, "ports": [], "secrets": []}
        )
        for key, val in over_svc.items():
            is_override = ("services", svc_name, key) in override_paths
            if key in ("ports", "secrets") and isinstance(val, list):
                if is_override:
                    target[key] = list(val)
                else:
                    target[key] = list(target.get(key, [])) + list(val)
            elif key in ("environment", "labels") and isinstance(val, dict):
                if is_override:
                    target[key] = dict(val)
                else:
                    merged_map = dict(target.get(key, {}))
                    merged_map.update(val)
                    target[key] = merged_map
            else:
                target[key] = val

    def _interp_tree(obj: Any, source_name: str) -> Any:
        if isinstance(obj, str):
            return _interpolate_compose_string(obj, env, source_name=source_name)
        if isinstance(obj, list):
            return [_interp_tree(item, source_name) for item in obj]
        if isinstance(obj, dict):
            return {k: _interp_tree(v, source_name) for k, v in obj.items()}
        return obj

    merged_networks = {k: dict(v) for k, v in base["networks"].items()}
    for k, v in over["networks"].items():
        merged_networks.setdefault(k, {}).update(v)

    merged_volumes = {k: dict(v) for k, v in base["volumes"].items()}
    for k, v in over["volumes"].items():
        merged_volumes.setdefault(k, {}).update(v)

    merged_secrets = {k: dict(v) for k, v in base["secrets"].items()}
    for k, v in over["secrets"].items():
        merged_secrets.setdefault(k, {}).update(v)

    return {
        "services": _interp_tree(merged_services, "merged.services"),
        "networks": _interp_tree(merged_networks, "merged.networks"),
        "volumes": _interp_tree(merged_volumes, "merged.volumes"),
        "secrets": _interp_tree(merged_secrets, "merged.secrets"),
    }


def validate_dedicated_tenant_compose_pair(
    base_text: str,
    override_text: str,
    base_env: Mapping[str, str],
    tenant_envs: Sequence[Mapping[str, str]],
) -> list[dict[str, Any]]:
    """靜態驗證多組專屬租戶最終合併配置：DB 統一、無共用 9380 殘留、無資源衝突。"""
    if not tenant_envs:
        raise EnginePinError("至少須提供一組專屬租戶環境變數進行驗證")
    rendered_list: list[dict[str, Any]] = []
    seen_ports: set[str] = set()
    seen_instance_ids: set[str] = set()
    seen_networks: set[str] = set()
    seen_volumes: set[str] = set()
    seen_secret_files: set[str] = set()

    for idx, t_env in enumerate(tenant_envs):
        merged_env = dict(base_env)
        merged_env.update(t_env)
        tenant_id = merged_env.get("TENANT_ISOLATION_ID", "").strip()
        tenant_port = merged_env.get("TENANT_RAGFLOW_HTTP_PORT", "").strip()
        if not tenant_id:
            raise EnginePinError(f"tenant_envs[{idx}] 缺少 TENANT_ISOLATION_ID")
        if not tenant_port or not tenant_port.isdigit():
            raise EnginePinError(f"tenant_envs[{idx}] TENANT_RAGFLOW_HTTP_PORT 無效: {tenant_port!r}")
        if tenant_port == _SHARED_HTTP_PORT:
            raise EnginePinError(f"專屬租戶 {tenant_id} 不得使用共用埠 {_SHARED_HTTP_PORT}")

        cfg = render_dedicated_tenant_compose_config(base_text, override_text, merged_env)
        api_svc = cfg["services"].get("ragflow-api")
        mysql_svc = cfg["services"].get("mysql")
        if not isinstance(api_svc, Mapping) or not isinstance(mysql_svc, Mapping):
            raise EnginePinError("合併結果缺少 ragflow-api 或 mysql 服務")

        expected_db = f"rag_flow_{tenant_id}"
        api_db = api_svc["environment"].get("MYSQL_DBNAME")
        mysql_db = mysql_svc["environment"].get("MYSQL_DATABASE")
        if api_db != expected_db or mysql_db != expected_db or api_db == _SHARED_DB_DEFAULT:
            raise EnginePinError(
                f"專屬租戶 {tenant_id} DB 設定不一致或仍為共用庫: "
                f"ragflow-api.MYSQL_DBNAME={api_db!r}, mysql.MYSQL_DATABASE={mysql_db!r}, expected={expected_db!r}"
            )

        ports = api_svc.get("ports", [])
        expected_port_binding = f"127.0.0.1:{tenant_port}:9380"
        if ports != [expected_port_binding]:
            raise EnginePinError(
                f"專屬租戶 {tenant_id} ports 合併結果不符（可能未替換共用 {_SHARED_HTTP_PORT}）: "
                f"actual={ports!r}, expected={[expected_port_binding]!r}"
            )
        if tenant_port in seen_ports:
            raise EnginePinError(f"專屬租戶 host port 衝突: {tenant_port}")
        seen_ports.add(tenant_port)

        inst_id = api_svc["environment"].get("RAGFLOW_INSTANCE_ID", "")
        if not inst_id or inst_id in seen_instance_ids:
            raise EnginePinError(f"專屬租戶 RAGFLOW_INSTANCE_ID 缺失或衝突: {inst_id!r}")
        seen_instance_ids.add(inst_id)

        net_name = cfg["networks"].get("ragflow-internal", {}).get("name", "")
        if not net_name or net_name in seen_networks:
            raise EnginePinError(f"專屬租戶 network 名稱缺失或衝突: {net_name!r}")
        seen_networks.add(net_name)

        for vol_key in _REQUIRED_DEDICATED_VOLUMES:
            vol_name = cfg["volumes"].get(vol_key, {}).get("name", "")
            if not vol_name or vol_name in seen_volumes:
                raise EnginePinError(f"專屬租戶 volume {vol_key} 名稱缺失或衝突: {vol_name!r}")
            seen_volumes.add(vol_name)

        for sec_key in ("tenant_ragflow_api_key", "tenant_crypto_key"):
            sec_file = cfg["secrets"].get(sec_key, {}).get("file", "")
            if not sec_file or sec_file in seen_secret_files:
                raise EnginePinError(f"專屬租戶 secret {sec_key} file 缺失或衝突: {sec_file!r}")
            seen_secret_files.add(sec_file)

        rendered_list.append(cfg)
    return rendered_list


def normalize_ragflow_base_url(url: Any) -> str:
    """正規化 RAGFlow ``base_url``，確保與 PostgreSQL ``normalize_ragflow_base_url(text)`` 逐項等價。

    拒絕非字串、空值、內嵌空白／控制字元／``\\``／``?``／``#``／``%``、帳密或空 userinfo（``@``）、
    非 ``http(s)``、非法主機／IPv4／IPv6（含 IPv4-mapped IPv6 與前導零 IPv4）、
    非法埠號（含前導零與越界）及含 ``//`` 或 ``.``/``..`` 區段之路徑。
    """
    if not isinstance(url, str):
        raise ValueError("base_url 必須為非空字串")
    trimmed = url.strip()
    if not trimmed:
        raise ValueError("base_url 必須為非空字串")
    for ch in trimmed:
        if ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F or ch in "\\?#%":
            raise ValueError("base_url 含不允許之空白、控制字元或保留字元")

    lower_trimmed = trimmed.lower()
    if lower_trimmed.startswith("https://"):
        scheme = "https"
        rest = trimmed[8:]
    elif lower_trimmed.startswith("http://"):
        scheme = "http"
        rest = trimmed[7:]
    else:
        raise ValueError("base_url 必須為合法 http(s) URL")

    slash_idx = rest.find("/")
    if slash_idx == -1:
        authority = rest
        raw_path = ""
    else:
        authority = rest[:slash_idx]
        raw_path = rest[slash_idx:]

    if not authority or "@" in authority:
        raise ValueError("base_url 不得為空或內嵌帳號密碼／userinfo")

    port_text: str | None = None
    if authority.startswith("["):
        bracket_end = authority.find("]")
        if bracket_end <= 1:
            raise ValueError("base_url IPv6 主機括號格式錯誤")
        host_part = authority[1:bracket_end]
        tail = authority[bracket_end + 1 :]
        if tail == "":
            port_text = None
        elif tail.startswith(":"):
            port_text = tail[1:]
        else:
            raise ValueError("base_url IPv6 主機後接非法字元")
        if ":" not in host_part or "." in host_part or not re.fullmatch(r"[0-9A-Fa-f:]+", host_part):
            raise ValueError("base_url IPv6 主機格式不合法")
        try:
            ip = ipaddress.IPv6Address(host_part)
        except ValueError as exc:
            raise ValueError("base_url IPv6 主機格式不合法") from exc
        if ip.ipv4_mapped is not None:
            raise ValueError("base_url 不允許 IPv4-mapped IPv6 位址")
        norm_host = f"[{ip.compressed}]"
    else:
        colon_idx = authority.find(":")
        if colon_idx == -1:
            host_part = authority
            port_text = None
        else:
            host_part = authority[:colon_idx]
            port_text = authority[colon_idx + 1 :]
        if not host_part:
            raise ValueError("base_url 主機不可為空")
        host_part = host_part.lower()
        had_trailing_dot = host_part.endswith(".")
        if had_trailing_dot:
            host_part = host_part[:-1]
        if not host_part:
            raise ValueError("base_url 主機不可為空")
        if re.fullmatch(r"[0-9.]+", host_part):
            if had_trailing_dot:
                raise ValueError("base_url IPv4 位址不得含尾端句點")
            if not re.fullmatch(r"(0|[1-9][0-9]{0,2})(\.(0|[1-9][0-9]{0,2})){3}", host_part):
                raise ValueError("base_url IPv4 位址格式不合法")
            try:
                ip4 = ipaddress.IPv4Address(host_part)
            except ValueError as exc:
                raise ValueError("base_url IPv4 位址格式不合法") from exc
            norm_host = str(ip4)
        else:
            if not re.fullmatch(
                r"[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)*",
                host_part,
            ):
                raise ValueError("base_url 主機名稱格式不合法")
            norm_host = host_part

    if port_text is not None:
        if not re.fullmatch(r"[1-9][0-9]{0,4}", port_text):
            raise ValueError("base_url 埠號格式不合法")
        port_num = int(port_text)
        if not (1 <= port_num <= 65535):
            raise ValueError("base_url 埠號超出有效範圍 1..65535")
        if (scheme == "http" and port_num == 80) or (scheme == "https" and port_num == 443):
            port_text = None

    norm_path = raw_path.rstrip("/")
    if norm_path != "":
        if "//" in norm_path or re.search(r"(^|/)\.\.?(/|$)", norm_path):
            raise ValueError("base_url 路徑不得含空區段或相對路徑")

    if port_text is not None:
        return f"{scheme}://{norm_host}:{port_text}{norm_path}"
    return f"{scheme}://{norm_host}{norm_path}"


__all__ = [
    "ENGINE_PIN_HEX_RE",
    "EnginePinError",
    "EnginePinManifest",
    "ImagePin",
    "RAGFLOW_V1_1_0_PIN",
    "normalize_ragflow_base_url",
    "parse_env_file",
    "render_dedicated_tenant_compose_config",
    "validate_compose_file_pins",
    "validate_dedicated_tenant_compose_pair",
    "validate_engine_pin_json",
    "validate_image_ref",
]

ENGINE_PIN_HEX_RE = _SHA256_HEX_RE
