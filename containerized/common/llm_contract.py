# Copyright (c) 2026 Huawei Technologies Co., Ltd.
# All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Shared online/offline LLM contract planning and validation helpers.

The module is intentionally stdlib-only so both installer trees can load it
directly while keeping secret handling, resource ownership and Helm render
validation on one contract.
"""
import argparse
import base64
import copy
from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import re
import secrets
import stat
import subprocess
import sys
import tempfile
from typing import Any, Dict, List, Optional, Sequence, Tuple, Union


MANAGED_BY_LABEL = "app.kubernetes.io/managed-by"
MANAGED_BY_VALUE = "openan-installer"
INSTALLER_ANNOTATION = "openan.kubernetes.io/installer"
LIFECYCLE_ANNOTATION = "openan.kubernetes.io/lifecycle"
DEPRECATED = "deprecated"
A2AT_SECRET_KEY = "orchestration-a2at-api-key"
CAPABILITIES = ("chat", "embed", "rerank")
COMPONENTS = ("registry", "orchestration")
REVISION_RE = re.compile(r"^rev-[0-9a-f]{16}$")
RELEASE_RE = re.compile(r"^[a-z0-9]([-a-z0-9]{0,51}[a-z0-9])?$")
COMPONENT_SLUG = {"registry": "rc", "orchestration": "oc"}
KEY_PROVIDER = "openai_compatible"
PLACEHOLDER_CHAT = {
    "model": "your-chat-model",
    "url": "https://your-llm-provider.com/v1/chat/completions",
}
PLACEHOLDER_LEGACY_CAPABILITIES = {
    "chat": PLACEHOLDER_CHAT,
    "embed": {
        "model": "your-embed-model",
        "url": "https://your-llm-provider.com/v1/embeddings",
    },
    "rerank": {
        "model": "your-rerank-model",
        "url": "https://your-llm-provider.com/v1/rerank",
    },
    "a2at": {
        "model": "your-a2at-model",
        "url": "https://your-llm-provider.com/v1",
    },
}
PLACEHOLDER_MODEL_NAMES = frozenset(
    entry["model"] for entry in PLACEHOLDER_LEGACY_CAPABILITIES.values()
)
PLACEHOLDER_URLS = frozenset(
    entry["url"] for entry in PLACEHOLDER_LEGACY_CAPABILITIES.values()
)
PLACEHOLDER_URL_PREFIXES = (
    "https://your-llm-provider.com/",
    "http://your-llm-provider.com/",
)
INSTALLERS = ("online", "offline")
HELM_TIMEOUT_SECONDS = 120
KUBECTL_TIMEOUT_SECONDS = 60
KUBECTL_BIN_ENV = "KUBECTL_BIN"
DEFAULT_KUBECTL_BIN = "kubectl"
ERROR_OUTPUT_LIMIT = 2000

# Legacy installer layout knowledge lives only in this migration adapter.
LEGACY_LABELS = {
    "openan-online-installer": "online",
    "openan-offline-installer": "offline",
}
LEGACY_LABEL_BY_INSTALLER = {
    installer: label for label, installer in LEGACY_LABELS.items()
}
LEGACY_LLM_SECRET = "openan-llm-keys"
LEGACY_OFFLINE_KEY_MAP = {
    "registry-chat": ("registry", "chat"),
    "orch-chat": ("orchestration", "chat"),
    "registry-embed": ("registry", "embed"),
    "registry-rerank": ("registry", "rerank"),
    "orch-embed": ("orchestration", "embed"),
    "orch-rerank": ("orchestration", "rerank"),
    "orch-a2at": ("orchestration", "a2at"),
}
LEGACY_ONLINE_RUNTIME_KEYS = {
    "registry": {
        "LLM_CHAT_API_KEY": "chat",
        "LLM_EMBED_API_KEY": "embed",
        "LLM_RERANK_API_KEY": "rerank",
    },
    "orchestration": {
        "LLM_CHAT_API_KEY": "chat",
        "LLM_EMBED_API_KEY": "embed",
        "LLM_RERANK_API_KEY": "rerank",
        "A2AT_LLM_API_KEY": "a2at",
    },
}
LEGACY_ONLINE_RUNTIME_SUFFIX = {
    "registry": "rc-runtime",
    "orchestration": "oc-runtime",
}
HANDOFF_TOP_LEVEL_FIELDS = {
    "namespace", "release", "installer", "components",
    "adopted_resources", "actions",
}
HANDOFF_COMPONENT_FIELDS = {
    "llmRevision", "secret", "values", "llm", "a2atLlm",
}
HANDOFF_VALUES_FIELDS = {"llm", "llmRevision", "a2atLlm"}
HANDOFF_RESOURCE_FIELDS = {"kind", "name", "action"}
LLM_CAPABILITY_FIELDS = (
    "provider", "model", "url", "existingSecret", "existingSecretKey",
)
A2AT_LLM_FIELDS = (
    "provider", "model", "baseUrl", "existingSecret", "existingSecretKey",
)


class ContractError(Exception):
    pass


class HelmRenderError(ContractError):
    pass


class OwnershipConflictError(ContractError):
    pass


@dataclass(frozen=True)
class Owner:
    kind: str
    installer: Optional[str] = None


@dataclass
class ComponentPlan:
    component: str
    revision: str
    secret_name: Optional[str]
    values: Dict[str, Any]
    secret_values: Dict[str, str] = field(default_factory=dict)


def new_revision() -> str:
    return f"rev-{secrets.token_hex(8)}"


def validate_component(component: str) -> str:
    if component not in COMPONENTS:
        raise ContractError(f"unknown component: {component!r}")
    return component


def validate_installer(installer: str) -> str:
    if installer not in INSTALLERS:
        raise ContractError(f"invalid installer: {installer!r}")
    return installer


def legacy_migration_guidance(installer: Optional[str] = None) -> str:
    target = installer if installer in INSTALLERS else "online|offline"
    flags = (
        f"--namespace <namespace> --release <release> "
        f"--installer {target} --helm-bin <helm>"
    )
    bundle = (
        "KUBECTL_BIN=<kubectl> python3 <bundle>/scripts/lib/llm_contract.py "
        f"migrate-legacy {flags}"
    )
    source = (
        "KUBECTL_BIN=<kubectl> python3 containerized/common/llm_contract.py "
        f"migrate-legacy {flags}"
    )
    return (
        "Run the one-time legacy migration (review first with --dry-run): "
        f"bundle: `{bundle} --dry-run` then `{bundle} --handoff <path>`; "
        f"source tree: `{source} --dry-run` then `{source} --handoff <path>`. "
        "Required flags: --namespace, --release, --installer online|offline, "
        "--dry-run, and --handoff <path>. "
        "After migrate-legacy --handoff <path>, set LLM_HANDOFF_FILE=<path> "
        "for the offline installer rerun or pass --llm-handoff <path> to the "
        "online installer rerun, and choose keep mode"
    )


def validate_release(release: str) -> str:
    if not isinstance(release, str) or len(release) > 53 or not RELEASE_RE.fullmatch(release):
        raise ContractError(f"invalid release name: {release!r}")
    return release


def secret_name(release: str, component: str, revision: str) -> str:
    validate_release(release)
    validate_component(component)
    if not isinstance(revision, str) or not REVISION_RE.fullmatch(revision):
        raise ContractError(f"invalid revision: {revision!r}")
    return f"{release}-{COMPONENT_SLUG[component]}-llm-keys-{revision}"


def secret_key(component: str, capability: str) -> str:
    validate_component(component)
    if capability not in CAPABILITIES:
        raise ContractError(f"unknown capability: {capability!r}")
    return f"{component}-llm-{capability}-api-key"


def _disabled_capability() -> Dict[str, str]:
    return {
        "provider": KEY_PROVIDER,
        "model": "",
        "url": "",
        "existingSecret": "",
        "existingSecretKey": "",
    }


def _is_enabled(cfg: Any, context: str) -> bool:
    if cfg is None or cfg is False:
        return False
    if not isinstance(cfg, dict):
        raise ContractError(f"{context} must be a mapping")
    if not cfg:
        return False
    if cfg.get("enabled") is False:
        return False
    return True


def _require_text(cfg: Dict[str, Any], key: str, context: str) -> str:
    value = cfg.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ContractError(f"{context}.{key} is required")
    return value.strip()


def _validate_components(components: Sequence[str]) -> List[str]:
    result = []
    for component in components:
        validate_component(component)
        if component in result:
            raise ContractError(f"duplicate component: {component!r}")
        result.append(component)
    return result


def plan_components(
    release: str,
    components: Sequence[str],
    config: Dict[str, Any],
) -> Dict[str, ComponentPlan]:
    validate_release(release)
    component_list = _validate_components(components)
    if config is None:
        config = {}
    if not isinstance(config, dict):
        raise ContractError("config must be a mapping")

    plans: Dict[str, ComponentPlan] = {}
    for component in component_list:
        revision = new_revision()
        name = secret_name(release, component, revision)
        component_config = config.get(component)
        if component_config is None:
            component_config = {}
        elif not isinstance(component_config, dict):
            raise ContractError(f"config.{component} must be a mapping")

        llm_values: Dict[str, Dict[str, str]] = {}
        secret_values: Dict[str, str] = {}
        for capability in CAPABILITIES:
            ctx = f"{component}.llm.{capability}"
            cfg = component_config.get(capability)
            if not _is_enabled(cfg, ctx):
                llm_values[capability] = _disabled_capability()
                continue
            model = _require_text(cfg, "model", ctx)
            url = _require_text(cfg, "url", ctx)
            api_key = _require_text(cfg, "api_key", ctx)
            key = secret_key(component, capability)
            secret_values[key] = api_key
            llm_values[capability] = {
                "provider": KEY_PROVIDER,
                "model": model,
                "url": url,
                "existingSecret": name,
                "existingSecretKey": key,
            }

        values: Dict[str, Any] = {
            "llmRevision": revision,
            "llm": llm_values,
        }

        if component == "orchestration":
            ctx = "orchestration.a2at"
            a2at = component_config.get("a2at")
            if _is_enabled(a2at, ctx):
                model = _require_text(a2at, "model", ctx)
                if "base_url" in a2at:
                    base_url = _require_text(a2at, "base_url", ctx)
                else:
                    base_url = _require_text(a2at, "baseUrl", ctx)
                api_key = _require_text(a2at, "api_key", ctx)
                raw_provider = a2at.get("provider")
                if raw_provider is None or raw_provider == "":
                    provider = "openai"
                else:
                    provider = _require_text(a2at, "provider", ctx)
                secret_values[A2AT_SECRET_KEY] = api_key
                values["a2atLlm"] = {
                    "provider": provider,
                    "model": model,
                    "baseUrl": base_url,
                    "existingSecret": name,
                    "existingSecretKey": A2AT_SECRET_KEY,
                }
            else:
                values["a2atLlm"] = {
                    "provider": "",
                    "model": "",
                    "baseUrl": "",
                    "existingSecret": "",
                    "existingSecretKey": "",
                }

        plans[component] = ComponentPlan(
            component=component,
            revision=revision,
            secret_name=name,
            values=values,
            secret_values=secret_values,
        )
    return plans


def placeholder_plan_components(
    components: Sequence[str],
) -> Dict[str, ComponentPlan]:
    component_list = _validate_components(components)
    plans: Dict[str, ComponentPlan] = {}
    for component in component_list:
        llm_values: Dict[str, Dict[str, str]] = {}
        for capability in CAPABILITIES:
            if capability == "chat":
                llm_values[capability] = {
                    "provider": KEY_PROVIDER,
                    "model": PLACEHOLDER_CHAT["model"],
                    "url": PLACEHOLDER_CHAT["url"],
                    "existingSecret": "",
                    "existingSecretKey": "",
                }
            else:
                llm_values[capability] = _disabled_capability()
        values: Dict[str, Any] = {
            "llmRevision": "",
            "llm": llm_values,
        }
        if component == "orchestration":
            values["a2atLlm"] = {
                "provider": "",
                "model": "",
                "baseUrl": "",
                "existingSecret": "",
                "existingSecretKey": "",
            }
        plans[component] = ComponentPlan(
            component=component,
            revision="",
            secret_name=None,
            values=values,
            secret_values={},
        )
    return plans


def owner_labels() -> Dict[str, str]:
    return {MANAGED_BY_LABEL: MANAGED_BY_VALUE}


def owner_metadata(installer: str, lifecycle: Optional[str] = None) -> Dict[str, Any]:
    validate_installer(installer)
    annotations = {INSTALLER_ANNOTATION: installer}
    if lifecycle is not None:
        if lifecycle != DEPRECATED:
            raise ContractError(f"invalid lifecycle: {lifecycle!r}")
        annotations[LIFECYCLE_ANNOTATION] = lifecycle
    return {
        "labels": owner_labels(),
        "annotations": annotations,
    }


def secret_document(
    namespace: str,
    name: str,
    values: Dict[str, str],
    installer: str,
    lifecycle: Optional[str] = None,
) -> Dict[str, Any]:
    if not isinstance(namespace, str) or not namespace.strip():
        raise ContractError("namespace must be a nonempty string")
    if not isinstance(name, str) or not name.strip():
        raise ContractError("name must be a nonempty string")
    metadata = owner_metadata(installer, lifecycle)
    metadata["name"] = name
    metadata["namespace"] = namespace
    data: Dict[str, str] = {}
    for key, value in values.items():
        raw = value if isinstance(value, bytes) else str(value).encode("utf-8")
        data[key] = base64.b64encode(raw).decode("ascii")
    return {
        "apiVersion": "v1",
        "kind": "Secret",
        "type": "Opaque",
        "metadata": metadata,
        "data": data,
    }


def serialize_values(values: Dict[str, Any]) -> str:
    return json.dumps(values, sort_keys=True, indent=2, ensure_ascii=False) + "\n"


def classify_owner(metadata: Optional[Dict[str, Any]]) -> Owner:
    if not isinstance(metadata, dict):
        return Owner("foreign")
    labels = metadata.get("labels")
    annotations = metadata.get("annotations")
    if not isinstance(labels, dict):
        return Owner("foreign")
    if labels.get(MANAGED_BY_LABEL) != MANAGED_BY_VALUE:
        return Owner("foreign")
    installer = annotations.get(INSTALLER_ANNOTATION) if isinstance(annotations, dict) else None
    return Owner("current", installer)


def _summarize_output(stdout: Optional[str], stderr: Optional[str]) -> str:
    text = "\n".join(
        part.strip() for part in (stdout or "", stderr or "") if part and part.strip()
    )
    if len(text) > ERROR_OUTPUT_LIMIT:
        return text[:ERROR_OUTPUT_LIMIT] + "... [truncated]"
    return text


SECRET_ENV_NAMES = {"OC_ADMIN_PASSWORD", "DB_PASSWORD"}
SECRET_ENV_SUFFIXES = ("_PASSWORD", "_TOKEN", "_SECRET", "API_KEY", "APIKEY")
_SECRET_TEXT_RE = re.compile(
    r"(?i)\b(password|passwd|token|secret|api[_-]?key)\b(\s*[=:]\s*)(\S+)"
)


def is_secret_env_name(name: str) -> bool:
    upper = str(name).upper()
    return upper in SECRET_ENV_NAMES or upper.endswith(SECRET_ENV_SUFFIXES)


def _sanitized_child_env() -> Dict[str, str]:
    env = dict(os.environ)
    for name in list(env):
        if is_secret_env_name(name):
            env.pop(name, None)
    return env


def _sanitized_exception_text(exc: BaseException) -> str:
    text = str(exc) or type(exc).__name__
    for name, value in os.environ.items():
        if is_secret_env_name(name) and isinstance(value, str) and len(value) >= 4:
            text = text.replace(value, "[redacted]")
    text = _SECRET_TEXT_RE.sub(r"\1\2[redacted]", text)
    text = " ".join(text.split())
    if len(text) > ERROR_OUTPUT_LIMIT:
        return text[:ERROR_OUTPUT_LIMIT] + "... [truncated]"
    return text


def _rollback_failure_summary(
    action: str, kind: str, namespace: str, name: str, exc: BaseException
) -> str:
    return (
        f"{action} {kind}/{namespace}/{name}: "
        f"{type(exc).__name__}: {_sanitized_exception_text(exc)}"
    )


def _run_helm(command: List[str], action: str) -> str:
    try:
        result = subprocess.run(
            command,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=HELM_TIMEOUT_SECONDS,
            env=_sanitized_child_env(),
        )
    except subprocess.TimeoutExpired as exc:
        raise HelmRenderError(
            f"helm {action} timed out after {HELM_TIMEOUT_SECONDS}s"
        ) from exc
    except OSError as exc:
        raise HelmRenderError(f"helm {action} failed to start: {exc}") from exc
    if result.returncode != 0:
        output = _summarize_output(result.stdout, result.stderr)
        raise HelmRenderError(f"helm {action} failed (exit {result.returncode}): {output}")
    return result.stdout


def validate_helm_render(
    chart_dir: Union[str, os.PathLike],
    release: str,
    namespace: str,
    values_text: str,
    helm_bin: str = "helm",
) -> str:
    chart_path = os.fspath(chart_dir)
    fd = None
    values_path = None
    try:
        fd, values_path = tempfile.mkstemp(prefix="openan-values-", suffix=".yaml")
        handle = os.fdopen(fd, "w", encoding="utf-8")
        fd = None
        with handle:
            try:
                os.chmod(values_path, 0o600)
            except OSError:
                pass
            handle.write(values_text)
        _run_helm(
            [helm_bin, "lint", chart_path, "--namespace", namespace, "-f", values_path],
            "lint",
        )
        return _run_helm(
            [helm_bin, "template", release, chart_path, "--namespace", namespace, "-f", values_path],
            "template",
        )
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
        if values_path is not None:
            try:
                os.unlink(values_path)
            except OSError:
                pass


HELM_MANAGED_BY_LABEL = "app.kubernetes.io/managed-by"
HELM_MANAGED_BY_VALUE = "Helm"
HELM_RELEASE_NAME_ANNOTATION = "meta.helm.sh/release-name"
HELM_RELEASE_NAMESPACE_ANNOTATION = "meta.helm.sh/release-namespace"


def kubectl_bin() -> str:
    """Resolve the kubectl binary; installers may export KUBECTL_BIN."""
    configured = os.environ.get(KUBECTL_BIN_ENV, "")
    return configured.strip() or DEFAULT_KUBECTL_BIN


def _kubectl_json(args: Sequence[str], stdin: Optional[str] = None):
    action = args[0] if args else "command"
    try:
        return subprocess.run(
            [kubectl_bin(), *args],
            input=stdin,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=KUBECTL_TIMEOUT_SECONDS,
            env=_sanitized_child_env(),
        )
    except subprocess.TimeoutExpired as exc:
        raise ContractError(
            f"kubectl {action} timed out after {KUBECTL_TIMEOUT_SECONDS}s"
        ) from exc
    except OSError as exc:
        raise ContractError(f"kubectl {action} failed to start") from exc


def _get_json(kind: str, namespace: str, name: str) -> Optional[Dict[str, Any]]:
    result = _kubectl_json(
        ["get", kind, name, "-n", namespace, "--ignore-not-found", "-o", "json"]
    )
    if result.returncode != 0:
        raise ContractError(f"kubectl get {kind}/{name} failed in namespace {namespace}")
    if not (result.stdout or "").strip():
        return None
    try:
        return json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise ContractError(
            f"kubectl get {kind}/{name} returned invalid JSON in namespace {namespace}"
        ) from exc


def classify_resource(kind: str, namespace: str, name: str):
    document = _get_json(kind, namespace, name)
    if document is None:
        return None
    metadata = document.get("metadata") if isinstance(document, dict) else None
    return document, classify_owner(metadata)


def _metadata(document: Any) -> Dict[str, Any]:
    if not isinstance(document, dict):
        return {}
    metadata = document.get("metadata")
    return metadata if isinstance(metadata, dict) else {}


def _annotations(document: Any) -> Dict[str, Any]:
    annotations = _metadata(document).get("annotations")
    return annotations if isinstance(annotations, dict) else {}


def preflight_chart_resource(
    kind: str, namespace: str, release: str, name: str
) -> None:
    found = classify_resource(kind, namespace, name)
    if found is None:
        return
    document, _ = found
    metadata = _metadata(document)
    labels = metadata.get("labels") if isinstance(metadata.get("labels"), dict) else {}
    annotations = _annotations(document)
    if (
        labels.get(HELM_MANAGED_BY_LABEL) != HELM_MANAGED_BY_VALUE
        or annotations.get(HELM_RELEASE_NAME_ANNOTATION) != release
        or annotations.get(HELM_RELEASE_NAMESPACE_ANNOTATION) != namespace
    ):
        display = "Secret" if kind.lower() == "secret" else "ConfigMap"
        raise OwnershipConflictError(
            f"{display} {namespace}/{name} is not owned by Helm release "
            f"{release!r} in namespace {namespace!r}. This is a Helm release "
            "ownership conflict: remediate it through the Helm release "
            f"(helm upgrade/reinstall or adopt/remove the conflicting {display}); "
            "migrate-legacy only transfers installer ownership for "
            "legacy-labelled installer Secrets/ConfigMaps and cannot change "
            f"Helm ownership. For installer-owned legacy resources: "
            f"{legacy_migration_guidance()}"
        )


def preflight_chart_configmap(namespace: str, release: str, name: str) -> None:
    preflight_chart_resource("configmap", namespace, release, name)


def preflight_chart_secret(namespace: str, release: str, name: str) -> None:
    preflight_chart_resource("secret", namespace, release, name)


def secret_contains_key(document: Any, key: Any) -> bool:
    if not isinstance(document, dict) or not isinstance(key, str) or not key:
        return False
    for section_name in ("data", "stringData"):
        section = document.get(section_name)
        if isinstance(section, dict) and key in section:
            return True
    return False


def preflight_secret_absent_or_owned(
    namespace: str,
    name: str,
    installer: str,
    *,
    allow_deprecated: bool = False,
) -> None:
    validate_installer(installer)
    found = classify_resource("secret", namespace, name)
    if found is None:
        return
    document, owner = found
    if owner.kind != "current" or owner.installer != installer:
        raise OwnershipConflictError(
            f"Secret {namespace}/{name} is not owned by installer {installer!r}. "
            f"{legacy_migration_guidance(installer)}"
        )
    if _annotations(document).get(LIFECYCLE_ANNOTATION) == DEPRECATED and not allow_deprecated:
        raise OwnershipConflictError(
            f"Secret {namespace}/{name} is deprecated and cannot be reused"
        )


def create_owned_secret(namespace: str, document: Dict[str, Any]) -> None:
    if not isinstance(namespace, str) or not namespace.strip():
        raise ContractError("namespace must be a nonempty string")
    if not isinstance(document, dict):
        raise ContractError("secret document must be a mapping")
    if document.get("kind") != "Secret":
        raise ContractError("secret document kind must be Secret")
    metadata = document.get("metadata")
    if not isinstance(metadata, dict):
        raise ContractError("secret document must include metadata")
    name = metadata.get("name")
    if not isinstance(name, str) or not name.strip():
        raise ContractError("secret document must include metadata.name")
    if metadata.get("namespace") != namespace:
        raise ContractError(
            f"secret document namespace must match {namespace!r}"
        )
    owner = classify_owner(metadata)
    if owner.kind != "current" or owner.installer not in INSTALLERS:
        raise ContractError("secret document must include unified ownership metadata")
    existing = classify_resource("secret", namespace, name)
    if existing is not None:
        _, owner = existing
        raise OwnershipConflictError(
            f"Secret {namespace}/{name} already exists ({owner.kind}); refusing to overwrite"
        )
    try:
        payload = json.dumps(document)
    except (TypeError, ValueError) as exc:
        raise ContractError(f"secret document for {namespace}/{name} is not JSON serializable") from exc
    result = _kubectl_json(["create", "-f", "-"], stdin=payload)
    if result.returncode != 0:
        raise ContractError(
            f"kubectl create secret/{name} failed in namespace {namespace} "
            f"(exit {result.returncode})"
        )


def mark_deprecated(
    kind: str,
    namespace: str,
    name: str,
    installer: Optional[str] = None,
) -> None:
    target_installer = validate_installer(installer) if installer is not None else None
    found = classify_resource(kind, namespace, name)
    if found is None:
        return
    document, owner = found
    if owner.kind != "current" or owner.installer not in INSTALLERS:
        return
    if target_installer is not None and owner.installer != target_installer:
        return
    if _annotations(document).get(LIFECYCLE_ANNOTATION) == DEPRECATED:
        return
    patch = json.dumps(
        {"metadata": {"annotations": {LIFECYCLE_ANNOTATION: DEPRECATED}}}
    )
    result = _kubectl_json(
        ["patch", kind, name, "-n", namespace, "--type", "merge", "-p", patch]
    )
    if result.returncode != 0:
        raise ContractError(
            f"kubectl patch {kind}/{name} failed in namespace {namespace} "
            f"(exit {result.returncode})"
        )


def _owned_documents(
    kind: str,
    namespace: str,
    name_prefix: str,
    installer: Optional[str] = None,
) -> List[Dict[str, Any]]:
    target_installer = validate_installer(installer) if installer is not None else None
    result = _kubectl_json(
        [
            "get",
            kind,
            "-n",
            namespace,
            "-l",
            f"{MANAGED_BY_LABEL}={MANAGED_BY_VALUE}",
            "-o",
            "json",
        ]
    )
    if result.returncode != 0:
        raise ContractError(f"kubectl list {kind} failed in namespace {namespace}")
    try:
        payload = json.loads(result.stdout) if (result.stdout or "").strip() else {}
    except json.JSONDecodeError as exc:
        raise ContractError(
            f"kubectl list {kind} returned invalid JSON in namespace {namespace}"
        ) from exc
    if not isinstance(payload, dict):
        raise ContractError(
            f"kubectl list {kind} returned invalid payload in namespace {namespace}"
        )
    items = payload.get("items", [])
    if not isinstance(items, list):
        raise ContractError(
            f"kubectl list {kind} returned invalid items in namespace {namespace}"
        )
    documents = []
    for item in items:
        if not isinstance(item, dict):
            continue
        metadata = _metadata(item)
        name = metadata.get("name")
        if not isinstance(name, str) or not name.startswith(name_prefix):
            continue
        suffix = name[len(name_prefix):]
        if not REVISION_RE.fullmatch(suffix):
            continue
        owner = classify_owner(metadata)
        if owner.kind != "current" or owner.installer not in INSTALLERS:
            continue
        if target_installer is not None and owner.installer != target_installer:
            continue
        documents.append(item)
    return documents


def _all_owned_documents(
    kind: str,
    namespace: str,
    installer: Optional[str] = None,
) -> List[Dict[str, Any]]:
    target_installer = validate_installer(installer) if installer is not None else None
    result = _kubectl_json(
        [
            "get", kind, "-n", namespace,
            "-l", f"{MANAGED_BY_LABEL}={MANAGED_BY_VALUE}",
            "-o", "json",
        ]
    )
    if result.returncode != 0:
        raise ContractError(f"kubectl list {kind} failed in namespace {namespace}")
    try:
        payload = json.loads(result.stdout) if (result.stdout or "").strip() else {}
    except json.JSONDecodeError as exc:
        raise ContractError(
            f"kubectl list {kind} returned invalid JSON in namespace {namespace}"
        ) from exc
    if not isinstance(payload, dict):
        raise ContractError(
            f"kubectl list {kind} returned invalid payload in namespace {namespace}"
        )
    items = payload.get("items", [])
    if not isinstance(items, list):
        raise ContractError(
            f"kubectl list {kind} returned invalid items in namespace {namespace}"
        )
    documents = []
    for item in items:
        if not isinstance(item, dict):
            continue
        owner = classify_owner(_metadata(item))
        if owner.kind != "current" or owner.installer not in INSTALLERS:
            continue
        if target_installer is not None and owner.installer != target_installer:
            continue
        documents.append(item)
    return sorted(documents, key=lambda doc: _metadata(doc).get("name", ""))


def list_deprecated_owned_resources(
    kind: str,
    namespace: str,
    installer: Optional[str] = None,
) -> List[str]:
    return sorted(
        _metadata(document).get("name")
        for document in _all_owned_documents(kind, namespace, installer)
        if _annotations(document).get(LIFECYCLE_ANNOTATION) == DEPRECATED
        and isinstance(_metadata(document).get("name"), str)
    )


def _cleanup_secret_matches_release(release: str, name: str) -> bool:
    pattern = re.compile(
        rf"^{re.escape(release)}-(?:rc|oc)-llm-keys-rev-[0-9a-f]{{16}}$"
    )
    if pattern.fullmatch(name):
        return True
    if name == f"{release}-llm-keys":
        return True
    return release == "openan" and name == LEGACY_LLM_SECRET


def _cleanup_configmap_matches_release(release: str, name: str) -> bool:
    return name.startswith(f"{release}-") and len(name) > len(release) + 1


def list_cleanup_targets(
    namespace: str,
    release: str,
    installer: str,
) -> Tuple[List[Tuple[str, str]], List[Tuple[str, str]]]:
    validate_release(release)
    validate_installer(installer)
    _validate_namespace(namespace)
    targets = set()
    skipped = set()
    for kind in ("secret", "configmap"):
        for document in _all_owned_documents(kind, namespace, installer):
            metadata = _metadata(document)
            name = metadata.get("name")
            if not isinstance(name, str) or not name:
                continue
            if _annotations(document).get(LIFECYCLE_ANNOTATION) != DEPRECATED:
                continue
            if kind == "secret":
                matched = _cleanup_secret_matches_release(release, name)
            else:
                matched = _cleanup_configmap_matches_release(release, name)
            if matched:
                targets.add((kind, name))
            else:
                skipped.add((kind, name))
    return sorted(targets), sorted(skipped)


def _owned_names(
    kind: str,
    namespace: str,
    name_prefix: str,
    installer: Optional[str] = None,
) -> List[str]:
    names = {
        document["metadata"]["name"]
        for document in _owned_documents(kind, namespace, name_prefix, installer)
    }
    return sorted(names)


def list_deprecated_owned(
    kind: str,
    namespace: str,
    name_prefix: str,
    installer: Optional[str] = None,
) -> List[str]:
    names = {
        document["metadata"]["name"]
        for document in _owned_documents(kind, namespace, name_prefix, installer)
        if _annotations(document).get(LIFECYCLE_ANNOTATION) == DEPRECATED
    }
    return sorted(names)


def delete_owned_resource(
    kind: str,
    namespace: str,
    name: str,
    installer: Optional[str] = None,
    *,
    require_deprecated: bool = False,
) -> None:
    target_installer = validate_installer(installer) if installer is not None else None
    found = classify_resource(kind, namespace, name)
    if found is None:
        return
    document, owner = found
    if owner.kind != "current" or owner.installer not in INSTALLERS:
        raise OwnershipConflictError(
            f"refusing to delete non-owned {kind}/{namespace}/{name}"
        )
    if target_installer is not None and owner.installer != target_installer:
        raise OwnershipConflictError(
            f"refusing to delete {kind}/{namespace}/{name} owned by "
            f"installer {owner.installer!r}, expected {target_installer!r}"
        )
    if (
        require_deprecated
        and _annotations(document).get(LIFECYCLE_ANNOTATION) != DEPRECATED
    ):
        raise OwnershipConflictError(
            f"refusing to delete non-deprecated {kind}/{namespace}/{name}"
        )
    result = _kubectl_json(
        ["delete", kind, name, "-n", namespace, "--ignore-not-found"]
    )
    if result.returncode != 0:
        raise ContractError(
            f"kubectl delete {kind}/{name} failed in namespace {namespace} "
            f"(exit {result.returncode})"
        )


def _component_prefix(release: str, component: str) -> str:
    validate_release(release)
    validate_component(component)
    return f"{release}-{COMPONENT_SLUG[component]}-llm-keys-"


def _current_secret_reference(value: Any, context: str) -> Optional[str]:
    if value is None or value == "":
        return None
    if not isinstance(value, str):
        raise ContractError(f"{context} must be a string")
    return value


def _current_secret_refs(values: Any) -> set:
    if not isinstance(values, dict):
        raise ContractError("values must be a mapping")
    current = set()
    for component in COMPONENTS:
        component_values = values.get(component)
        if component_values is None:
            continue
        if not isinstance(component_values, dict):
            raise ContractError(f"values.{component} must be a mapping")
        if component_values.get("enabled") is False:
            continue
        llm = component_values.get("llm")
        if llm is None:
            llm = {}
        if not isinstance(llm, dict):
            raise ContractError(f"values.{component}.llm must be a mapping")
        for capability in CAPABILITIES:
            cfg = llm.get(capability)
            if cfg is None:
                continue
            if not isinstance(cfg, dict):
                raise ContractError(
                    f"values.{component}.llm.{capability} must be a mapping"
                )
            if cfg.get("enabled") is False:
                continue
            secret = _current_secret_reference(
                cfg.get("existingSecret"),
                f"values.{component}.llm.{capability}.existingSecret",
            )
            if secret is not None:
                current.add(secret)
        if component == "orchestration":
            a2at = component_values.get("a2atLlm")
            if a2at is not None:
                if not isinstance(a2at, dict):
                    raise ContractError("values.orchestration.a2atLlm must be a mapping")
                if a2at.get("enabled") is not False:
                    secret = _current_secret_reference(
                        a2at.get("existingSecret"),
                        "values.orchestration.a2atLlm.existingSecret",
                    )
                    if secret is not None:
                        current.add(secret)
    return current


def retire_values_resources(
    namespace: str,
    release: str,
    values: Dict[str, Any],
    installer: str,
) -> None:
    validate_release(release)
    validate_installer(installer)
    current = _current_secret_refs(values)
    obsolete = set()
    for component in COMPONENTS:
        prefix = _component_prefix(release, component)
        for name in _owned_names("secret", namespace, prefix, installer):
            if name in current:
                continue
            obsolete.add(name)
    for name in sorted(obsolete):
        mark_deprecated("secret", namespace, name, installer=installer)


def _validate_namespace(namespace: str) -> str:
    if not isinstance(namespace, str) or not namespace.strip():
        raise ContractError("namespace must be a nonempty string")
    return namespace


def _reject_unknown_fields(mapping: Dict[str, Any], allowed: Sequence[str], context: str) -> None:
    unknown = sorted(set(mapping) - set(allowed))
    if unknown:
        raise ContractError(
            f"{context} contain unsupported fields: {', '.join(unknown)}"
        )


def _require_handoff_string(
    mapping: Dict[str, Any], key: str, context: str
) -> str:
    if key not in mapping:
        raise ContractError(f"{context}.{key} is required")
    value = mapping.get(key)
    if not isinstance(value, str):
        raise ContractError(f"{context}.{key} must be a string")
    return value


def _normalize_handoff_component(
    release: str, component: str, raw: Any
) -> Dict[str, Any]:
    if component not in COMPONENTS:
        raise ContractError(f"unknown component: {component!r}")
    if not isinstance(raw, dict):
        raise ContractError(f"handoff.components.{component} must be a mapping")
    _reject_unknown_fields(
        raw, HANDOFF_COMPONENT_FIELDS, f"handoff.components.{component}"
    )
    revision = _require_handoff_string(raw, "llmRevision", f"components.{component}")
    secret = _require_handoff_string(raw, "secret", f"components.{component}")
    if "values" in raw:
        if "llm" in raw or "a2atLlm" in raw:
            raise ContractError(
                f"components.{component} must not mix values with flattened fields"
            )
        values = raw.get("values")
        if not isinstance(values, dict):
            raise ContractError(f"components.{component}.values must be a mapping")
        _reject_unknown_fields(
            values, HANDOFF_VALUES_FIELDS, f"components.{component}.values"
        )
        values_revision = _require_handoff_string(
            values, "llmRevision", f"components.{component}.values"
        )
        if values_revision != revision:
            raise ContractError(
                f"components.{component}.llmRevision does not match its values fragment"
            )
        llm = values.get("llm")
        a2at = values.get("a2atLlm")
    else:
        llm = raw.get("llm")
        a2at = raw.get("a2atLlm")
    if not isinstance(llm, dict):
        raise ContractError(f"components.{component}.llm must be a mapping")
    _reject_unknown_fields(llm, CAPABILITIES, f"components.{component}.llm")
    canonical_llm: Dict[str, Dict[str, str]] = {}
    for capability in CAPABILITIES:
        cfg = llm.get(capability)
        context = f"components.{component}.llm.{capability}"
        if not isinstance(cfg, dict):
            raise ContractError(f"{context} must be a mapping")
        _reject_unknown_fields(cfg, LLM_CAPABILITY_FIELDS, context)
        canonical_llm[capability] = {
            field_name: _require_handoff_string(cfg, field_name, context)
            for field_name in LLM_CAPABILITY_FIELDS
        }
        enabled = any(
            canonical_llm[capability][field_name].strip()
            for field_name in ("model", "url", "existingSecret", "existingSecretKey")
        )
        if enabled:
            for field_name in LLM_CAPABILITY_FIELDS:
                if not canonical_llm[capability][field_name].strip():
                    raise ContractError(
                        f"{context}.{field_name} is required when the capability is enabled"
                    )
            expected_key = secret_key(component, capability)
            if canonical_llm[capability]["existingSecretKey"] != expected_key:
                raise ContractError(
                    f"{context}.existingSecretKey must be {expected_key!r}"
                )
    fragment: Dict[str, Any] = {
        "llm": canonical_llm,
        "llmRevision": revision,
    }
    refs = {
        cfg["existingSecret"]
        for cfg in canonical_llm.values()
        if cfg["existingSecret"]
    }
    if component == "orchestration":
        if not isinstance(a2at, dict):
            raise ContractError(
                "components.orchestration.a2atLlm must be a mapping"
            )
        _reject_unknown_fields(a2at, A2AT_LLM_FIELDS, "components.orchestration.a2atLlm")
        canonical_a2at = {
            field_name: _require_handoff_string(
                a2at, field_name, "components.orchestration.a2atLlm"
            )
            for field_name in A2AT_LLM_FIELDS
        }
        enabled = any(
            canonical_a2at[field_name].strip()
            for field_name in ("model", "baseUrl", "existingSecret", "existingSecretKey")
        )
        if enabled:
            for field_name in A2AT_LLM_FIELDS:
                if not canonical_a2at[field_name].strip():
                    raise ContractError(
                        f"components.orchestration.a2atLlm.{field_name} is "
                        "required when a2atLlm is enabled"
                    )
            if canonical_a2at["existingSecretKey"] != A2AT_SECRET_KEY:
                raise ContractError(
                    "components.orchestration.a2atLlm.existingSecretKey must be "
                    f"{A2AT_SECRET_KEY!r}"
                )
        fragment["a2atLlm"] = canonical_a2at
        if canonical_a2at["existingSecret"]:
            refs.add(canonical_a2at["existingSecret"])
    elif a2at is not None:
        raise ContractError(
            f"components.{component}.a2atLlm is only valid for orchestration"
        )
    if revision == "":
        if refs or secret:
            raise ContractError(
                f"components.{component}.llmRevision is empty but references LLM Secrets"
            )
    elif not REVISION_RE.fullmatch(revision):
        raise ContractError(
            f"components.{component}.llmRevision is invalid; "
            "expected the canonical rev-<16 hex> format"
        )
    else:
        expected_secret = secret_name(release, component, revision)
        if secret and secret != expected_secret:
            raise ContractError(
                f"components.{component}.secret does not match canonical secret name "
                f"{expected_secret}"
            )
    if refs:
        if not secret:
            raise ContractError(
                f"components.{component}.secret is required when LLM Secret references are present"
            )
        if refs != {secret}:
            raise ContractError(
                f"components.{component}.llm Secret references must match {secret}"
            )
    return {
        "llmRevision": revision,
        "secret": secret,
        "values": fragment,
    }


def _normalize_handoff_resources(
    value: Any, context: str, *, allow_strings: bool = False
) -> List[Any]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise ContractError(f"{context} must be a list")
    result: List[Any] = []
    for item in value:
        if allow_strings and isinstance(item, str):
            if not item.strip():
                raise ContractError(f"{context} entries must be nonempty strings")
            result.append(item)
            continue
        if not isinstance(item, dict):
            raise ContractError(f"{context} items must be mappings")
        _reject_unknown_fields(item, HANDOFF_RESOURCE_FIELDS, context)
        if "kind" not in item or "name" not in item:
            raise ContractError(f"{context} items require kind and name")
        kind = _require_handoff_string(item, "kind", context)
        if kind not in ("secret", "configmap"):
            raise ContractError(
                f"{context}.kind must be 'secret' or 'configmap' (got {kind!r})"
            )
        name = _require_handoff_string(item, "name", context)
        if not name.strip():
            raise ContractError(f"{context}.name must be nonempty")
        normalized = {"kind": kind, "name": name}
        if "action" in item:
            action = _require_handoff_string(item, "action", context)
            if not action.strip():
                raise ContractError(f"{context}.action must be nonempty")
            normalized["action"] = action
        result.append(normalized)
    return result


def validate_handoff(
    data: Any,
    *,
    installer: Optional[str] = None,
    release: Optional[str] = None,
    namespace: Optional[str] = None,
) -> Dict[str, Any]:
    if not isinstance(data, dict):
        raise ContractError("handoff must be a JSON object")
    _reject_unknown_fields(data, HANDOFF_TOP_LEVEL_FIELDS, "handoff")
    handoff_namespace = _require_handoff_string(data, "namespace", "handoff")
    _validate_namespace(handoff_namespace)
    handoff_release = _require_handoff_string(data, "release", "handoff")
    validate_release(handoff_release)
    handoff_installer = _require_handoff_string(data, "installer", "handoff")
    validate_installer(handoff_installer)
    if installer is not None:
        validate_installer(installer)
        if handoff_installer != installer:
            raise ContractError(
                f"handoff installer {handoff_installer!r} does not match expected "
                f"installer {installer!r}"
            )
    if release is not None:
        validate_release(release)
        if handoff_release != release:
            raise ContractError(
                f"handoff release {handoff_release!r} does not match expected release {release!r}"
            )
    if namespace is not None:
        _validate_namespace(namespace)
        if handoff_namespace != namespace:
            raise ContractError(
                f"handoff namespace {handoff_namespace!r} does not match expected namespace {namespace!r}"
            )
    if "components" not in data:
        raise ContractError("handoff.components is required")
    components_raw = data.get("components")
    if not isinstance(components_raw, dict):
        raise ContractError("handoff.components must be a mapping")
    components: Dict[str, Any] = {}
    for component in sorted(components_raw):
        components[component] = _normalize_handoff_component(
            handoff_release, component, components_raw[component]
        )
    adopted = _normalize_handoff_resources(
        data.get("adopted_resources", []), "handoff.adopted_resources"
    )
    actions = _normalize_handoff_resources(
        data.get("actions", []), "handoff.actions", allow_strings=True
    )
    return {
        "namespace": handoff_namespace,
        "release": handoff_release,
        "installer": handoff_installer,
        "components": components,
        "adopted_resources": adopted,
        "actions": actions,
    }


def handoff_values(handoff: Dict[str, Any], *, validated: bool = False) -> Dict[str, Any]:
    normalized = handoff if validated else validate_handoff(handoff)
    return {
        component: copy.deepcopy(entry["values"])
        for component, entry in normalized["components"].items()
    }


def _check_handoff_permissions(path: str, st: Optional[os.stat_result] = None) -> None:
    if st is None:
        try:
            st = os.lstat(path)
        except OSError as exc:
            raise ContractError(f"handoff file is not readable: {path}") from exc
    if stat.S_ISLNK(st.st_mode):
        raise ContractError(f"handoff file must not be a symbolic link: {path}")
    if not stat.S_ISREG(st.st_mode):
        raise ContractError(f"handoff file must be a regular file: {path}")
    if os.name == "nt":
        return
    mode = st.st_mode & 0o777
    if mode != 0o600:
        raise ContractError(
            f"handoff file {path} must have mode exactly 0600 "
            f"(current mode {oct(mode)}); run: chmod 600 {path}"
        )


def load_handoff(
    path: Union[str, os.PathLike],
    *,
    installer: Optional[str] = None,
    release: Optional[str] = None,
    namespace: Optional[str] = None,
) -> Dict[str, Any]:
    path_text = os.fspath(path)
    try:
        st = os.lstat(path_text)
    except FileNotFoundError as exc:
        raise ContractError(
            f"handoff file does not exist or is not a regular file: {path_text}"
        ) from exc
    except OSError as exc:
        raise ContractError(f"handoff file is not readable: {path_text}") from exc
    _check_handoff_permissions(path_text, st)
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path_text, flags)
    except OSError as exc:
        raise ContractError(f"handoff file is not readable: {path_text}") from exc
    try:
        _check_handoff_permissions(path_text, os.fstat(fd))
        stream = os.fdopen(fd, "r", encoding="utf-8")
        fd = -1
    except Exception:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
        raise
    try:
        with stream:
            data = json.load(stream)
    except OSError as exc:
        raise ContractError(f"handoff file is not readable: {path_text}") from exc
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise ContractError(f"handoff file is not valid JSON: {path_text}") from exc
    return validate_handoff(
        data, installer=installer, release=release, namespace=namespace
    )


def _open_private_temp(parent: str, prefix: str) -> Tuple[int, str]:
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    for _ in range(100):
        name = os.path.join(parent, f"{prefix}{secrets.token_hex(8)}.tmp")
        try:
            fd = os.open(name, flags, 0o600)
        except FileExistsError:
            continue
        try:
            if os.name != "nt":
                os.fchmod(fd, 0o600)
        except OSError:
            try:
                os.close(fd)
            except OSError:
                pass
            try:
                os.unlink(name)
            except OSError:
                pass
            raise
        return fd, name
    raise ContractError(f"could not create private temp file in {parent}")


def _validate_handoff_write_target(
    path: Union[str, os.PathLike],
) -> Tuple[str, str]:
    path_text = os.fspath(path)
    try:
        st = os.lstat(path_text)
    except FileNotFoundError:
        st = None
    except OSError as exc:
        raise ContractError(f"handoff path is not accessible: {path_text}") from exc
    if st is not None:
        _check_handoff_permissions(path_text, st)
    parent = os.path.dirname(os.path.abspath(path_text))
    try:
        if parent:
            os.makedirs(parent, exist_ok=True)
    except OSError as exc:
        raise ContractError(
            f"handoff target directory is not writable: {parent}"
        ) from exc
    probe_fd = None
    probe_path = None
    try:
        probe_fd, probe_path = _open_private_temp(
            parent, ".openan-handoff-probe-"
        )
        os.close(probe_fd)
        probe_fd = None
        os.unlink(probe_path)
        probe_path = None
    except (OSError, ContractError) as exc:
        raise ContractError(
            f"handoff target directory is not writable: {parent}"
        ) from exc
    finally:
        if probe_fd is not None:
            try:
                os.close(probe_fd)
            except OSError:
                pass
        if probe_path is not None:
            try:
                os.unlink(probe_path)
            except OSError:
                pass
    return path_text, parent


def write_handoff(path: Union[str, os.PathLike], data: Dict[str, Any]) -> None:
    normalized = validate_handoff(data)
    try:
        payload = json.dumps(normalized, indent=2, sort_keys=True) + "\n"
    except (TypeError, ValueError) as exc:
        raise ContractError("handoff data is not JSON serializable") from exc
    path_text, parent = _validate_handoff_write_target(path)
    try:
        fd, temp_path = _open_private_temp(parent, ".openan-handoff-")
    except (OSError, ContractError) as exc:
        raise ContractError(
            f"handoff target directory is not writable: {parent}"
        ) from exc
    try:
        stream = os.fdopen(fd, "w", encoding="utf-8")
        fd = -1
        with stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        try:
            st = os.lstat(path_text)
        except FileNotFoundError:
            st = None
        if st is not None:
            _check_handoff_permissions(path_text, st)
        os.replace(temp_path, path_text)
        temp_path = None
        if os.name != "nt":
            try:
                os.chmod(path_text, 0o600)
            except OSError:
                pass
    except OSError as exc:
        raise ContractError(f"handoff file could not be written: {path_text}") from exc
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
        if temp_path is not None:
            try:
                os.unlink(temp_path)
            except OSError:
                pass


def _current_release_values(
    namespace: str, release: str, helm_bin: str = "helm"
) -> Dict[str, Any]:
    try:
        result = subprocess.run(
            [helm_bin, "get", "values", release, "-n", namespace, "-o", "json"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=HELM_TIMEOUT_SECONDS,
            env=_sanitized_child_env(),
        )
    except subprocess.TimeoutExpired as exc:
        raise ContractError(
            f"helm get values timed out after {HELM_TIMEOUT_SECONDS}s"
        ) from exc
    except OSError as exc:
        raise ContractError(f"helm get values failed to start: {exc}") from exc
    if result.returncode != 0:
        combined = "\n".join(
            part for part in (result.stdout or "", result.stderr or "")
            if part.strip()
        ).lower()
        if "not found" in combined or "no such release" in combined:
            return {}
        raise ContractError(
            f"helm get values failed in namespace {namespace} "
            f"(exit {result.returncode}); verify cluster connectivity and RBAC"
        )
    text = (result.stdout or "").strip()
    if not text:
        return {}
    try:
        payload = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ContractError("Helm release values are not valid JSON") from exc
    if not isinstance(payload, dict):
        raise ContractError("Helm release values must be a JSON object")
    return payload


def _get_release_values(
    namespace: str, release: str, helm_bin: str = "helm"
) -> Dict[str, Any]:
    try:
        return _current_release_values(namespace, release, helm_bin)
    except TypeError:
        # Test doubles and older wraps may accept only (namespace, release).
        if helm_bin == "helm":
            return _current_release_values(namespace, release)
        raise


def _kubectl_get_optional_json(
    kind: str, namespace: str, name: str
) -> Optional[Dict[str, Any]]:
    result = _kubectl_json(["get", kind, name, "-n", namespace, "-o", "json"])
    if result.returncode != 0:
        combined = "\n".join(
            part for part in (result.stdout or "", result.stderr or "")
            if part.strip()
        ).lower()
        if "notfound" in combined or "not found" in combined:
            return None
        raise ContractError(
            f"kubectl get {kind}/{name} failed in namespace {namespace} "
            f"(exit {result.returncode}); verify cluster connectivity and RBAC"
        )
    text = (result.stdout or "").strip()
    if not text:
        return None
    try:
        payload = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ContractError(
            f"kubectl get {kind}/{name} returned invalid JSON in namespace {namespace}"
        ) from exc
    if payload is None:
        return None
    if not isinstance(payload, dict):
        raise ContractError(
            f"kubectl get {kind}/{name} returned an invalid object in namespace {namespace}"
        )
    return payload


def _list_legacy_by_label(
    kind: str, namespace: str, installer: str
) -> List[Dict[str, Any]]:
    label = LEGACY_LABEL_BY_INSTALLER[installer]
    result = _kubectl_json(
        [
            "get", kind, "-n", namespace,
            "-l", f"{label}=true", "-o", "json",
        ]
    )
    if result.returncode != 0:
        raise ContractError(f"kubectl list {kind} failed in namespace {namespace}")
    try:
        payload = json.loads(result.stdout) if (result.stdout or "").strip() else {}
    except json.JSONDecodeError as exc:
        raise ContractError(
            f"kubectl list {kind} returned invalid JSON in namespace {namespace}"
        ) from exc
    if not isinstance(payload, dict):
        raise ContractError(
            f"kubectl list {kind} returned invalid payload in namespace {namespace}"
        )
    items = payload.get("items", [])
    if not isinstance(items, list):
        raise ContractError(
            f"kubectl list {kind} returned invalid items in namespace {namespace}"
        )
    documents = []
    for item in items:
        if not isinstance(item, dict):
            continue
        metadata = _metadata(item)
        labels = metadata.get("labels")
        if not isinstance(labels, dict) or labels.get(label) != "true":
            continue
        name = metadata.get("name")
        if not isinstance(name, str) or not name:
            continue
        documents.append(item)
    return documents


def _online_known_secret_names(release: str) -> set:
    prefix = f"{release}-"
    names = {
        prefix + suffix for suffix in (
            "pg", "mysql", "rc-db", "oc-db", "rc-runtime", "oc-runtime",
            "rc-credentials", "rc-tls", "oc-tls", "ingress-client",
            "registry-client", "public-tls",
        )
    }
    names.add(LEGACY_LLM_SECRET)
    names.add(f"{release}-llm-keys")
    return names


def _offline_known_secret_names(release: str) -> set:
    names = {
        LEGACY_LLM_SECRET,
        "openan-db-credentials",
        "openan-admin",
        "openan-rc-tls",
        "openan-oc-tls",
        "openan-ingress-client",
        "openan-registry-client",
        "openan-public-tls",
    }
    prefix = f"{release}-"
    for suffix in (
        "llm-keys", "db-credentials", "admin", "rc-tls", "oc-tls",
        "ingress-client", "registry-client", "public-tls",
    ):
        names.add(prefix + suffix)
    return names


def _known_secret_names(release: str, installer: str) -> set:
    if installer == "online":
        return _online_known_secret_names(release)
    return _offline_known_secret_names(release)


def _legacy_model_configmap_names(
    release: str, release_values: Dict[str, Any], installer: str
) -> set:
    names = {f"{release}-rc-models", f"{release}-oc-models"}
    if installer == "offline":
        names.update({
            "registry-center-models",
            "orchestration-center-models",
        })
    for component in COMPONENTS:
        block = release_values.get(component)
        if not isinstance(block, dict):
            continue
        configured = block.get("modelsConfigMap")
        if isinstance(configured, str) and configured.strip():
            names.add(configured.strip())
    return names


def _known_configmap_names(
    release: str, installer: str, release_values: Dict[str, Any]
) -> set:
    names = _legacy_model_configmap_names(release, release_values, installer)
    if installer == "offline":
        names.update({
            "registry-center-config",
            "orchestration-center-config",
            "registry-center-models",
            "orchestration-center-models",
            "openan-frontend-nginx-config",
        })
    return names


def _legacy_resource_action(
    kind: str,
    name: str,
    release: str,
    release_values: Dict[str, Any],
    installer: str,
) -> str:
    if kind == "secret":
        if name in (LEGACY_LLM_SECRET, f"{release}-llm-keys"):
            return "deprecate"
        return "adopt"
    model_configmaps = _legacy_model_configmap_names(
        release, release_values, installer
    )
    if name in model_configmaps:
        return "deprecate"
    return "adopt"


def _scan_legacy_kind(
    kind: str,
    namespace: str,
    release: str,
    release_values: Dict[str, Any],
    installer: str,
    *,
    legacy_labels_only: bool = True,
) -> List[Dict[str, Any]]:
    label = LEGACY_LABEL_BY_INSTALLER[installer]
    if kind == "secret":
        known = _known_secret_names(release, installer)
    else:
        known = _known_configmap_names(release, installer, release_values)
    if legacy_labels_only:
        documents = _list_legacy_by_label(kind, namespace, installer)
        if not documents:
            for name in sorted(known):
                document = _kubectl_get_optional_json(kind, namespace, name)
                if document is None:
                    continue
                metadata = _metadata(document)
                labels = metadata.get("labels")
                if not isinstance(labels, dict) or labels.get(label) != "true":
                    continue
                documents.append(document)
    else:
        documents = []
        for name in sorted(known):
            document = _kubectl_get_optional_json(kind, namespace, name)
            if document is not None:
                documents.append(document)
    entries = []
    seen = set()
    for document in documents:
        metadata = _metadata(document)
        name = metadata.get("name")
        if not isinstance(name, str) or not name or name in seen:
            continue
        seen.add(name)
        if name not in known:
            continue
        labels = metadata.get("labels")
        labels = labels if isinstance(labels, dict) else {}
        if legacy_labels_only and labels.get(label) != "true":
            continue
        action = _legacy_resource_action(
            kind, name, release, release_values, installer
        )
        annotations = metadata.get("annotations")
        annotations = annotations if isinstance(annotations, dict) else {}
        entries.append({
            "kind": kind,
            "name": name,
            "action": action,
            "legacy_labels": {
                key: value for key, value in labels.items() if key in LEGACY_LABELS
            },
            "prior_labels": copy.deepcopy(labels),
            "prior_annotations": copy.deepcopy(annotations),
            "document": document,
        })
    return entries


def _legacy_resources(
    namespace: str,
    release: str,
    release_values: Dict[str, Any],
    installer: str,
    *,
    legacy_labels_only: bool = True,
) -> List[Dict[str, Any]]:
    entries = []
    for kind in ("secret", "configmap"):
        entries.extend(
            _scan_legacy_kind(
                kind, namespace, release, release_values, installer,
                legacy_labels_only=legacy_labels_only,
            )
        )
    entries.sort(key=lambda item: (item["kind"], item["name"]))
    return entries


def _plan_from_entries(
    namespace: str,
    release: str,
    installer: Optional[str],
    entries: List[Dict[str, Any]],
) -> Dict[str, Any]:
    items = [
        {"kind": entry["kind"], "name": entry["name"], "action": entry["action"]}
        for entry in entries
    ]
    return {
        "namespace": namespace,
        "release": release,
        "installer": installer,
        "legacy_secrets": sorted(
            entry["name"] for entry in entries if entry["kind"] == "secret"
        ),
        "legacy_configmaps": sorted(
            entry["name"] for entry in entries if entry["kind"] == "configmap"
        ),
        "items": items,
        "adopted_resources": copy.deepcopy(items),
    }


def _planned_component_outputs(
    plans: Dict[str, ComponentPlan]
) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
    components_output: Dict[str, Any] = {}
    create_items: List[Dict[str, Any]] = []
    for component in COMPONENTS:
        component_plan = plans.get(component)
        if component_plan is None or not component_plan.secret_values:
            continue
        components_output[component] = {
            "llmRevision": component_plan.revision,
            "secret": component_plan.secret_name,
            "values": component_plan.values,
        }
        create_items.append({
            "kind": "secret",
            "name": component_plan.secret_name,
            "action": "create",
            "component": component,
        })
    return components_output, create_items


def migrate_legacy_plan(
    release: str,
    namespace: str,
    installer: Optional[str] = None,
    *,
    legacy_labels_only: bool = True,
    helm_bin: str = "helm",
    release_values: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    validate_release(release)
    _validate_namespace(namespace)
    if installer is not None:
        validate_installer(installer)
    if release_values is None:
        release_values = _get_release_values(namespace, release, helm_bin)
    if not isinstance(release_values, dict):
        raise ContractError("release values must be a mapping")
    if installer is None:
        detected = []
        for candidate in INSTALLERS:
            if _legacy_resources(
                namespace, release, release_values, candidate,
                legacy_labels_only=legacy_labels_only,
            ):
                detected.append(candidate)
        if len(detected) > 1:
            raise ContractError(
                "both online and offline legacy-labelled resources were found; "
                "pass --installer explicitly"
            )
        installer = detected[0] if detected else "offline"
    entries = _legacy_resources(
        namespace, release, release_values, installer,
        legacy_labels_only=legacy_labels_only,
    )
    plan = _plan_from_entries(namespace, release, installer, entries)
    plans = _build_legacy_llm_plans(
        namespace, release, installer, entries, release_values
    )
    components_summary, create_items = _planned_component_outputs(plans)
    plan["items"].extend(create_items)
    plan["components"] = components_summary
    return plan


def _decode_secret_data(
    document: Dict[str, Any],
    namespace: str,
    name: str,
    keys: Optional[Sequence[str]] = None,
) -> Dict[str, str]:
    data = document.get("data")
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise ContractError(
            f"legacy Secret {namespace}/{name} has invalid data"
        )
    if keys is None:
        selected = list(data.keys())
    else:
        selected = [key for key in keys if key in data]
    decoded: Dict[str, str] = {}
    for key in selected:
        if not isinstance(key, str):
            raise ContractError(
                f"legacy Secret {namespace}/{name} has invalid data"
            )
        value = data.get(key)
        if not isinstance(value, str):
            raise ContractError(
                f"legacy Secret {namespace}/{name} has invalid data for {key}"
            )
        try:
            decoded[key] = base64.b64decode(
                value.encode("ascii"), validate=True
            ).decode("utf-8")
        except Exception as exc:
            raise ContractError(
                f"legacy Secret {namespace}/{name} key {key} could not be decoded"
            ) from exc
    return decoded


def _already_unified(document: Dict[str, Any]) -> bool:
    owner = classify_owner(_metadata(document))
    return owner.kind == "current"


def _collect_legacy_keys(
    namespace: str,
    release: str,
    installer: str,
    entries: List[Dict[str, Any]],
) -> Dict[str, Dict[str, str]]:
    lookup = {
        (entry["kind"], entry["name"]): entry for entry in entries
    }
    keys: Dict[str, Dict[str, str]] = {}
    if installer == "offline":
        for secret_name in (LEGACY_LLM_SECRET, f"{release}-llm-keys"):
            entry = lookup.get(("secret", secret_name))
            if entry is None or _already_unified(entry["document"]):
                continue
            data = _decode_secret_data(
                entry["document"], namespace, secret_name,
                keys=list(LEGACY_OFFLINE_KEY_MAP.keys()),
            )
            for legacy_key, (component, capability) in LEGACY_OFFLINE_KEY_MAP.items():
                value = data.get(legacy_key)
                if isinstance(value, str) and value.strip():
                    keys.setdefault(component, {})[capability] = value
        return keys
    for component in COMPONENTS:
        secret_name = f"{release}-{LEGACY_ONLINE_RUNTIME_SUFFIX[component]}"
        entry = lookup.get(("secret", secret_name))
        if entry is None or _already_unified(entry["document"]):
            continue
        mapped_keys = LEGACY_ONLINE_RUNTIME_KEYS[component]
        data = _decode_secret_data(
            entry["document"], namespace, secret_name,
            keys=list(mapped_keys.keys()),
        )
        for legacy_key, capability in mapped_keys.items():
            value = data.get(legacy_key)
            if isinstance(value, str) and value.strip():
                keys.setdefault(component, {})[capability] = value
    return keys


def _is_placeholder_model(model: str, url: str) -> bool:
    model_text = (model or "").strip()
    url_text = (url or "").strip()
    if model_text in PLACEHOLDER_MODEL_NAMES or url_text in PLACEHOLDER_URLS:
        return True
    if model_text.startswith("your-") and model_text.endswith("-model"):
        return True
    return any(url_text.startswith(prefix) for prefix in PLACEHOLDER_URL_PREFIXES)


def _model_from_values(
    release_values: Dict[str, Any], component: str
) -> Dict[str, Any]:
    block = release_values.get(component)
    if not isinstance(block, dict):
        return {}
    result: Dict[str, Any] = {}
    llm = block.get("llm")
    if isinstance(llm, dict):
        for capability in CAPABILITIES:
            cfg = llm.get(capability)
            if not isinstance(cfg, dict):
                continue
            model = cfg.get("model")
            url = cfg.get("url")
            if not isinstance(model, str) or not isinstance(url, str):
                continue
            model = model.strip()
            url = url.strip()
            if model and url and not _is_placeholder_model(model, url):
                result[capability] = (model, url)
    if component == "orchestration":
        a2at = block.get("a2atLlm")
        if isinstance(a2at, dict):
            model = a2at.get("model")
            base_url = a2at.get("baseUrl")
            if not isinstance(base_url, str):
                base_url = a2at.get("base_url")
            provider = a2at.get("provider", "")
            if isinstance(model, str) and isinstance(base_url, str):
                model = model.strip()
                base_url = base_url.strip()
                provider = provider.strip() if isinstance(provider, str) else ""
                if model and base_url and not _is_placeholder_model(model, base_url):
                    result["a2at"] = (model, base_url, provider)
    return result


def _strip_yaml_comment(line: str) -> str:
    quote: Optional[str] = None
    escaped = False
    index = 0
    while index < len(line):
        char = line[index]
        if quote == '"':
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                quote = None
        elif quote == "'":
            if char == "'":
                if index + 1 < len(line) and line[index + 1] == "'":
                    index += 2
                    continue
                quote = None
        elif char in ('"', "'"):
            quote = char
        elif char == "#" and (index == 0 or line[index - 1].isspace()):
            return line[:index].rstrip()
        index += 1
    return line.rstrip()


def _parse_yaml_scalar(raw: str) -> str:
    value = raw.strip()
    if not value:
        return ""
    if value.startswith('"') and value.endswith('"') and len(value) >= 2:
        try:
            parsed = json.loads(value)
            return parsed if isinstance(parsed, str) else str(parsed)
        except json.JSONDecodeError:
            return value[1:-1]
    if value.startswith("'") and value.endswith("'") and len(value) >= 2:
        return value[1:-1].replace("''", "'")
    return value


def _parse_models_text(text: Any) -> Dict[str, Any]:
    if not isinstance(text, str):
        return {}
    result: Dict[str, Any] = {}
    current: Optional[str] = None
    current_indent = -1
    fields: Dict[str, str] = {}

    def flush() -> None:
        nonlocal current, fields
        if current in CAPABILITIES:
            model = fields.get("model", "").strip()
            url = fields.get("url", "").strip()
            if model and url and not _is_placeholder_model(model, url):
                result[current] = (model, url)
        current = None
        fields = {}

    for raw_line in text.splitlines():
        line = _strip_yaml_comment(raw_line.rstrip("\r\n"))
        if not line.strip():
            continue
        indent = len(line) - len(line.lstrip(" "))
        stripped = line.strip()
        match_capability = re.match(r"^(chat|embed|rerank):\s*$", stripped)
        if match_capability:
            flush()
            current = match_capability.group(1)
            current_indent = indent
            fields = {}
            continue
        if current is None:
            continue
        if indent <= current_indent:
            flush()
            continue
        field_match = re.match(r"^([A-Za-z0-9_]+):\s*(.*)$", stripped)
        if field_match and field_match.group(1) in ("model", "url"):
            fields[field_match.group(1)] = _parse_yaml_scalar(
                field_match.group(2)
            )
    flush()
    return result


def _model_configmap_names_for_component(
    component: str,
    release: str,
    release_values: Dict[str, Any],
    installer: str,
) -> List[str]:
    names: List[str] = []
    block = release_values.get(component)
    if isinstance(block, dict):
        configured = block.get("modelsConfigMap")
        if isinstance(configured, str) and configured.strip():
            names.append(configured.strip())
    suffix = "rc-models" if component == "registry" else "oc-models"
    defaults = [f"{release}-{suffix}"]
    if installer == "offline":
        defaults.append(
            "registry-center-models" if component == "registry"
            else "orchestration-center-models"
        )
    for default in defaults:
        if default not in names:
            names.append(default)
    return names


def _models_from_configmap(
    component: str,
    namespace: str,
    release: str,
    release_values: Dict[str, Any],
    cache: Dict[str, Dict[str, Any]],
    installer: str,
) -> Dict[str, Any]:
    for name in _model_configmap_names_for_component(
        component, release, release_values, installer
    ):
        if name not in cache:
            document = _kubectl_get_optional_json("configmap", namespace, name)
            data = document.get("data") if isinstance(document, dict) else None
            models_yaml = data.get("models.yaml") if isinstance(data, dict) else None
            cache[name] = _parse_models_text(models_yaml)
        parsed = cache[name]
        if parsed:
            return parsed
    return {}


def _build_legacy_llm_plans(
    namespace: str,
    release: str,
    installer: str,
    entries: List[Dict[str, Any]],
    release_values: Dict[str, Any],
    *,
    allow_missing_legacy_keys: bool = False,
) -> Dict[str, ComponentPlan]:
    legacy_keys = _collect_legacy_keys(
        namespace, release, installer, entries
    )
    values_models = {
        component: _model_from_values(release_values, component)
        for component in COMPONENTS
    }
    configmap_cache: Dict[str, Dict[str, Any]] = {}
    configmap_models = {
        component: _models_from_configmap(
            component, namespace, release, release_values,
            configmap_cache, installer,
        )
        for component in COMPONENTS
    }
    config: Dict[str, Any] = {}
    for component in COMPONENTS:
        component_keys = legacy_keys.get(component) or {}
        models = dict(values_models[component])
        for capability, pair in configmap_models[component].items():
            models.setdefault(capability, pair)
        component_config: Dict[str, Any] = {}
        for capability in CAPABILITIES:
            pair = models.get(capability)
            if capability not in component_keys:
                if pair is not None and not allow_missing_legacy_keys:
                    raise ContractError(
                        f"legacy {component} {capability} model/url was found "
                        "but its legacy API key is missing; run configure/now "
                        "instead of migrating with keep"
                    )
                continue
            if pair is None:
                raise ContractError(
                    f"legacy {component} {capability} API key was found but its "
                    "model/url could not be determined from the Helm release values "
                    "or models ConfigMap; run configure/now instead of migrating "
                    "with keep"
                )
            component_config[capability] = {
                "model": pair[0],
                "url": pair[1],
                "api_key": component_keys[capability],
            }
        if component == "orchestration":
            a2at_values = models.get("a2at")
            if "a2at" in component_keys:
                if a2at_values is None:
                    raise ContractError(
                        "legacy orchestration a2at API key was found but its "
                        "model/base URL could not be determined from the Helm "
                        "release values; run configure/now instead of migrating "
                        "with keep"
                    )
                a2at_config = {
                    "model": a2at_values[0],
                    "base_url": a2at_values[1],
                    "api_key": component_keys["a2at"],
                }
                if a2at_values[2]:
                    a2at_config["provider"] = a2at_values[2]
                component_config["a2at"] = a2at_config
            elif a2at_values is not None and not allow_missing_legacy_keys:
                raise ContractError(
                    "legacy orchestration a2at model/base URL was found but its "
                    "legacy API key is missing; run configure/now instead of "
                    "migrating with keep"
                )
        if component_config:
            config[component] = component_config
    if not config:
        return {}
    return plan_components(release, list(config), config)


def _validate_secret_document(document: Any, namespace: str) -> None:
    if not isinstance(document, dict):
        raise ContractError("secret document must be a mapping")
    if document.get("kind") != "Secret":
        raise ContractError("secret document kind must be Secret")
    metadata = document.get("metadata")
    if not isinstance(metadata, dict):
        raise ContractError("secret document must include metadata")
    name = metadata.get("name")
    if not isinstance(name, str) or not name.strip():
        raise ContractError("secret document must include metadata.name")
    if metadata.get("namespace") != namespace:
        raise ContractError(
            f"secret document namespace must match {namespace!r}"
        )
    owner = classify_owner(metadata)
    if owner.kind != "current" or owner.installer not in INSTALLERS:
        raise ContractError("secret document must include unified ownership metadata")


def _validate_legacy_ownership(
    entry: Dict[str, Any], namespace: str, installer: str
) -> None:
    metadata = _metadata(entry["document"])
    labels = metadata.get("labels")
    labels = labels if isinstance(labels, dict) else {}
    managed_by = labels.get(MANAGED_BY_LABEL)
    if managed_by is not None and managed_by != MANAGED_BY_VALUE:
        raise OwnershipConflictError(
            f"{entry['kind']}/{entry['name']} in namespace {namespace} has a "
            f"conflicting {MANAGED_BY_LABEL} label"
        )
    owner = classify_owner(metadata)
    if owner.kind == "current" and owner.installer in INSTALLERS and owner.installer != installer:
        raise OwnershipConflictError(
            f"{entry['kind']}/{entry['name']} in namespace {namespace} belongs "
            f"to installer {owner.installer!r}, expected {installer!r}"
        )


def _legacy_adoption_patch(entry: Dict[str, Any], installer: str) -> Dict[str, Any]:
    metadata = _metadata(entry["document"])
    existing_labels = entry.get("prior_labels")
    if not isinstance(existing_labels, dict):
        existing_labels = metadata.get("labels")
    existing_labels = existing_labels if isinstance(existing_labels, dict) else {}
    existing_annotations = entry.get("prior_annotations")
    if not isinstance(existing_annotations, dict):
        existing_annotations = metadata.get("annotations")
    existing_annotations = (
        existing_annotations if isinstance(existing_annotations, dict) else {}
    )
    labels_patch: Dict[str, Any] = {}
    annotations_patch: Dict[str, Any] = {}
    for legacy_label in LEGACY_LABELS:
        if legacy_label in existing_labels:
            labels_patch[legacy_label] = None
        if legacy_label in existing_annotations:
            annotations_patch[legacy_label] = None
    labels_patch[MANAGED_BY_LABEL] = MANAGED_BY_VALUE
    annotations_patch[INSTALLER_ANNOTATION] = installer
    if entry["action"] == "deprecate":
        annotations_patch[LIFECYCLE_ANNOTATION] = DEPRECATED
    return {
        "metadata": {
            "labels": labels_patch,
            "annotations": annotations_patch,
        }
    }


def _patch_legacy_metadata(
    entry: Dict[str, Any],
    namespace: str,
    installer: str,
) -> Dict[str, Any]:
    patch = _legacy_adoption_patch(entry, installer)
    result = _kubectl_json(
        [
            "patch", entry["kind"], entry["name"], "-n", namespace,
            "--type", "merge", "-p", json.dumps(patch),
        ]
    )
    if result.returncode != 0:
        raise ContractError(
            f"kubectl patch {entry['kind']}/{entry['name']} failed in "
            f"namespace {namespace} (exit {result.returncode})"
        )
    return patch


def _restore_legacy_metadata(
    entry: Dict[str, Any],
    applied_patch: Dict[str, Any],
    namespace: str,
) -> None:
    metadata = _metadata(entry["document"])
    prior_labels = entry.get("prior_labels")
    if not isinstance(prior_labels, dict):
        prior_labels = metadata.get("labels")
    prior_labels = prior_labels if isinstance(prior_labels, dict) else {}
    prior_annotations = entry.get("prior_annotations")
    if not isinstance(prior_annotations, dict):
        prior_annotations = metadata.get("annotations")
    prior_annotations = (
        prior_annotations if isinstance(prior_annotations, dict) else {}
    )
    patch_metadata = applied_patch.get("metadata", {})
    labels_patch = {
        key: prior_labels.get(key)
        for key in patch_metadata.get("labels", {})
    }
    annotations_patch = {
        key: prior_annotations.get(key)
        for key in patch_metadata.get("annotations", {})
    }
    restore_patch = {
        "metadata": {
            "labels": labels_patch,
            "annotations": annotations_patch,
        }
    }
    result = _kubectl_json(
        [
            "patch", entry["kind"], entry["name"], "-n", namespace,
            "--type", "merge", "-p", json.dumps(restore_patch),
        ]
    )
    if result.returncode != 0:
        raise ContractError(
            f"kubectl restore metadata {entry['kind']}/{entry['name']} failed "
            f"in namespace {namespace} (exit {result.returncode})"
        )


def migrate_legacy_apply(
    release: str,
    namespace: str,
    installer: str,
    handoff_path: Union[str, os.PathLike],
    *,
    helm_bin: str = "helm",
    release_values: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    validate_release(release)
    _validate_namespace(namespace)
    validate_installer(installer)
    if handoff_path is None:
        raise ContractError("--handoff path is required")
    if os.path.isdir(os.fspath(handoff_path)):
        raise ContractError(
            f"handoff path is a directory: {os.fspath(handoff_path)}"
        )
    if release_values is None:
        release_values = _get_release_values(namespace, release, helm_bin)
    if not isinstance(release_values, dict):
        raise ContractError("release values must be a mapping")
    entries = _legacy_resources(
        namespace, release, release_values, installer
    )
    plan = _plan_from_entries(namespace, release, installer, entries)

    # Prevalidate every ownership patch before any cluster mutation.
    for entry in entries:
        _validate_legacy_ownership(entry, namespace, installer)

    handoff_text = os.fspath(handoff_path)
    try:
        os.lstat(handoff_text)
        handoff_exists = True
    except FileNotFoundError:
        handoff_exists = False
    except OSError as exc:
        raise ContractError(f"handoff path is not accessible: {handoff_text}") from exc
    existing_handoff = None
    if handoff_exists:
        existing_handoff = load_handoff(
            handoff_text,
            installer=installer,
            release=release,
            namespace=namespace,
        )
    existing_handoff_meaningful = bool(
        existing_handoff is not None
        and (
            existing_handoff.get("components")
            or existing_handoff.get("adopted_resources")
            or existing_handoff.get("actions")
        )
    )
    plans = _build_legacy_llm_plans(
        namespace, release, installer, entries, release_values,
        allow_missing_legacy_keys=(
            existing_handoff_meaningful and not entries
        ),
    )
    planned_documents = []
    for component in COMPONENTS:
        component_plan = plans.get(component)
        if component_plan is None:
            continue
        if not component_plan.secret_values:
            continue
        document = secret_document(
            namespace,
            component_plan.secret_name,
            component_plan.secret_values,
            installer,
        )
        _validate_secret_document(document, namespace)
        if _get_json("secret", namespace, component_plan.secret_name) is not None:
            raise OwnershipConflictError(
                f"Secret {namespace}/{component_plan.secret_name} already exists; "
                "refusing to overwrite"
            )
        planned_documents.append((component, component_plan, document))

    components_output, create_items = _planned_component_outputs(plans)
    adopted_resources = [
        {"kind": entry["kind"], "name": entry["name"], "action": entry["action"]}
        for entry in entries
    ]
    actions = [
        f"create secret/{entry['secret']}"
        for entry in components_output.values()
    ]
    actions.extend(
        f"{item['action']} {item['kind']}/{item['name']}"
        for item in adopted_resources
    )
    handoff_data = {
        "namespace": namespace,
        "release": release,
        "installer": installer,
        "components": components_output,
        "adopted_resources": adopted_resources,
        "actions": actions,
    }
    preserve_existing = False
    if existing_handoff is not None:
        if existing_handoff_meaningful and not components_output and not entries:
            preserve_existing = True
    if not preserve_existing:
        validate_handoff(
            handoff_data,
            installer=installer,
            release=release,
            namespace=namespace,
        )
        _validate_handoff_write_target(handoff_path)

    created = []
    patched_metadata = []
    try:
        for component, component_plan, document in planned_documents:
            create_owned_secret(namespace, document)
            created.append((component, component_plan))
        for entry in entries:
            patch = _patch_legacy_metadata(entry, namespace, installer)
            patched_metadata.append((entry, patch))
        if not preserve_existing:
            write_handoff(handoff_path, handoff_data)
    except Exception as exc:
        rollback_failures = []
        for entry, patch in reversed(patched_metadata):
            try:
                _restore_legacy_metadata(entry, patch, namespace)
            except Exception as rollback_exc:
                rollback_failures.append(
                    _rollback_failure_summary(
                        "restore metadata", entry["kind"], namespace,
                        entry["name"], rollback_exc,
                    )
                )
        for _component, component_plan in reversed(created):
            try:
                delete_owned_resource(
                    "secret", namespace, component_plan.secret_name,
                    installer=installer,
                )
            except Exception as rollback_exc:
                rollback_failures.append(
                    _rollback_failure_summary(
                        "delete secret", "secret", namespace,
                        component_plan.secret_name, rollback_exc,
                    )
                )
        if rollback_failures:
            message = (
                f"legacy migration failed: {_sanitized_exception_text(exc)}; "
                f"rollback failed: {'; '.join(rollback_failures)}"
            )
            if isinstance(exc, ContractError):
                raise type(exc)(message) from exc
            raise ContractError(message) from exc
        raise

    result = dict(plan)
    result.update({
        "components": components_output,
        "items": list(plan.get("items", [])) + list(create_items),
        "created_secrets": [
            component_plan.secret_name
            for _component, component_plan in created
        ],
        "adopted_resources": adopted_resources,
        "actions": actions,
    })
    return result


def _add_cleanup_parser(
    subparsers: argparse._SubParsersAction, name: str
) -> argparse.ArgumentParser:
    parser = subparsers.add_parser(
        name,
        help="delete deprecated installer-owned Secrets/ConfigMaps",
        description=(
            "Delete deprecated installer-owned Secrets/ConfigMaps. "
            "--dry-run only prints the cleanup targets."
        ),
    )
    parser.add_argument("--namespace", required=True)
    parser.add_argument("--release", required=True)
    parser.add_argument("--installer", required=True, choices=list(INSTALLERS))
    parser.add_argument("--dry-run", action="store_true")
    return parser


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="llm_contract")
    subparsers = parser.add_subparsers(dest="command", required=True)

    retire = subparsers.add_parser("retire")
    retire.add_argument("--namespace", required=True)
    retire.add_argument("--release", required=True)
    retire.add_argument("--values", required=True)
    retire.add_argument("--installer", required=True)

    _add_cleanup_parser(subparsers, "cleanup")
    _add_cleanup_parser(subparsers, "cleanup-legacy")

    migrate = subparsers.add_parser("migrate-legacy")
    migrate.add_argument("--namespace", required=True)
    migrate.add_argument("--release", required=True)
    migrate.add_argument("--installer", required=True, choices=list(INSTALLERS))
    migrate.add_argument("--handoff", type=Path)
    migrate.add_argument("--dry-run", action="store_true")
    migrate.add_argument("--helm-bin", default="helm")
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = _build_parser().parse_args(argv)
    try:
        validate_release(args.release)
        validate_installer(args.installer)
        if args.command == "retire":
            try:
                with open(args.values, "r", encoding="utf-8") as handle:
                    values = json.load(handle)
            except json.JSONDecodeError as exc:
                raise ContractError(f"invalid values JSON: {args.values}") from exc
            retire_values_resources(
                args.namespace, args.release, values, args.installer
            )
            return 0
        if args.command in ("cleanup", "cleanup-legacy"):
            targets, skipped = list_cleanup_targets(
                args.namespace, args.release, args.installer
            )
            for kind, name in skipped:
                print(
                    f"warning: skip {args.namespace}/{kind}/{name}: "
                    f"not attributable to release {args.release}; "
                    "clean up manually if intended",
                    file=sys.stderr,
                )
            for kind, name in targets:
                print(f"cleanup {args.namespace}/{kind}/{name}")
                if not args.dry_run:
                    delete_owned_resource(
                        kind, args.namespace, name,
                        installer=args.installer,
                        require_deprecated=True,
                    )
            return 0
        if args.command == "migrate-legacy":
            if args.dry_run:
                plan = migrate_legacy_plan(
                    args.release, args.namespace, args.installer,
                    helm_bin=args.helm_bin,
                )
                print(json.dumps(plan, indent=2, sort_keys=True))
                return 0
            if args.handoff is None:
                raise ContractError(
                    "--handoff PATH is required unless --dry-run is set"
                )
            result = migrate_legacy_apply(
                args.release, args.namespace, args.installer, args.handoff,
                helm_bin=args.helm_bin,
            )
            for action in result.get("actions", []):
                print(action)
            return 0
        raise ContractError(f"unknown command: {args.command}")
    except (ContractError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
