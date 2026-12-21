"""RAGFlow v1.1.0 正式版本固定、映像摘要與部署設定驗證器（僅使用標準函式庫）。

所有摘要與發布中繼資料均直接核對自：
- GitHub release ``infiniflow/ragflow`` tag ``v1.1.0``
  （commit ``43ee1ef65c11b15f6979c7a487fed7cc47a3da98``，published ``2026-12-07T11:54:31Z``）
- Docker Hub Registry v2 OCI Index manifests

禁止使用浮動 ``latest`` 標籤或未附 ``@sha256:`` 摘要之映像；本模組不宣稱已完成
容器 OS／二進位 Trivy/Syft 掃描或 GCP 正式環境部署實測。
"""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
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


__all__ = [
    "ENGINE_PIN_HEX_RE",
    "EnginePinError",
    "EnginePinManifest",
    "ImagePin",
    "RAGFLOW_V1_1_0_PIN",
    "validate_compose_file_pins",
    "validate_engine_pin_json",
    "validate_image_ref",
]

ENGINE_PIN_HEX_RE = _SHA256_HEX_RE
