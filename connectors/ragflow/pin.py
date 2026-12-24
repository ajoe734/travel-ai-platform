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
import json
from pathlib import Path
import re
from typing import Any
from urllib import request as urllib_request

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
            tag="2.14.2-alpine3.22",
            digest="sha256:952d157e28d5394a211229bd57a7b37ff9f184e58e2c8486a08fa909fd254e32",
            license="Apache-2.0",
            platform_digests={
                "linux/amd64": "sha256:8c0cf827d557b41c5973875a2618eb886aa26d20921471f03ed1185702ad1cf2",
                "linux/arm64": "sha256:4267586f8d1941e8955323b0014cba3b61f65881b4c4c20de688fbe1c5fea804",
            },
            notes=(
                "Internal JetStream message queue (-js -sd /data --http_port 8222); uses official "
                "2.14.2-alpine3.22 image because nats:2.14.2 is scratch (no shell/wget) and "
                "nats-server v2.14.2 lacks a --health-check CLI flag."
            ),
        ),
    ),
    required_endpoints=(
        "POST /api/v1/datasets",
        "GET /api/v1/datasets?name={name}",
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
    r"\$\$|\$\{(?P<name>[A-Za-z_][A-Za-z0-9_]*)(?:(?P<op>:?[-?])(?P<arg>[^}]*))?\}"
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
    "nats_data",
)
# v1.1.0 只從環境變數讀取秘密，專屬租戶之間每一項都必須不同。RAGFLOW_CRYPTO_KEY 不在此列，引擎不讀取它。
DEDICATED_SECRET_ENV = (
    "MYSQL_PASSWORD",
    "OPENSEARCH_PASSWORD",
    "MINIO_PASSWORD",
    "REDIS_PASSWORD",
    "RAGFLOW_CONNECTOR_KEY",
)
_REQUIRED_API_HEALTHY_DEPS = ("mysql", "kvrocks", "nats", "object-store")
_INTERNAL_NETWORK = "ragflow-internal"
_HOST_NETWORK = "ragflow-host"
_HOST_NETWORK_DRIVER_OPTS = {"com.docker.network.bridge.enable_ip_masquerade": "false"}
_LOOPBACK_API_PORT_RE = re.compile(r"^127\.0\.0\.1:[1-9][0-9]{0,4}:9380\Z")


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


def _parse_yaml_scalar_or_inline_list(value: str, *, source_name: str, lineno: int) -> Any:
    text = value.strip()
    if text.startswith("[") and text.endswith("]"):
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError as exc:
            raise EnginePinError(f"{source_name}:{lineno} 無效的行內清單: {text!r}") from exc
        if not isinstance(parsed, list):
            raise EnginePinError(f"{source_name}:{lineno} 預期清單但取得 {type(parsed).__name__}")
        return [str(item) if not isinstance(item, str) else item for item in parsed]
    return _strip_yaml_scalar(text)


def _interpolate_compose_string(raw: str, env: Mapping[str, str], *, source_name: str) -> str:
    def _replace(match: re.Match[str]) -> str:
        token = match.group(0)
        if token == "$$":
            return "$"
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

    return _ENV_INTERP_RE.sub(_replace, raw)


def _deep_copy_compose_value(val: Any) -> Any:
    if isinstance(val, list):
        return [_deep_copy_compose_value(item) for item in val]
    if isinstance(val, dict):
        return {k: _deep_copy_compose_value(v) for k, v in val.items()}
    return val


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
    subfield: str | None = None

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
            subfield = None
            continue

        if section == "services":
            if indent == 2 and stripped.endswith(":"):
                entity = stripped[:-1].strip()
                services.setdefault(
                    entity,
                    {
                        "environment": {},
                        "labels": {},
                        "ports": [],
                        "secrets": [],
                        "volumes": [],
                        "depends_on": {},
                        "healthcheck": {},
                    },
                )
                field = None
                subfield = None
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
                subfield = None
                if rest:
                    svc[key] = _parse_yaml_scalar_or_inline_list(
                        rest, source_name=source_name, lineno=lineno
                    )
                elif key in ("ports", "secrets", "volumes", "networks", "dns", "entrypoint", "command"):
                    svc[key] = []
                elif key in ("environment", "labels", "depends_on", "healthcheck"):
                    svc.setdefault(key, {})
                continue
            if indent == 6 and field is not None:
                if field in ("ports", "secrets", "volumes", "networks", "dns", "entrypoint", "command") and stripped.startswith("- "):
                    svc[field].append(_strip_yaml_scalar(stripped[2:]))
                elif field in ("environment", "labels") and ":" in stripped:
                    ek, ev = stripped.split(":", 1)
                    svc[field][ek.strip()] = _strip_yaml_scalar(ev)
                elif field == "depends_on" and ":" in stripped:
                    dk, drest = stripped.split(":", 1)
                    subfield = dk.strip()
                    drest = drest.strip()
                    if drest:
                        svc["depends_on"][subfield] = _strip_yaml_scalar(drest)
                    else:
                        svc["depends_on"].setdefault(subfield, {})
                elif field == "healthcheck" and ":" in stripped:
                    hk, hv = stripped.split(":", 1)
                    hk = hk.strip()
                    hv = hv.strip()
                    subfield = hk
                    if hv:
                        svc["healthcheck"][hk] = _parse_yaml_scalar_or_inline_list(
                            hv, source_name=source_name, lineno=lineno
                        )
                    elif hk == "test":
                        svc["healthcheck"][hk] = []
            elif indent >= 8 and field is not None and subfield is not None:
                if field == "depends_on" and ":" in stripped:
                    ck, cv = stripped.split(":", 1)
                    if not isinstance(svc["depends_on"].get(subfield), dict):
                        svc["depends_on"][subfield] = {}
                    svc["depends_on"][subfield][ck.strip()] = _strip_yaml_scalar(cv)
                elif field == "healthcheck" and subfield == "test" and stripped.startswith("- "):
                    if not isinstance(svc["healthcheck"].get("test"), list):
                        svc["healthcheck"]["test"] = []
                    svc["healthcheck"]["test"].append(_strip_yaml_scalar(stripped[2:]))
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
                subfield = None
                continue
            if indent == 4 and entity is not None and ":" in stripped:
                ek, ev = stripped.split(":", 1)
                field = ek.strip()
                target[entity][field] = _strip_yaml_scalar(ev) if ev.strip() else {}
                continue
            if indent == 6 and entity is not None and field is not None and ":" in stripped:
                if not isinstance(target[entity][field], dict):
                    raise EnginePinError(f"{source_name}:{lineno} {field} 不得同時為純量與物件")
                ek, ev = stripped.split(":", 1)
                target[entity][field][ek.strip()] = _strip_yaml_scalar(ev)

    return {
        "services": services,
        "networks": networks,
        "volumes": volumes,
        "secrets": secrets,
        "_override_paths": override_paths,
    }


def _interp_compose_tree(obj: Any, env: Mapping[str, str], source_name: str) -> Any:
    if isinstance(obj, str):
        return _interpolate_compose_string(obj, env, source_name=source_name)
    if isinstance(obj, list):
        return [_interp_compose_tree(item, env, source_name) for item in obj]
    if isinstance(obj, dict):
        return {k: _interp_compose_tree(v, env, source_name) for k, v in obj.items()}
    return obj


def render_isolated_compose_config(
    base_text: str,
    env: Mapping[str, str],
) -> dict[str, Any]:
    """解析並插值獨立部署 ``docker-compose.isolated.yml``（純標準函式庫，不啟容器）。"""
    base = _parse_compose_subset(base_text, source_name="docker-compose.isolated.yml")
    return {
        "services": _interp_compose_tree(
            _deep_copy_compose_value(base["services"]), env, "isolated.services"
        ),
        "networks": _interp_compose_tree(
            _deep_copy_compose_value(base["networks"]), env, "isolated.networks"
        ),
        "volumes": _interp_compose_tree(
            _deep_copy_compose_value(base["volumes"]), env, "isolated.volumes"
        ),
        "secrets": _interp_compose_tree(
            _deep_copy_compose_value(base["secrets"]), env, "isolated.secrets"
        ),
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
        merged_services[svc_name] = _deep_copy_compose_value(base_svc)

    for svc_name, over_svc in over["services"].items():
        target = merged_services.setdefault(
            svc_name,
            {
                "environment": {},
                "labels": {},
                "ports": [],
                "secrets": [],
                "volumes": [],
                "depends_on": {},
                "healthcheck": {},
            },
        )
        for key, val in over_svc.items():
            is_override = ("services", svc_name, key) in override_paths
            if key in ("ports", "secrets", "volumes", "dns") and isinstance(val, list):
                if is_override:
                    target[key] = _deep_copy_compose_value(val)
                else:
                    target[key] = _deep_copy_compose_value(target.get(key, [])) + _deep_copy_compose_value(val)
            elif key == "networks" and isinstance(val, list):
                kept = [] if is_override else target.get(key, [])
                target[key] = list(dict.fromkeys([*kept, *val]))
            elif key in ("environment", "labels", "depends_on", "healthcheck") and isinstance(val, dict):
                if is_override:
                    target[key] = _deep_copy_compose_value(val)
                else:
                    merged_map = _deep_copy_compose_value(target.get(key, {}))
                    merged_map.update(_deep_copy_compose_value(val))
                    target[key] = merged_map
            else:
                target[key] = _deep_copy_compose_value(val)

    merged_networks = _deep_copy_compose_value(base["networks"])
    for k, v in over["networks"].items():
        network = merged_networks.setdefault(k, {})
        for option, value in v.items():
            if isinstance(value, dict) and isinstance(network.get(option), dict):
                network[option].update(value)
            else:
                network[option] = _deep_copy_compose_value(value)

    merged_volumes = _deep_copy_compose_value(base["volumes"])
    for k, v in over["volumes"].items():
        merged_volumes.setdefault(k, {}).update(_deep_copy_compose_value(v))

    merged_secrets = _deep_copy_compose_value(base["secrets"])
    for k, v in over["secrets"].items():
        merged_secrets.setdefault(k, {}).update(_deep_copy_compose_value(v))

    return {
        "services": _interp_compose_tree(merged_services, env, "merged.services"),
        "networks": _interp_compose_tree(merged_networks, env, "merged.networks"),
        "volumes": _interp_compose_tree(merged_volumes, env, "merged.volumes"),
        "secrets": _interp_compose_tree(merged_secrets, env, "merged.secrets"),
    }


def _as_cmd_list(val: Any) -> list[str]:
    if isinstance(val, list):
        return [str(x) for x in val]
    if isinstance(val, str) and val.strip():
        return val.strip().split()
    return []


def validate_compose_network_exposure(cfg: Mapping[str, Any], *, source_name: str = "docker-compose") -> None:
    """只有 ragflow-api 可接上對宿主的網路並發布 ``127.0.0.1`` 連接埠，其餘服務僅限 internal 網路。"""
    networks = cfg.get("networks")
    if not isinstance(networks, Mapping) or set(networks) != {_INTERNAL_NETWORK, _HOST_NETWORK}:
        raise EnginePinError(f"{source_name} networks 必須恰為 {_INTERNAL_NETWORK} 與 {_HOST_NETWORK}")
    internal, host = networks[_INTERNAL_NETWORK], networks[_HOST_NETWORK]
    if not set(internal) <= {"name", "driver", "internal"} or internal.get("internal") != "true":
        raise EnginePinError(f"{source_name} {_INTERNAL_NETWORK} 必須為本專案自有的 internal 網路")
    if (
        not set(host) <= {"name", "driver", "driver_opts"}
        or host.get("driver") != "bridge"
        or host.get("driver_opts") != _HOST_NETWORK_DRIVER_OPTS
    ):
        raise EnginePinError(f"{source_name} {_HOST_NETWORK} 必須為本專案自有的 bridge 網路且關閉 IP masquerade")

    # 接上非 internal 網路後，Docker 內建 DNS 會從宿主代查公開網域；上游指向容器自身即可阻斷。
    if cfg["services"]["ragflow-api"].get("dns") != ["127.0.0.1"]:
        raise EnginePinError(f"{source_name} ragflow-api.dns 必須恰為 ['127.0.0.1']，避免代查公開網域")

    for name, svc in cfg["services"].items():
        expected = [_INTERNAL_NETWORK, _HOST_NETWORK] if name == "ragflow-api" else [_INTERNAL_NETWORK]
        attached = svc.get("networks")
        if "network_mode" in svc or not isinstance(attached, list) or sorted(attached) != sorted(expected):
            raise EnginePinError(f"{source_name} {name}.networks 必須恰為 {expected}，實際={attached!r}")
        ports = svc.get("ports", [])
        if name != "ragflow-api" and ports:
            raise EnginePinError(f"{source_name} {name} 不得發布連接埠: {ports!r}")
        if name == "ragflow-api" and (
            not isinstance(ports, list) or len(ports) != 1 or not _LOOPBACK_API_PORT_RE.fullmatch(ports[0])
        ):
            raise EnginePinError(f"{source_name} ragflow-api 只能發布單一 127.0.0.1 連接埠: {ports!r}")


def validate_compose_runtime_dependencies(
    cfg: Mapping[str, Any],
    *,
    deploy_dir: Path | None = None,
    source_name: str = "docker-compose",
) -> None:
    """靜態驗證隔離／專屬租戶 Compose 之相依服務啟動設定、埠、認證、健康檢查與持久卷一致性。"""
    services = cfg.get("services")
    volumes = cfg.get("volumes")
    if not isinstance(services, Mapping) or not isinstance(volumes, Mapping):
        raise EnginePinError(f"{source_name} 缺少 services 或 volumes 區塊")

    api_svc = services.get("ragflow-api")
    mysql_svc = services.get("mysql")
    kv_svc = services.get("kvrocks")
    nats_svc = services.get("nats")
    obj_svc = services.get("object-store")
    os_svc = services.get("opensearch")
    for name, svc in (
        ("ragflow-api", api_svc),
        ("mysql", mysql_svc),
        ("kvrocks", kv_svc),
        ("nats", nats_svc),
        ("object-store", obj_svc),
    ):
        if not isinstance(svc, Mapping):
            raise EnginePinError(f"{source_name} 缺少必要服務 {name}")

    # 1. ragflow-api depends_on
    depends_on = api_svc.get("depends_on", {})
    for dep in _REQUIRED_API_HEALTHY_DEPS:
        dep_cfg = depends_on.get(dep)
        if not isinstance(dep_cfg, Mapping) or dep_cfg.get("condition") != "service_healthy":
            raise EnginePinError(
                f"{source_name} ragflow-api.depends_on.{dep} 必須要求 service_healthy"
            )

    # OpenSearch 未就緒時 ragflow-api 會直接退出；設為非必要才不會擋住其他文件引擎 profile。
    if depends_on.get("opensearch") != {"condition": "service_healthy", "required": "false"}:
        raise EnginePinError(
            f"{source_name} ragflow-api.depends_on.opensearch 必須要求 service_healthy 且 required: false"
        )

    api_env = api_svc.get("environment", {})
    kv_env = kv_svc.get("environment", {})
    obj_env = obj_svc.get("environment", {})
    mysql_env = mysql_svc.get("environment", {})

    # 2. Kvrocks: entrypoint, port 6379, requirepass, client & healthcheck consistency
    if api_env.get("KVROCKS_HOST") != "kvrocks":
        raise EnginePinError(f"{source_name} ragflow-api.KVROCKS_HOST 必須為 'kvrocks'")
    api_kv_port = str(api_env.get("KVROCKS_PORT", ""))
    kv_port = str(kv_env.get("KVROCKS_PORT", "6379"))
    if api_kv_port != "6379" or kv_port != api_kv_port:
        raise EnginePinError(
            f"{source_name} kvrocks 埠不一致: api={api_kv_port!r}, kvrocks={kv_port!r} (預期皆為 '6379')"
        )
    api_kv_pw = str(api_env.get("REDIS_PASSWORD", ""))
    kv_pw = str(kv_env.get("REDIS_PASSWORD", ""))
    if not api_kv_pw or api_kv_pw != kv_pw:
        raise EnginePinError(f"{source_name} kvrocks 與 ragflow-api 之 REDIS_PASSWORD 缺失或不一致")

    kv_entrypoint = _as_cmd_list(kv_svc.get("entrypoint"))
    if not kv_entrypoint or "/etc/kvrocks/entrypoint.sh" not in " ".join(kv_entrypoint):
        raise EnginePinError(
            f"{source_name} kvrocks 必須透過 /etc/kvrocks/entrypoint.sh 啟動以渲染 port {kv_port} 與 requirepass"
        )
    kv_volumes = [str(v) for v in kv_svc.get("volumes", [])]
    if "kvrocks_data:/var/lib/kvrocks" not in kv_volumes:
        raise EnginePinError(f"{source_name} kvrocks 必須掛載 kvrocks_data:/var/lib/kvrocks")
    if not any(v.startswith("./kvrocks-entrypoint.sh:/etc/kvrocks/entrypoint.sh") for v in kv_volumes):
        raise EnginePinError(
            f"{source_name} kvrocks 必須唯讀掛載 ./kvrocks-entrypoint.sh:/etc/kvrocks/entrypoint.sh:ro"
        )
    if "kvrocks_data" not in volumes:
        raise EnginePinError(f"{source_name} 缺少頂層 kvrocks_data volume")

    if deploy_dir is not None:
        ep_path = deploy_dir / "kvrocks-entrypoint.sh"
        if not ep_path.is_file():
            raise EnginePinError(f"{source_name} 缺少 {ep_path}")
        ep_text = ep_path.read_text(encoding="utf-8")
        if "requirepass" not in ep_text or "KVROCKS_PORT" not in ep_text or "6379" not in ep_text:
            raise EnginePinError(f"{source_name} kvrocks-entrypoint.sh 缺少 requirepass 或 port 6379 渲染")

    kv_hc = kv_svc.get("healthcheck", {}).get("test", [])
    if not isinstance(kv_hc, list) or len(kv_hc) < 2:
        raise EnginePinError(f"{source_name} kvrocks.healthcheck.test 必須為有效陣列")
    kv_hc_joined = " ".join(str(part) for part in kv_hc)
    if "redis-cli" not in kv_hc_joined:
        raise EnginePinError(f"{source_name} kvrocks healthcheck 必須使用 redis-cli")
    if "-p 6379" not in kv_hc_joined:
        raise EnginePinError(
            f"{source_name} kvrocks healthcheck 必須顯式指定 -p 6379（預設 port 為 6666）"
        )
    if "REDIS_PASSWORD" not in kv_hc_joined or ("REDISCLI_AUTH" not in kv_hc_joined and " -a " not in kv_hc_joined):
        raise EnginePinError(f"{source_name} kvrocks healthcheck 必須以容器 REDIS_PASSWORD 驗證")
    if "PONG" not in kv_hc_joined or "grep" not in kv_hc_joined:
        raise EnginePinError(f"{source_name} kvrocks healthcheck 必須嚴格驗證回傳 PONG（拒絕錯誤憑證）")

    # 3. NATS: non-scratch alpine image, JetStream + persistent volume, native CMD wget healthcheck
    if api_env.get("NATS_HOST") != "nats" or str(api_env.get("NATS_PORT", "")) != "4222":
        raise EnginePinError(f"{source_name} ragflow-api NATS_HOST/NATS_PORT 必須為 nats:4222")
    expected_nats_ref = next(
        d.pinned_ref for d in RAGFLOW_V1_1_0_PIN.dependencies if d.repository == "nats"
    )
    actual_nats_image = str(nats_svc.get("image", ""))
    if actual_nats_image != expected_nats_ref:
        raise EnginePinError(
            f"{source_name} nats 映像必須固定為非 scratch 之 {expected_nats_ref!r}，實際={actual_nats_image!r}"
        )
    nats_cmd = _as_cmd_list(nats_svc.get("command"))
    if "-js" not in nats_cmd and "--jetstream" not in nats_cmd:
        raise EnginePinError(f"{source_name} nats command 必須啟用 JetStream (-js)")
    has_sd_data = False
    for flag_name in ("-sd", "--store_dir"):
        if flag_name in nats_cmd:
            idx = nats_cmd.index(flag_name)
            if idx + 1 < len(nats_cmd) and nats_cmd[idx + 1] == "/data":
                has_sd_data = True
    if not has_sd_data:
        raise EnginePinError(f"{source_name} nats command 必須指定 JetStream 持久目錄 (-sd /data)")
    has_http_8222 = False
    for flag_name in ("--http_port", "-m"):
        if flag_name in nats_cmd:
            idx = nats_cmd.index(flag_name)
            if idx + 1 < len(nats_cmd) and str(nats_cmd[idx + 1]) == "8222":
                has_http_8222 = True
    if not has_http_8222:
        raise EnginePinError(f"{source_name} nats command 必須開啟內部監控埠 (--http_port 8222)")
    nats_volumes = [str(v) for v in nats_svc.get("volumes", [])]
    if "nats_data:/data" not in nats_volumes:
        raise EnginePinError(f"{source_name} nats 必須掛載 JetStream 持久卷 nats_data:/data")
    if "nats_data" not in volumes:
        raise EnginePinError(f"{source_name} 缺少頂層 nats_data volume")

    nats_hc = nats_svc.get("healthcheck", {}).get("test", [])
    if not isinstance(nats_hc, list) or len(nats_hc) < 2 or nats_hc[0] != "CMD":
        raise EnginePinError(
            f"{source_name} nats.healthcheck.test 必須使用原生 exec 形式 [\"CMD\", ...]（禁止 CMD-SHELL）"
        )
    nats_hc_joined = " ".join(str(part) for part in nats_hc[1:])
    if "--health-check" in nats_hc_joined:
        raise EnginePinError(
            f"{source_name} nats-server v2.14.2 不支援 --health-check CLI 參數"
        )
    if nats_hc[1] != "wget" or "http://127.0.0.1:8222/healthz" not in nats_hc_joined:
        raise EnginePinError(
            f"{source_name} nats healthcheck 必須透過原生 CMD wget 探測 http://127.0.0.1:8222/healthz"
        )

    # 4. Sibling services consistency (OpenSearch template var, object-store server cmd, MySQL)
    if isinstance(os_svc, Mapping):
        if api_env.get("OS_HOST") != "opensearch":
            raise EnginePinError(
                f"{source_name} ragflow-api.OS_HOST 必須為 'opensearch' 以匹配 v1.1.0 service_conf.yaml.template"
            )
        os_env = os_svc.get("environment", {})
        if not api_env.get("OPENSEARCH_PASSWORD") or api_env.get("OPENSEARCH_PASSWORD") != os_env.get("OPENSEARCH_PASSWORD"):
            raise EnginePinError(f"{source_name} ragflow-api 與 opensearch 之 OPENSEARCH_PASSWORD 不一致")

    obj_cmd = _as_cmd_list(obj_svc.get("command"))
    if "server" not in obj_cmd or "/data" not in obj_cmd:
        raise EnginePinError(
            f"{source_name} object-store command 必須包含 'server' 與 '/data'"
        )
    if "object_store_data:/data" not in [str(v) for v in obj_svc.get("volumes", [])]:
        raise EnginePinError(f"{source_name} object-store 必須掛載 object_store_data:/data")
    if (
        api_env.get("MINIO_HOST") != "object-store"
        or not api_env.get("MINIO_USER")
        or api_env.get("MINIO_USER") != obj_env.get("MINIO_ROOT_USER")
        or not api_env.get("MINIO_PASSWORD")
        or api_env.get("MINIO_PASSWORD") != obj_env.get("MINIO_ROOT_PASSWORD")
    ):
        raise EnginePinError(f"{source_name} object-store 連線主機或憑證與 ragflow-api 不一致")

    if (
        api_env.get("MYSQL_HOST") != "mysql"
        or not api_env.get("MYSQL_PASSWORD")
        or api_env.get("MYSQL_PASSWORD") != mysql_env.get("MYSQL_ROOT_PASSWORD")
        or api_env.get("MYSQL_DBNAME") != mysql_env.get("MYSQL_DATABASE")
    ):
        raise EnginePinError(f"{source_name} mysql 連線主機、資料庫或憑證與 ragflow-api 不一致")


def validate_isolated_compose_config(
    base_text: str,
    env: Mapping[str, str],
    *,
    deploy_dir: Path | None = None,
) -> dict[str, Any]:
    """靜態渲染並驗證 ``docker-compose.isolated.yml`` 啟動相依與健康檢查契約。"""
    cfg = render_isolated_compose_config(base_text, env)
    validate_compose_runtime_dependencies(
        cfg, deploy_dir=deploy_dir, source_name="docker-compose.isolated.yml"
    )
    validate_compose_network_exposure(cfg, source_name="docker-compose.isolated.yml")
    return cfg


def validate_dedicated_tenant_compose_pair(
    base_text: str,
    override_text: str,
    base_env: Mapping[str, str],
    tenant_envs: Sequence[Mapping[str, str]],
    *,
    deploy_dir: Path | None = None,
) -> list[dict[str, Any]]:
    """靜態驗證多組專屬租戶最終合併配置：DB 統一、無共用 9380 殘留、啟動相依與資源無衝突。"""
    if not tenant_envs:
        raise EnginePinError("至少須提供一組專屬租戶環境變數進行驗證")
    rendered_list: list[dict[str, Any]] = []
    seen_ports: set[str] = set()
    seen_instance_ids: set[str] = set()
    seen_networks: set[str] = set()
    seen_volumes: set[str] = set()
    seen_secrets: dict[str, set[str]] = {name: set() for name in DEDICATED_SECRET_ENV}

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
        validate_compose_runtime_dependencies(
            cfg, deploy_dir=deploy_dir, source_name=f"dedicated-tenant({tenant_id})"
        )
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

        validate_compose_network_exposure(cfg, source_name=f"dedicated-tenant({tenant_id})")
        for net_key in (_INTERNAL_NETWORK, _HOST_NETWORK):
            net_name = cfg["networks"][net_key].get("name", "")
            if not net_name or net_name in seen_networks:
                raise EnginePinError(f"專屬租戶 network {net_key} 名稱缺失或衝突: {net_name!r}")
            seen_networks.add(net_name)

        for vol_key in _REQUIRED_DEDICATED_VOLUMES:
            vol_name = cfg["volumes"].get(vol_key, {}).get("name", "")
            if not vol_name or vol_name in seen_volumes:
                raise EnginePinError(f"專屬租戶 volume {vol_key} 名稱缺失或衝突: {vol_name!r}")
            seen_volumes.add(vol_name)

        if cfg["secrets"] or any(svc.get("secrets") for svc in cfg["services"].values()):
            raise EnginePinError(f"專屬租戶 {tenant_id} 不得掛載秘密檔案，v1.1.0 只讀取環境變數，掛載檔沒有作用")
        for name, seen in seen_secrets.items():
            value = api_svc["environment"].get(name, "")
            if not value or value in seen:
                raise EnginePinError(f"專屬租戶 {tenant_id} 的 {name} 缺失或與其他租戶相同")
            seen.add(value)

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


class NoRedirectHandler(urllib_request.HTTPRedirectHandler):
    """禁止跟隨任何 HTTP 轉址，避免外送 Authorization 或把未執行的寫入轉成 GET。

    在解析 ``Location`` 之前就停止，由 urllib 的預設處理產生帶原狀態碼的 ``HTTPError``。
    必須繼承 ``HTTPRedirectHandler``，否則 ``build_opener`` 會加回預設的轉址處理器。
    """

    def http_error_302(
        self,
        req: urllib_request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
    ) -> None:
        return None

    http_error_301 = http_error_303 = http_error_307 = http_error_308 = http_error_302


__all__ = [
    "ENGINE_PIN_HEX_RE",
    "EnginePinError",
    "EnginePinManifest",
    "ImagePin",
    "NoRedirectHandler",
    "RAGFLOW_V1_1_0_PIN",
    "normalize_ragflow_base_url",
    "parse_env_file",
    "render_dedicated_tenant_compose_config",
    "render_isolated_compose_config",
    "validate_compose_file_pins",
    "validate_compose_network_exposure",
    "validate_compose_runtime_dependencies",
    "validate_dedicated_tenant_compose_pair",
    "validate_engine_pin_json",
    "validate_image_ref",
    "validate_isolated_compose_config",
]

ENGINE_PIN_HEX_RE = _SHA256_HEX_RE
