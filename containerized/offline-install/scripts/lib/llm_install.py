#!/usr/bin/env python3
# Copyright (c) 2026 Huawei Technologies Co., Ltd.
# All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Offline installer LLM contract integration helper (stdlib only).

The offline installer keeps non-LLM values generation in Bash. This helper
owns every LLM-specific step: building the canonical component values through
the shared ``llm_contract`` module, sanitizing kept Helm values in memory,
validating the Helm render, preflighting ownership, writing the final JSON
values file and creating revisioned LLM Secrets over kubectl stdin.

API keys are read from the process environment and never appear in argv,
logs, values files or temporary files.
"""
import argparse
import copy
import importlib.util
import json
import os
from pathlib import Path
import re
import sys
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

INSTALLER = "offline"
RELEASE = "openan"
COMPONENTS = ("registry", "orchestration")
CAPABILITIES = ("chat", "embed", "rerank")
LLM_CAPABILITY_FIELDS = ("provider", "model", "url", "existingSecret", "existingSecretKey")
A2AT_LLM_FIELDS = ("provider", "model", "baseUrl", "existingSecret", "existingSecretKey")
LLM_MODES = ("", "configure", "keep", "clear")
MODEL_ENV_FIELDS = (
    "REGISTRY_CHAT_MODEL",
    "REGISTRY_EMBED_MODEL",
    "REGISTRY_RERANK_MODEL",
    "ORCH_CHAT_MODEL",
    "ORCH_EMBED_MODEL",
    "ORCH_RERANK_MODEL",
    "ORCH_A2AT_MODEL",
)
CAPABILITY_ENV = {
    "registry": "REGISTRY",
    "orchestration": "ORCH",
}
CHART_MANAGED_CONFIGMAPS = {
    "registry": ("registry-center-config", "registry-center-models"),
    "orchestration": ("orchestration-center-config", "orchestration-center-models"),
}
FRONTEND_NGINX_CONFIGMAP = "openan-frontend-nginx-config"
MIGRATE_GUIDANCE = (
    "Run the one-time legacy migration (review first with --dry-run): "
    "KUBECTL_BIN=<kubectl> python3 <bundle>/scripts/lib/llm_contract.py "
    "migrate-legacy --namespace <namespace> --release <release> "
    "--installer offline --helm-bin <helm> --dry-run, then repeat with "
    "--handoff <path> (source tree: KUBECTL_BIN=<kubectl> python3 "
    "containerized/common/llm_contract.py migrate-legacy --namespace <namespace> "
    "--release <release> --installer offline --helm-bin <helm> --dry-run, then "
    "--handoff <path>). Required flags: --namespace, --release, "
    "--installer online|offline, --dry-run, and --handoff <path>. "
    "After migrate-legacy --handoff <path>, set LLM_HANDOFF_FILE=<path> for "
    "the offline installer rerun (or pass --llm-handoff <path> to the online "
    "installer rerun) and choose keep mode; alternatively choose "
    "LLM_MODE=configure/clear and re-run"
)

_contract_module = None


def load_contract(module_path: Optional[str] = None):
    """Load the shared llm_contract module from the bundle or source tree."""
    if module_path:
        candidates = [Path(module_path)]
    else:
        here = Path(__file__).resolve().parent
        candidates = [
            here / "llm_contract.py",
            here.parents[2] / "common" / "llm_contract.py",
        ]
        env_path = os.environ.get("OPENAN_LLM_CONTRACT")
        if env_path:
            candidates.insert(0, Path(env_path))
    for candidate in candidates:
        if candidate.is_file():
            spec = importlib.util.spec_from_file_location(
                "openan_offline_llm_contract", candidate
            )
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            return module
    searched = ", ".join(str(candidate) for candidate in candidates)
    raise RuntimeError(
        "Shared LLM contract module not found (searched: %s). "
        "The offline bundle must contain scripts/lib/llm_contract.py." % searched
    )


def get_contract(module_path: Optional[str] = None):
    global _contract_module
    if module_path is not None:
        return load_contract(module_path)
    if _contract_module is None:
        _contract_module = load_contract()
    return _contract_module


def set_contract(module):
    """Test/embedding hook: inject an already loaded llm_contract module."""
    global _contract_module
    _contract_module = module


def build_llm_config(env: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
    """Build the in-memory LLM config mapping from installer environment."""
    env = os.environ if env is None else env
    config: Dict[str, Any] = {}
    for component in COMPONENTS:
        prefix = CAPABILITY_ENV[component]
        component_config: Dict[str, Any] = {}
        for capability in CAPABILITIES:
            suffix = capability.upper()
            model = env.get(f"{prefix}_{suffix}_MODEL", "")
            url = env.get(f"{prefix}_{suffix}_URL", "")
            api_key = env.get(f"{prefix}_{suffix}_APIKEY", "")
            if model or url or api_key:
                component_config[capability] = {
                    "model": model,
                    "url": url,
                    "api_key": api_key,
                }
        if component == "orchestration":
            model = env.get("ORCH_A2AT_MODEL", "")
            base_url = env.get("ORCH_A2AT_BASE_URL", "")
            api_key = env.get("ORCH_A2AT_APIKEY", "")
            if model or base_url or api_key:
                component_config["a2at"] = {
                    "model": model,
                    "base_url": base_url,
                    "api_key": api_key,
                }
        config[component] = component_config
    return config


def has_llm_model_fields(env: Optional[Dict[str, str]] = None) -> bool:
    env = os.environ if env is None else env
    return any(bool(env.get(name, "")) for name in MODEL_ENV_FIELDS)


def resolve_mode(
    requested: str,
    existing_release: bool,
    env: Optional[Dict[str, str]] = None,
) -> str:
    """Resolve the effective LLM mode including legacy LLM_MODE omission."""
    requested = (requested or "").strip().lower()
    if requested not in LLM_MODES:
        raise ValueError(
            "LLM_MODE must be one of configure|keep|clear (or empty for auto)"
        )
    if requested:
        mode = requested
    elif has_llm_model_fields(env):
        mode = "configure"
    elif existing_release:
        mode = "keep"
    else:
        mode = "clear"
    if mode == "keep" and not existing_release:
        raise ValueError(
            "LLM_MODE=keep requires an existing Helm release; "
            "choose LLM_MODE=configure or LLM_MODE=clear for a fresh install"
        )
    return mode


def _legacy_llm_error(component: str) -> ValueError:
    return ValueError(
        f"Previous values for {component} do not contain the canonical LLM fields. "
        f"{MIGRATE_GUIDANCE}."
    )


def _reject_unknown_fields(mapping: Dict[str, Any], allowed: Sequence[str], context: str) -> None:
    unknown = sorted(set(mapping) - set(allowed))
    if unknown:
        raise ValueError(
            f"Previous values for {context} contain unsupported fields "
            f"({', '.join(unknown)}); inline secret material is not allowed in keep mode. "
            "Store API keys in revisioned Kubernetes Secrets or choose configure/clear."
        )


def _reject_inline_api_key(mapping: Dict[str, Any], context: str) -> None:
    if not isinstance(mapping, dict):
        return
    value = mapping.get("apiKey")
    if value is None or (isinstance(value, str) and not value.strip()):
        return
    raise ValueError(
        f"Previous values for {context} contain unsupported fields (apiKey): "
        "non-empty inline apiKey is not allowed in keep mode; store API keys in "
        "revisioned Kubernetes Secrets or choose configure/clear."
    )


def _drop_empty_api_key(mapping: Dict[str, Any]) -> Dict[str, Any]:
    if not isinstance(mapping, dict) or "apiKey" not in mapping:
        return mapping
    value = mapping.get("apiKey")
    if value is None or (isinstance(value, str) and not value.strip()):
        return {key: item for key, item in mapping.items() if key != "apiKey"}
    return mapping


def _validate_string_fields(
    mapping: Dict[str, Any],
    fields: Sequence[str],
    context: str,
    component: str,
) -> Dict[str, str]:
    if any(key not in mapping for key in fields):
        raise _legacy_llm_error(component)
    result = {}
    for key in fields:
        value = mapping.get(key)
        if not isinstance(value, str):
            raise ValueError(f"Previous values for {context}.{key} must be a string")
        result[key] = value
    return result


def sanitize_previous_values(values: Any) -> Dict[str, Any]:
    """Validate and project previous Helm values to the non-secret LLM whitelist.

    Unknown fields and inline secret material (for example ``apiKey``) are
    rejected rather than copied. Only canonical model/URL/Secret references,
    revisions and A2AT fields survive.
    """
    contract = get_contract()
    if values is None:
        raise ValueError(
            "Choice 'keep' requires previous Helm values; "
            "choose configure or clear instead"
        )
    if not isinstance(values, dict):
        raise ValueError("Previous values must be a JSON object")
    safe: Dict[str, Any] = {}
    for component in COMPONENTS:
        block = values.get(component)
        if not isinstance(block, dict):
            raise _legacy_llm_error(component)
        llm = block.get("llm")
        if not isinstance(llm, dict):
            raise _legacy_llm_error(component)
        _reject_unknown_fields(llm, CAPABILITIES, f"{component}.llm")
        canonical_llm = {}
        for capability in CAPABILITIES:
            capability_config = llm.get(capability)
            if capability_config is None:
                raise _legacy_llm_error(component)
            if not isinstance(capability_config, dict):
                raise ValueError(
                    f"Previous values for {component}.llm.{capability} must be a mapping"
                )
            context = f"{component}.llm.{capability}"
            _reject_inline_api_key(capability_config, context)
            capability_config = _drop_empty_api_key(capability_config)
            _reject_unknown_fields(
                capability_config,
                LLM_CAPABILITY_FIELDS,
                context,
            )
            canonical_llm[capability] = _validate_string_fields(
                capability_config,
                LLM_CAPABILITY_FIELDS,
                context,
                component,
            )
        if "llmRevision" not in block:
            raise _legacy_llm_error(component)
        revision = block.get("llmRevision")
        if not isinstance(revision, str):
            raise ValueError(f"Previous values for {component}.llmRevision must be a string")
        preserved_component: Dict[str, Any] = {
            "llm": canonical_llm,
            "llmRevision": revision,
        }
        has_secret_ref = any(
            capability["existingSecret"] for capability in canonical_llm.values()
        )
        if component == "orchestration":
            a2at = block.get("a2atLlm")
            if a2at is None:
                raise _legacy_llm_error(component)
            if not isinstance(a2at, dict):
                raise ValueError("Previous values for orchestration.a2atLlm must be a mapping")
            context = "orchestration.a2atLlm"
            _reject_inline_api_key(a2at, context)
            a2at = _drop_empty_api_key(a2at)
            _reject_unknown_fields(a2at, A2AT_LLM_FIELDS, context)
            canonical_a2at = _validate_string_fields(
                a2at,
                A2AT_LLM_FIELDS,
                context,
                component,
            )
            preserved_component["a2atLlm"] = canonical_a2at
            has_secret_ref = has_secret_ref or bool(canonical_a2at["existingSecret"])
        if revision == "":
            if has_secret_ref:
                raise ValueError(
                    f"Previous values for {component} have an empty llmRevision but "
                    "reference LLM Secrets"
                )
        elif not contract.REVISION_RE.fullmatch(revision):
            raise ValueError(
                f"Previous values for {component}.llmRevision are invalid; "
                "expected the canonical rev-<16 hex> format"
            )
        safe[component] = preserved_component
    return safe


def _kept_secret_refs(preserved: Dict[str, Any]) -> List[str]:
    return sorted({
        ref["name"] for ref in _kept_secret_key_refs(preserved)
    })


def _kept_secret_key_refs(preserved: Dict[str, Any]) -> List[Dict[str, str]]:
    refs: List[Dict[str, str]] = []
    seen = set()
    for component in COMPONENTS:
        block = preserved.get(component, {})
        llm = block.get("llm", {})
        pairs = [
            (f"{component}.llm.{capability}", llm.get(capability, {}))
            for capability in CAPABILITIES
        ]
        if component == "orchestration":
            pairs.append(("orchestration.a2atLlm", block.get("a2atLlm", {})))
        for context, cfg in pairs:
            name = cfg.get("existingSecret")
            key = cfg.get("existingSecretKey")
            if name and not key:
                raise ValueError(
                    f"Previous values for {context} require existingSecretKey "
                    "when existingSecret is set"
                )
            if not name:
                continue
            signature = (name, key)
            if signature in seen:
                continue
            seen.add(signature)
            refs.append({"name": name, "key": key, "context": context})
    return sorted(refs, key=lambda ref: (ref["name"], ref["key"]))


def _secret_env_spec(contract, component: str, env_config: Dict[str, Any]) -> Dict[str, str]:
    prefix = CAPABILITY_ENV[component]
    spec: Dict[str, str] = {}
    for capability in CAPABILITIES:
        if capability in env_config:
            key = contract.secret_key(component, capability)
            spec[key] = f"{prefix}_{capability.upper()}_APIKEY"
    if component == "orchestration" and "a2at" in env_config:
        spec[contract.A2AT_SECRET_KEY] = "ORCH_A2AT_APIKEY"
    return spec


def parse_simple_yaml(text: str) -> Dict[str, Any]:
    """Parse the restricted indentation-only YAML emitted by install.sh."""
    root: Dict[str, Any] = {}
    stack: List[Tuple[int, Dict[str, Any]]] = [(-1, root)]
    for raw_line in text.splitlines():
        line = raw_line.rstrip("\r\n")
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        indent = len(line) - len(line.lstrip(" "))
        if "\t" in line[:indent]:
            raise ValueError("tab indentation is not supported in base values")
        content = line.strip()
        match = re.match(r"^([A-Za-z0-9_.-]+):(?:\s+(.*))?$", content)
        if not match:
            raise ValueError(f"unsupported base values line: {content!r}")
        key = match.group(1)
        raw_value = match.group(2)
        while stack and indent <= stack[-1][0]:
            stack.pop()
        if not stack:
            raise ValueError(f"invalid indentation in base values near: {content!r}")
        parent = stack[-1][1]
        if raw_value is None or raw_value == "":
            child: Dict[str, Any] = {}
            parent[key] = child
            stack.append((indent, child))
        else:
            parent[key] = _parse_scalar(raw_value)
    return root


def _parse_scalar(raw: str) -> Any:
    value = raw.strip()
    if value.startswith('"') and value.endswith('"') and len(value) >= 2:
        try:
            return json.loads(value)
        except json.JSONDecodeError:
            return value[1:-1]
    if value.startswith("'") and value.endswith("'") and len(value) >= 2:
        return value[1:-1].replace("''", "'")
    if value == "true":
        return True
    if value == "false":
        return False
    if value in ("null", "~"):
        return None
    if re.fullmatch(r"-?[0-9]+", value):
        return int(value)
    return value


def _chart_managed_secrets_from_base(base: Dict[str, Any]) -> List[str]:
    names: List[str] = []
    registry = base.get("registry") if isinstance(base.get("registry"), dict) else {}
    orchestration = (
        base.get("orchestration")
        if isinstance(base.get("orchestration"), dict) else {}
    )
    https = base.get("https") if isinstance(base.get("https"), dict) else {}
    if registry.get("enabled", True) is not False:
        names.append("registry-center-secret")
        signing = registry.get("signing") if isinstance(registry.get("signing"), dict) else {}
        if signing.get("mode", "auto") == "auto":
            names.append("registry-center-signing")
        tls = registry.get("tls") if isinstance(registry.get("tls"), dict) else {}
        if https.get("enabled") and tls.get("mode", "auto") == "auto":
            names.append("registry-center-tls")
    if orchestration.get("enabled", True) is not False:
        names.append("orchestration-center-secret")
        admin = (
            orchestration.get("admin")
            if isinstance(orchestration.get("admin"), dict) else {}
        )
        if admin.get("initialPassword") and not admin.get("existingSecret"):
            names.append("orchestration-center-admin")
        tls = (
            orchestration.get("tls")
            if isinstance(orchestration.get("tls"), dict) else {}
        )
        if https.get("enabled") and tls.get("mode", "auto") == "auto":
            names.append("orchestration-center-tls")
    return names


def prepare_values(
    base_values_text: str,
    mode: str,
    previous_values: Any,
    env: Optional[Dict[str, str]] = None,
    release: str = RELEASE,
    namespace: str = "openan",
    installer: str = INSTALLER,
    llm_handoff: Any = None,
) -> Tuple[str, Dict[str, Any]]:
    """Build the canonical full values JSON and non-secret apply state."""
    contract = get_contract()
    env = os.environ if env is None else env
    contract.validate_installer(installer)
    if mode not in ("configure", "keep", "clear"):
        raise ValueError(f"unsupported LLM mode: {mode!r}")
    base = parse_simple_yaml(base_values_text)
    if not isinstance(base.get("registry"), dict):
        base["registry"] = {}
    if not isinstance(base.get("orchestration"), dict):
        base["orchestration"] = {}
    state: Dict[str, Any] = {
        "mode": mode,
        "installer": installer,
        "release": release,
        "namespace": namespace,
        "component_secrets": {},
        "kept_secret_refs": [],
        "kept_secret_key_refs": [],
        "chart_managed_secrets": [],
    }
    state["chart_managed_secrets"] = _chart_managed_secrets_from_base(base)
    frontend = base.get("frontend")
    if isinstance(frontend, dict):
        state["frontend_enabled"] = bool(frontend.get("enabled", True))
        state["frontend_type"] = str(frontend.get("type", ""))
    else:
        state["frontend_enabled"] = True
        state["frontend_type"] = ""
    if mode == "configure":
        llm_config = build_llm_config(env)
        plans = contract.plan_components(release, COMPONENTS, llm_config)
        for component in COMPONENTS:
            plan = plans[component]
            base[component].update(copy.deepcopy(plan.values))
            if plan.secret_name and plan.secret_values:
                state["component_secrets"][component] = {
                    "name": plan.secret_name,
                    "keys": _secret_env_spec(
                        contract, component, llm_config.get(component, {})
                    ),
                }
    elif mode == "keep":
        if llm_handoff is None:
            env_handoff = env.get("LLM_HANDOFF_FILE", "")
            if isinstance(env_handoff, str) and env_handoff.strip():
                llm_handoff = env_handoff.strip()
        preserved = None
        if previous_values is not None:
            try:
                preserved = sanitize_previous_values(previous_values)
            except ValueError:
                if llm_handoff is None:
                    raise
                preserved = None
        if preserved is not None:
            if llm_handoff is not None:
                state["handoff_ignored"] = True
        elif llm_handoff is not None:
            if isinstance(llm_handoff, dict):
                normalized = contract.validate_handoff(
                    llm_handoff, installer=installer,
                    release=release, namespace=namespace,
                )
            else:
                normalized = contract.load_handoff(
                    llm_handoff, installer=installer,
                    release=release, namespace=namespace,
                )
            fragments = contract.handoff_values(normalized, validated=True)
            previous = {}
            missing = []
            for component in COMPONENTS:
                fragment = fragments.get(component)
                if fragment is None:
                    missing.append(component)
                else:
                    previous[component] = copy.deepcopy(fragment)
            if missing:
                placeholders = contract.placeholder_plan_components(missing)
                for component in missing:
                    previous[component] = copy.deepcopy(placeholders[component].values)
            preserved = sanitize_previous_values(previous)
        else:
            preserved = sanitize_previous_values(previous_values)
        for component in COMPONENTS:
            fragment = {
                "llm": copy.deepcopy(preserved[component]["llm"]),
                "llmRevision": preserved[component]["llmRevision"],
            }
            if component == "orchestration":
                fragment["a2atLlm"] = copy.deepcopy(
                    preserved[component]["a2atLlm"]
                )
            base[component].update(fragment)
        key_refs = _kept_secret_key_refs(preserved)
        state["kept_secret_key_refs"] = key_refs
        state["kept_secret_refs"] = sorted({ref["name"] for ref in key_refs})
    else:
        plans = contract.placeholder_plan_components(COMPONENTS)
        for component in COMPONENTS:
            base[component].update(copy.deepcopy(plans[component].values))
    values_text = contract.serialize_values(base)
    return values_text, state


def _migrate_conflict(contract, exc: Exception, kind: str, namespace: str, name: str, installer: str) -> Exception:
    detail = ""
    try:
        found = contract.classify_resource(kind, namespace, name)
    except Exception:
        found = None
    if found is not None:
        _, owner = found
        detail = f" Existing owner: {owner.kind}/{owner.installer or 'unknown'}."
    return contract.OwnershipConflictError(
        f"{exc}.{detail} {MIGRATE_GUIDANCE}."
    )


def chart_managed_secrets(state: Dict[str, Any]) -> List[str]:
    return list(state.get("chart_managed_secrets") or [])


def chart_managed_configmaps(state: Dict[str, Any]) -> List[str]:
    names = [
        name
        for component in COMPONENTS
        for name in CHART_MANAGED_CONFIGMAPS[component]
    ]
    if (
        state.get("frontend_enabled", True)
        and state.get("frontend_type", "") == "workflow-designer"
    ):
        names.append(FRONTEND_NGINX_CONFIGMAP)
    return names


def preflight_resources(
    namespace: str,
    release: str,
    state: Dict[str, Any],
    ordinary_secrets: Sequence[str] = (),
    chart_configmaps: Optional[Sequence[str]] = None,
) -> None:
    contract = get_contract()
    installer = state.get("installer", INSTALLER)
    contract.validate_installer(installer)
    if chart_configmaps is None:
        chart_configmaps = chart_managed_configmaps(state)
    for name in chart_configmaps:
        try:
            contract.preflight_chart_configmap(namespace, release, name)
        except contract.OwnershipConflictError as exc:
            raise _migrate_conflict(
                contract, exc, "configmap", namespace, name, installer
            ) from exc
    for name in chart_managed_secrets(state):
        try:
            contract.preflight_chart_secret(namespace, release, name)
        except contract.OwnershipConflictError as exc:
            raise _migrate_conflict(
                contract, exc, "secret", namespace, name, installer
            ) from exc
    for component, spec in sorted(state.get("component_secrets", {}).items()):
        name = spec.get("name")
        if not name:
            continue
        found = contract.classify_resource("secret", namespace, name)
        if found is not None:
            _, owner = found
            raise contract.OwnershipConflictError(
                f"LLM Secret {namespace}/{name} already exists "
                f"(owner: {owner.kind}/{owner.installer or 'unknown'}); refusing to overwrite"
            )
    kept_details = state.get("kept_secret_key_refs") or []
    kept_names = {ref.get("name") for ref in kept_details if isinstance(ref, dict)}
    kept_names.update(state.get("kept_secret_refs", []))
    documents_by_name = {}
    for name in sorted(name for name in kept_names if name):
        found = contract.classify_resource("secret", namespace, name)
        if found is None:
            raise ValueError(
                f"Previous LLM configuration references missing Secret "
                f"{namespace}/{name}; {MIGRATE_GUIDANCE}."
            )
        document, owner = found
        if owner.kind != "current" or owner.installer != installer:
            raise _migrate_conflict(
                contract,
                contract.OwnershipConflictError(
                    f"Secret {namespace}/{name} referenced by previous LLM values "
                    f"is not owned by installer {installer!r}"
                ),
                "secret",
                namespace,
                name,
                installer,
            )
        metadata = document.get("metadata") if isinstance(document, dict) else None
        annotations = metadata.get("annotations") if isinstance(metadata, dict) else None
        if (
            isinstance(annotations, dict)
            and annotations.get(contract.LIFECYCLE_ANNOTATION) == contract.DEPRECATED
        ):
            raise contract.OwnershipConflictError(
                f"Secret {namespace}/{name} referenced by previous LLM configuration is deprecated"
            )
        documents_by_name[name] = document
    for ref in kept_details:
        if not isinstance(ref, dict):
            continue
        name = ref.get("name")
        key = ref.get("key")
        context = ref.get("context") or "previous LLM configuration"
        if not name or not key:
            raise ValueError(
                f"Previous LLM secret reference {context} requires "
                "existingSecret and existingSecretKey"
            )
        if not contract.secret_contains_key(documents_by_name.get(name), key):
            raise ValueError(
                f"Previous LLM secret reference {context} points to Secret "
                f"{namespace}/{name} missing key {key!r}"
            )
    for name in ordinary_secrets:
        try:
            contract.preflight_secret_absent_or_owned(namespace, name, installer)
        except contract.OwnershipConflictError as exc:
            raise _migrate_conflict(
                contract, exc, "secret", namespace, name, installer
            ) from exc


def _write_private(path: str, text: str) -> None:
    target = Path(path)
    parent = target.parent
    if not parent.is_dir():
        raise ValueError(f"Output parent directory does not exist: {parent}")
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
    fd = os.open(target, flags, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        try:
            os.chmod(target, 0o600)
        except OSError:
            pass
        handle.write(text)


def generate_values(
    base_values_path: str,
    output_path: str,
    state_path: str,
    namespace: str,
    chart_dir: str,
    helm_bin: str = "helm",
    mode: str = "",
    existing_release: bool = False,
    previous_values_text: Optional[str] = None,
    ordinary_secrets: Sequence[str] = (),
    release: str = RELEASE,
    installer: str = INSTALLER,
    env: Optional[Dict[str, str]] = None,
    llm_handoff: Any = None,
) -> Dict[str, Any]:
    """Generate canonical values behind real Helm and ownership preflight gates."""
    contract = get_contract()
    resolved_mode = resolve_mode(mode, existing_release, env)
    previous_values = None
    if previous_values_text is not None and previous_values_text.strip():
        try:
            previous_values = json.loads(previous_values_text)
        except json.JSONDecodeError as exc:
            raise ValueError("Previous Helm values are not valid JSON") from exc
    with open(base_values_path, "r", encoding="utf-8") as handle:
        base_text = handle.read()
    values_text, state = prepare_values(
        base_text,
        resolved_mode,
        previous_values,
        env=env,
        release=release,
        namespace=namespace,
        installer=installer,
        llm_handoff=llm_handoff,
    )
    state["mode"] = resolved_mode
    contract.validate_helm_render(
        chart_dir, release, namespace, values_text, helm_bin=helm_bin
    )
    preflight_resources(
        namespace,
        release,
        state,
        ordinary_secrets=ordinary_secrets,
    )
    _write_private(output_path, values_text)
    _write_private(state_path, contract.serialize_values(state))
    return state


def create_llm_secrets(
    state_path: str,
    namespace: str,
    env: Optional[Dict[str, str]] = None,
) -> None:
    contract = get_contract()
    env = os.environ if env is None else env
    with open(state_path, "r", encoding="utf-8") as handle:
        state = json.load(handle)
    installer = state.get("installer", INSTALLER)
    contract.validate_installer(installer)
    if installer != INSTALLER:
        raise ValueError(f"state installer must be {INSTALLER!r}")
    if state.get("namespace") not in (None, namespace):
        raise ValueError("state namespace does not match the target namespace")
    if state.get("mode") != "configure":
        return
    # Prevalidate every component document and key before creating any Secret:
    # a missing second-component key must not leave a partial first Secret.
    planned_documents = []
    for component in COMPONENTS:
        spec = state.get("component_secrets", {}).get(component)
        if not spec:
            continue
        name = spec.get("name")
        keys = spec.get("keys") or {}
        if not name:
            raise ValueError(f"missing LLM Secret name for {component}")
        values = {}
        for secret_key, env_name in keys.items():
            value = env.get(env_name, "")
            if not str(value).strip():
                raise ValueError(
                    f"missing API key for {component} capability ({env_name})"
                )
            values[secret_key] = str(value).strip()
        if not values:
            continue
        planned_documents.append(
            contract.secret_document(namespace, name, values, installer)
        )
    for document in planned_documents:
        contract.create_owned_secret(namespace, document)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="llm_install")
    subparsers = parser.add_subparsers(dest="command", required=True)

    generate = subparsers.add_parser("generate-values")
    generate.add_argument("--base-values", required=True)
    generate.add_argument("--output", required=True)
    generate.add_argument("--state", required=True)
    generate.add_argument("--namespace", required=True)
    generate.add_argument("--chart", required=True)
    generate.add_argument("--helm-bin", default="helm")
    generate.add_argument("--mode", default="")
    generate.add_argument("--existing-release", action="store_true")
    generate.add_argument("--previous-stdin", action="store_true")
    generate.add_argument("--ordinary-secret", action="append", default=[])
    generate.add_argument("--release", default=RELEASE)
    generate.add_argument("--installer", default=INSTALLER)
    generate.add_argument("--llm-handoff", default=None)

    create = subparsers.add_parser("create-secrets")
    create.add_argument("--state", required=True)
    create.add_argument("--namespace", required=True)

    sanitize = subparsers.add_parser("sanitize-previous-values")
    sanitize.add_argument("--installer", default=INSTALLER)

    subparsers.add_parser("check")
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    try:
        contract = get_contract()
    except Exception as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    try:
        if args.command == "generate-values":
            previous_text = None
            if args.previous_stdin:
                previous_text = sys.stdin.read()
            llm_handoff = args.llm_handoff or os.environ.get("LLM_HANDOFF_FILE") or None
            generate_values(
                args.base_values,
                args.output,
                args.state,
                args.namespace,
                args.chart,
                helm_bin=args.helm_bin,
                mode=args.mode,
                existing_release=args.existing_release,
                previous_values_text=previous_text,
                ordinary_secrets=args.ordinary_secret,
                release=args.release,
                installer=args.installer,
                llm_handoff=llm_handoff,
            )
            return 0
        if args.command == "create-secrets":
            create_llm_secrets(args.state, args.namespace)
            return 0
        if args.command == "sanitize-previous-values":
            try:
                raw = json.load(sys.stdin)
            except json.JSONDecodeError as exc:
                raise ValueError("Previous Helm values are not valid JSON") from exc
            safe = sanitize_previous_values(raw)
            json.dump(safe, sys.stdout, sort_keys=True, indent=2)
            sys.stdout.write("\n")
            return 0
        if args.command == "check":
            if not contract.REVISION_RE.fullmatch(contract.new_revision()):
                raise ValueError("shared contract revision format check failed")
            return 0
        raise ValueError(f"unknown command: {args.command}")
    except (contract.ContractError, ValueError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
