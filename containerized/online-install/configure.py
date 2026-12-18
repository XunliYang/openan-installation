#!/usr/bin/env python3
# Copyright (c) 2026 Huawei Technologies Co., Ltd.
# All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Guided evaluation configuration; secrets only in memory and kubectl stdin.

Interactive wizard: components -> image tags -> database -> LLM -> signing
-> secrets. The database is one open contract: an in-cluster backend (menu
from the chart's database.backends data) or an external SQL whose type
passes through to the services verbatim. Storage is automatic (the
cluster's default StorageClass, with a node-pinned local hostPath fallback
when none exists), as are auto signing, generated models.yaml, and the
empty catch-all Ingress host for direct LB-IP access.

Production profiles (HTTPS, host-based routing) use reviewed values (see
example.values.yaml) and existing Secrets instead. No defaults for
passwords, no credential arguments; operator-created Secrets are never
overwritten. LLM model configuration is rendered by the chart from canonical
values and API keys live in revisioned installer-owned Secrets.
"""
import argparse
import base64
import copy
import getpass
import hashlib
import hmac
import json
from pathlib import Path
import re
import secrets
import subprocess
import sys
import urllib.error
import urllib.request

COMMON_DIR = Path(__file__).resolve().parent.parent / "common"
if str(COMMON_DIR) not in sys.path:
    sys.path.insert(0, str(COMMON_DIR))
import llm_contract  # noqa: E402

COMPONENTS = ("registry", "orchestration")
INSTALLER = "online"

MAX_ATTEMPTS = 3


def _kubectl_json(args, stdin=None):
    return subprocess.run(["kubectl", *args], input=stdin, capture_output=True, text=True)


CHART_VALUES = Path(__file__).resolve().parent / "openan-chart" / "values.yaml"
CHART_DIR = Path(__file__).resolve().parent / "openan-chart"

# Fields of each database.backends entry the wizard needs; everything else
# (image, probes, volumes) is consumed by the chart's generic templates.
_BACKEND_FIELDS = ("passwordKey", "credentialSecretSuffix", "port")


def bundled_backends():
    """Bundled in-cluster backends are data in the chart: the keys of
    database.backends in openan-chart/values.yaml. The wizard stays
    type-agnostic — adding a bundled backend = one chart descriptor entry +
    one init template, and this menu follows without any wizard change.
    Narrow YAML parse (no PyYAML: the installer requires only python3).
    Returns {type: {passwordKey, credentialSecretSuffix, port}}, falling
    back to the historical postgresql-pg pair when the chart is unreadable.
    """
    fallback = {"postgresql": {"passwordKey": "postgres-password",
                               "credentialSecretSuffix": "pg", "port": "5432"}}
    try:
        lines = CHART_VALUES.read_text(encoding="utf-8").splitlines()
    except OSError:
        return dict(fallback)
    backends, current = {}, None
    in_database = in_backends = False
    for line in lines:
        # Order matters: "database:" itself is a top-level line, so the
        # database entry must be recognized before the generic reset.
        if re.match(r"^database:\s*$", line):
            in_database = True
            in_backends = False
            current = None
            continue
        if re.match(r"^\S", line):
            in_database = in_backends = False
            current = None
            continue
        if not in_database:
            continue
        if re.match(r"^  backends:\s*$", line):
            in_backends = True
            continue
        if in_backends and re.match(r"^  \S", line):
            in_backends = False
            current = None
            continue
        if in_backends:
            match = re.match(r"^    ([a-z0-9_-]+):\s*$", line)
            if match:
                current = match.group(1)
                backends.setdefault(current, {})
                continue
            field = re.match(r"^      (\w+):\s*(\S+)\s*$", line)
            if current is not None and field and field.group(1) in _BACKEND_FIELDS:
                backends[current][field.group(1)] = field.group(2).strip('"')
    return backends or dict(fallback)


# Objects the wizard creates carry the unified installer ownership metadata;
# a re-run adopts them (recovering from an interrupted run) while
# operator-created objects with the same name fail fast.
def _owned_by_online(metadata):
    owner = llm_contract.classify_owner(metadata)
    return owner.kind == "current" and owner.installer == INSTALLER


def _is_deprecated(metadata):
    if not isinstance(metadata, dict):
        return False
    annotations = metadata.get("annotations")
    return isinstance(annotations, dict) and annotations.get(
        llm_contract.LIFECYCLE_ANNOTATION
    ) == llm_contract.DEPRECATED


def create_secret(namespace, name, values, replace_owned=False):
    result = _kubectl_json(["get", "secret", name, "-n", namespace, "--ignore-not-found", "-o", "name"])
    if result.returncode:
        raise RuntimeError(f"Could not check Secret '{name}' in namespace '{namespace}'; verify kubeconfig and RBAC")
    action = "create"
    resource_version = ""
    if result.stdout.strip():
        detail = _kubectl_json(["get", "secret", name, "-n", namespace, "-o", "json"])
        if detail.returncode:
            raise RuntimeError(f"Could not check Secret '{name}' in namespace '{namespace}'; verify kubeconfig and RBAC")
        try:
            metadata = (json.loads(detail.stdout) or {}).get("metadata")
        except (json.JSONDecodeError, AttributeError):
            raise RuntimeError(f"Could not read Secret '{name}' in namespace '{namespace}'; verify kubeconfig and RBAC")
        if _owned_by_online(metadata) and not _is_deprecated(metadata):
            if not replace_owned:
                print(f"  [INFO] Secret '{name}' from a previous wizard run found — reusing the "
                      f"previous values; entries made this run are NOT applied "
                      f"(delete the Secret first to set new credentials)")
                return
            resource_version = str(metadata.get("resourceVersion", "")) if isinstance(metadata, dict) else ""
            if not resource_version:
                raise RuntimeError(f"Could not update Secret '{name}' in namespace '{namespace}'; verify kubeconfig and RBAC")
            action = "replace"
            print(f"  [INFO] Secret '{name}' from a previous wizard run found — updating it "
                  f"with this run's values")
        else:
            raise RuntimeError(f"Secret '{name}' already exists; use reviewed values for upgrades instead of overwriting")
    metadata = llm_contract.owner_metadata(INSTALLER)
    metadata.update({"namespace": namespace, "name": name})
    document = {"apiVersion": "v1", "kind": "Secret", "type": "Opaque",
                "metadata": metadata,
                "data": {key: base64.b64encode(value.encode()).decode() for key, value in values.items()}}
    if resource_version:
        document["metadata"]["resourceVersion"] = resource_version
    result = _kubectl_json([action, "-f", "-"], stdin=json.dumps(document))
    if result.returncode:
        # Kubernetes error output can include submitted objects; never echo it.
        verb = "Updating" if action == "replace" else "Creating"
        raise RuntimeError(f"{verb} Secret '{name}' failed; inspect Kubernetes status without exposing credentials")


LLM_CAPABILITIES = ("chat", "embed", "rerank")
LLM_CAPABILITY_FIELDS = ("provider", "model", "url", "existingSecret", "existingSecretKey")
A2AT_LLM_FIELDS = ("provider", "model", "baseUrl", "existingSecret", "existingSecretKey")


def _legacy_llm_error(component):
    return ValueError(
        f"Previous values for {component} do not contain the canonical new-style LLM fields. "
        f"{llm_contract.legacy_migration_guidance(INSTALLER)}, or choose "
        "'now' or 'clear' to continue."
    )


def _reject_unknown_fields(mapping, allowed, context):
    unknown = sorted(set(mapping) - set(allowed))
    if unknown:
        raise ValueError(
            f"Previous values for {context} contain unsupported fields "
            f"({', '.join(unknown)}); inline secret material is not allowed in keep mode. "
            "Store API keys in revisioned Kubernetes Secrets or choose 'now'/'clear'."
        )


def _reject_inline_api_key(mapping, context):
    if not isinstance(mapping, dict):
        return
    value = mapping.get("apiKey")
    if value is None or (isinstance(value, str) and not value.strip()):
        return
    raise ValueError(
        f"Previous values for {context} contain unsupported fields (apiKey): "
        "non-empty inline apiKey is not allowed in keep mode; store API keys in "
        "revisioned Kubernetes Secrets or choose 'now'/'clear'."
    )


def _drop_empty_api_key(mapping):
    if not isinstance(mapping, dict) or "apiKey" not in mapping:
        return mapping
    value = mapping.get("apiKey")
    if value is None or (isinstance(value, str) and not value.strip()):
        return {key: item for key, item in mapping.items() if key != "apiKey"}
    return mapping


def _string_fields(mapping, fields, context, component, legacy_on_missing=True):
    if legacy_on_missing and any(key not in mapping for key in fields):
        raise _legacy_llm_error(component)
    for key in fields:
        if not isinstance(mapping.get(key), str):
            raise ValueError(f"Previous values for {context}.{key} must be a string")
    return {key: mapping[key] for key in fields}


def _validate_previous_llm(previous_values, enabled):
    if previous_values is None:
        raise ValueError("Choice 'keep' requires previous values; choose 'now' or 'clear'")
    if not isinstance(previous_values, dict):
        raise ValueError("Previous values must be a JSON object")
    preserved = {}
    for component in enabled:
        block = previous_values.get(component)
        if not isinstance(block, dict):
            raise _legacy_llm_error(component)
        llm = block.get("llm")
        if not isinstance(llm, dict):
            raise _legacy_llm_error(component)
        _reject_unknown_fields(llm, LLM_CAPABILITIES, f"{component}.llm")
        canonical_llm = {}
        for capability in LLM_CAPABILITIES:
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
                capability_config, LLM_CAPABILITY_FIELDS, context,
            )
            canonical_llm[capability] = _string_fields(
                capability_config, LLM_CAPABILITY_FIELDS,
                context, component,
            )
        if "llmRevision" not in block:
            raise _legacy_llm_error(component)
        revision = block.get("llmRevision")
        if not isinstance(revision, str):
            raise ValueError(f"Previous values for {component}.llmRevision must be a string")
        preserved_component = {"llm": canonical_llm, "llmRevision": revision}
        has_secret_ref = any(
            capability["existingSecret"]
            for capability in canonical_llm.values()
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
            canonical_a2at = _string_fields(
                a2at, A2AT_LLM_FIELDS, context, component,
            )
            preserved_component["a2atLlm"] = canonical_a2at
            has_secret_ref = has_secret_ref or bool(canonical_a2at["existingSecret"])
        if revision == "":
            if has_secret_ref:
                raise ValueError(
                    f"Previous values for {component} have an empty llmRevision but "
                    "reference LLM Secrets"
                )
        elif not llm_contract.REVISION_RE.fullmatch(revision):
            raise ValueError(
                f"Previous values for {component}.llmRevision are invalid; "
                "expected the canonical rev-<16 hex> format"
            )
        preserved[component] = preserved_component
    return preserved


def sanitize_previous_values(values):
    """Return a safe projection of Helm previous values for the keep handoff.

    Only whitelisted non-secret LLM fields and revisions survive; database,
    admin, TLS, runtime and inline API-key material are never copied.
    """
    if values is None:
        return None
    if not isinstance(values, dict):
        raise ValueError("Previous values must be a JSON object")
    safe = {}
    for component in COMPONENTS:
        block = values.get(component)
        if not isinstance(block, dict):
            continue
        projected = {}
        revision = block.get("llmRevision")
        if isinstance(revision, str):
            projected["llmRevision"] = revision
        llm = block.get("llm")
        if isinstance(llm, dict):
            safe_llm = {}
            for capability in LLM_CAPABILITIES:
                capability_config = llm.get(capability)
                if not isinstance(capability_config, dict):
                    continue
                context = f"{component}.llm.{capability}"
                _reject_inline_api_key(capability_config, context)
                capability_config = _drop_empty_api_key(capability_config)
                safe_llm[capability] = {
                    key: capability_config[key]
                    for key in LLM_CAPABILITY_FIELDS
                    if isinstance(capability_config.get(key), str)
                }
            if safe_llm:
                projected["llm"] = safe_llm
        if component == "orchestration":
            a2at = block.get("a2atLlm")
            if isinstance(a2at, dict):
                context = "orchestration.a2atLlm"
                _reject_inline_api_key(a2at, context)
                a2at = _drop_empty_api_key(a2at)
                projected["a2atLlm"] = {
                    key: a2at[key]
                    for key in A2AT_LLM_FIELDS
                    if isinstance(a2at.get(key), str)
                }
        if projected:
            safe[component] = projected
    return safe


def _handoff_previous_values(llm_handoff, namespace, release):
    if isinstance(llm_handoff, dict):
        normalized = llm_contract.validate_handoff(
            llm_handoff, installer=INSTALLER, release=release, namespace=namespace
        )
    else:
        normalized = llm_contract.load_handoff(
            llm_handoff, installer=INSTALLER, release=release, namespace=namespace
        )
    return llm_contract.handoff_values(normalized, validated=True)


def _previous_values_from_handoff(llm_handoff, namespace, release, enabled):
    handoff_map = _handoff_previous_values(llm_handoff, namespace, release)
    previous = {}
    missing = []
    for component in enabled:
        fragment = handoff_map.get(component)
        if fragment is None:
            missing.append(component)
        else:
            previous[component] = copy.deepcopy(fragment)
    if missing:
        placeholders = llm_contract.placeholder_plan_components(missing)
        for component in missing:
            previous[component] = copy.deepcopy(placeholders[component].values)
    return previous


def _preflight_kept_llm_refs(namespace, preserved_llm):
    refs = {}
    for component, preserved in preserved_llm.items():
        for capability, cfg in preserved.get("llm", {}).items():
            context = f"{component}.llm.{capability}.existingSecret"
            name = cfg.get("existingSecret")
            key = cfg.get("existingSecretKey")
            if name:
                if not key:
                    raise ValueError(
                        f"Previous values for {component}.llm.{capability} require "
                        "existingSecretKey when existingSecret is set"
                    )
                refs[(name, key)] = context
        if component == "orchestration":
            context = "orchestration.a2atLlm.existingSecret"
            a2at = preserved.get("a2atLlm", {})
            name = a2at.get("existingSecret")
            key = a2at.get("existingSecretKey")
            if name:
                if not key:
                    raise ValueError(
                        "Previous values for orchestration.a2atLlm require "
                        "existingSecretKey when existingSecret is set"
                    )
                refs[(name, key)] = context
    for (name, key), context in sorted(refs.items()):
        found = llm_contract.classify_resource("secret", namespace, name)
        if found is None:
            raise ValueError(
                f"Previous LLM secret reference {context} points to missing "
                f"Secret {namespace}/{name}"
            )
        document, owner = found
        if owner.kind != "current" or owner.installer != INSTALLER:
            raise llm_contract.OwnershipConflictError(
                f"Secret {namespace}/{name} referenced by previous LLM configuration "
                f"is not owned by installer {INSTALLER!r}. "
                f"{llm_contract.legacy_migration_guidance(INSTALLER)}"
            )
        metadata = document.get("metadata") if isinstance(document, dict) else None
        if _is_deprecated(metadata):
            raise llm_contract.OwnershipConflictError(
                f"Secret {namespace}/{name} referenced by previous LLM configuration is deprecated"
            )
        if not llm_contract.secret_contains_key(document, key):
            raise ValueError(
                f"Previous LLM secret reference {context} points to Secret "
                f"{namespace}/{name} missing key {key!r}"
            )


def step_banner(step, total, title):
    print()
    print(f"  {'=' * 50}")
    print(f"  Step {step}/{total}: {title}")
    print(f"  {'=' * 50}")
    print()


def ask(label, default="", required=True):
    """Ask a question; empty input falls back to default if given, else retries."""
    prompt = f"{label} [{default}]: " if default else f"{label}: "
    for attempt in range(MAX_ATTEMPTS):
        value = input(prompt).strip()
        if value:
            return value
        if default:
            return default
        if required:
            print(f"  [WARN] {label} is required ({attempt + 1}/{MAX_ATTEMPTS})")
    raise ValueError(f"{label} not provided after {MAX_ATTEMPTS} attempts")


def choose(label, options, default):
    """Single-choice prompt; accepts full word or first-letter abbreviation."""
    for attempt in range(MAX_ATTEMPTS):
        raw = input(f"{label} [{'/'.join(options)}, default: {default}]: ").strip().lower()
        if not raw:
            return default
        # exact match
        if raw in options:
            return raw
        # first-letter abbreviation (only when unambiguous)
        matches = [o for o in options if o.startswith(raw)]
        if len(matches) == 1:
            return matches[0]
        print(f"  [WARN] '{raw}' is ambiguous or invalid; pick one of: {', '.join(options)} ({attempt + 1}/{MAX_ATTEMPTS})")
    raise ValueError(f"{label}: unsupported choice after {MAX_ATTEMPTS} attempts")


def secret_input(label):
    """Password input with asterisk masking; supports backspace."""
    if not sys.stdin.isatty():
        raise ValueError("Interactive secrets require a terminal; use --values with existing Secrets in CI")
    print(f"{label}: ", end="", flush=True)
    value = ""
    while True:
        ch = sys.stdin.read(1)
        if ch in ("\n", "\r"):
            break
        if ch in ("\x7f", "\x08"):  # backspace
            if value:
                value = value[:-1]
                print("\b \b", end="", flush=True)
            continue
        value += ch
        print("*", end="", flush=True)
    print()
    if not value:
        raise ValueError("Empty secrets are not allowed")
    return value


def _offer_skip(label):
    """Issue #40 escape hatch: after MAX_ATTEMPTS failures offer skip-or-abort."""
    prompt = f"  Skip {label} validation and continue anyway (not recommended)? [y/N]: "
    answer = input(prompt).strip().lower()
    if answer in ("y", "yes"):
        print(f"  [WARN] Continuing with invalid {label}.")
        return True
    raise ValueError(f"{label}: validation failed and was not skipped; aborting")


def ask_secret(label, required=True):
    """Hidden input with retry (MAX_ATTEMPTS), preserving secret_input()'s
    masking and non-TTY guard so existing test mocks keep working."""
    for attempt in range(MAX_ATTEMPTS):
        try:
            return secret_input(label)
        except ValueError as exc:
            if "Empty secrets are not allowed" not in str(exc):
                raise  # non-TTY / other hard failures propagate unchanged
            if not required:
                return ""
            print(f"  [WARN] {label} is required ({attempt + 1}/{MAX_ATTEMPTS})")
    if _offer_skip(label):
        return ""
    raise ValueError(f"{label} not provided after {MAX_ATTEMPTS} attempts")


def ask_optional(label):
    value = input(label + " [empty to skip]: ").strip()
    return value


def has_default_storageclass():
    jsonpath = (r'jsonpath={.items[?(@.metadata.annotations.storageclass\.kubernetes\.io'
                r'/is-default-class=="true")].metadata.name}')
    result = _kubectl_json(["get", "storageclass", "-o", jsonpath])
    return result.returncode == 0 and bool(result.stdout.strip())


def first_node():
    result = _kubectl_json(["get", "nodes", "-o", "jsonpath={.items[0].metadata.name}"])
    return result.stdout.strip() if result.returncode == 0 else ""


def leftover_local_pvs():
    found = []
    for name in ("openan-postgres-pv", "openan-rc-pv", "openan-oc-pv"):
        result = _kubectl_json(["get", "pv", name, "-o", "name"])
        if result.returncode == 0 and result.stdout.strip():
            found.append(name)
    return found


def probe_llm(model, url, api_key):
    """Best-effort connectivity probe; never includes the key in any message."""
    payload = json.dumps({"model": model, "messages": [{"role": "user", "content": "ping"}],
                          "max_tokens": 1}).encode()
    request = urllib.request.Request(url, data=payload, method="POST",
                                     headers={"Content-Type": "application/json",
                                              "Authorization": "Bearer " + api_key})
    try:
        with urllib.request.urlopen(request, timeout=8) as response:
            if response.status == 200:
                print("  [OK] LLM endpoint reachable")
                return True
            print(f"  [WARN] LLM endpoint answered HTTP {response.status}")
            return False
    except urllib.error.HTTPError as error:
        print(f"  [WARN] LLM endpoint answered HTTP {error.code} (check model id and API key)")
        return False
    except (urllib.error.URLError, OSError, TimeoutError) as error:
        print(f"  [WARN] LLM endpoint unreachable: {error}")
        return False


def collect_optional_model(component, capability):
    """Optional embed/rerank model: model id, URL and API key."""
    model = ask_optional(f"{component} {capability} model id")
    if not model:
        return None
    url = ask(f"{component} {capability} model URL (e.g. https://api.example.com/v1/{capability}s)")
    api_key = ask_secret(f"{component} {capability} API key")
    return model, url, api_key


def collect_llm(component):
    """Collect chat model/URL/key with validation retry loop."""
    for attempt in range(MAX_ATTEMPTS):
        model = ask(f"{component} chat model id")
        url = ask(f"{component} chat URL (e.g. https://api.example.com/v1/chat/completions)")
        api_key = ask_secret(f"{component} chat API key")
        if probe_llm(model, url, api_key):
            break
        if attempt < MAX_ATTEMPTS - 1:
            retry = input(f"  Continue anyway? [y/N]: ").strip().lower()
            if retry in ("y", "yes"):
                break
            print(f"  Retrying ({attempt + 2}/{MAX_ATTEMPTS})...")
    else:
        raise ValueError(f"LLM configuration for {component} abandoned after {MAX_ATTEMPTS} attempts")
    return {"chat": (model, url, api_key),
            "embed": collect_optional_model(component, "embed"),
            "rerank": collect_optional_model(component, "rerank")}


def choose_components():
    selection = choose("components", ["all", "registry", "orchestration"], "all")
    if selection == "all":
        return {"registry": True, "orchestration": True}
    if selection == "registry":
        return {"registry": True, "orchestration": False}
    return {"registry": False, "orchestration": True}


def generate_password(length=16):
    """Generate a random password with lower/upper/digit/special classes."""
    while True:
        pwd = secrets.token_urlsafe(length)[:length]
        if (len(pwd) >= 8
                and re.search(r"[a-z]", pwd) and re.search(r"[A-Z]", pwd)
                and re.search(r"[0-9]", pwd) and re.search(r"[^a-zA-Z0-9]", pwd)):
            return pwd


def configure(namespace, release, output, tag=None, previous_values=None,
              helm_bin="helm", llm_handoff=None):
    if not output.parent.is_dir():
        raise ValueError("Output parent directory must already exist")
    if output.exists():
        raise ValueError("Output exists; refusing to overwrite deployment configuration")

    prefix = release + "-"

    # ==================================================================
    # Prepare: collect every input and assemble canonical full values.
    # ==================================================================
    # ------------------------------------------------------------------
    # Step 1: Components
    # ------------------------------------------------------------------
    step_banner(1, 5, "Component Selection")
    components = choose_components()
    enabled = [c for c in COMPONENTS if components[c]]
    print(f"  -> Selected: {', '.join(enabled)}")

    # ------------------------------------------------------------------
    # Step 2: Image Tags
    # ------------------------------------------------------------------
    step_banner(2, 5, "Image Tags")
    tags = {}
    frontend_type = "workflow-designer"
    if components["registry"]:
        tags["registry"] = ask("registry-center image tag", default=tag or "")
    if components["orchestration"]:
        tags["orchestration"] = ask("orchestration-center image tag", default=tag or "")
        frontend_type = choose("frontend image", ["workflow-designer", "portal"], "workflow-designer")
        if frontend_type == "portal":
            tags["frontend"] = ask("portal image tag", default=tag or "")
            print(f"  -> frontend = portal:{tags['frontend']}")
        else:
            tags["frontend"] = tags["orchestration"]
            print(f"  -> frontend = workflow-designer (follows orchestration tag: {tags['frontend']})")

    # ------------------------------------------------------------------
    # Step 3: SQL and Storage
    # ------------------------------------------------------------------
    step_banner(3, 5, "SQL & Storage")
    # One open contract (issue #36): the bundled menu follows the chart's
    # database.backends data; external SQL passes the type through verbatim
    # (PERSISTENCE_MODE) — the services must support it.
    backends = bundled_backends()
    db_bundled = True
    db_type = "postgresql"
    db_host = db_port = None
    if choose("Database", ["in-cluster", "external SQL"], "in-cluster") == "external SQL":
        db_bundled = False
        for attempt in range(MAX_ATTEMPTS):
            db_type = ask("External SQL type (postgresql|mysql|gauss|...; the services must support it)").strip().lower()
            if db_type and not re.search(r"[\sA-Z]", db_type):
                break
            print(f"  [WARN] Type must be non-empty lowercase without spaces ({attempt + 1}/{MAX_ATTEMPTS})")
        else:
            raise ValueError("External SQL type must be non-empty lowercase without spaces")
        db_host = ask("External SQL host")
        # Port default mirrors the chart: descriptor port when the type has
        # one (postgresql/mysql), explicit otherwise.
        descriptor_port = backends.get(db_type, {}).get("port", "")
        db_port_default = str(descriptor_port) if descriptor_port else ""
        for attempt in range(MAX_ATTEMPTS):
            db_port = ask("External SQL port (1..65535)", default=db_port_default)
            if db_port.isdigit() and 1 <= int(db_port) <= 65535:
                break
            print(f"  [WARN] Port must be an integer in 1..65535 ({attempt + 1}/{MAX_ATTEMPTS})")
        else:
            raise ValueError("External SQL port must be an integer in 1..65535")
        print(f"  -> external {db_type} at {db_host}:{db_port}"
              " (the databases/users must already exist on it)")
    else:
        if len(backends) > 1:
            db_type = choose("Database backend", list(backends), "postgresql")
        else:
            db_type = next(iter(backends), "postgresql")
        print(f"  -> bundled in-cluster {db_type}")
    backend = backends.get(db_type, {})
    db_suffix = backend.get("credentialSecretSuffix") or db_type
    db_key = backend.get("passwordKey") or "password"
    storage_node = None
    local_storage_class = "openan-local"
    if has_default_storageclass():
        print("  Cluster has a default StorageClass; claims use it as-is")
    else:
        print("  No default StorageClass found; enabling the local hostPath fallback")
        for pv in leftover_local_pvs():
            print(f"  Warning: leftover PV '{pv}' detected. If it still holds data (e.g. stale"
                  " pgdata), in-cluster SQL users keep their OLD passwords;"
                  " remove the PV and its hostPath data first (uninstall.sh can clean it)")
        storage_node = first_node() or None
        if storage_node:
            scope = "registry, orchestration" if not db_bundled else f"{db_type}, registry, orchestration"
            print(f"  Local evaluation storage: {local_storage_class} StorageClass +"
                  f" node-pinned hostPath PVs on {storage_node}"
                  f" ({scope})")
        else:
            print("  Warning: no node name detectable; claims are left unbound."
                  " Provide a StorageClass or configure persistence in reviewed values")

    # ------------------------------------------------------------------
    # Step 4: LLM Configuration
    # ------------------------------------------------------------------
    step_banner(4, 5, "LLM Configuration")
    llm = {}
    a2at = None
    llm_plans = {}
    preserved_llm = None

    default_llm_action = "keep" if (previous_values is not None or llm_handoff is not None) else "now"
    configure_llm = choose("Configure LLM now", ["now", "keep", "clear"], default_llm_action)
    if configure_llm == "now":
        first = enabled[0]
        llm[first] = collect_llm(first)
        for other in enabled[1:]:
            reuse = choose(f"Use same LLM for {other}", ["yes", "no"], "yes")
            if reuse == "no":
                llm[other] = collect_llm(other)
            else:
                llm[other] = llm[first]
                print(f"  -> {other} reuses {first}'s LLM config")

        if components["orchestration"]:
            a2at_model = ask_optional("A2A-T SDK negotiation model (workflow execution)")
            if a2at_model:
                a2at_url = ask("A2A-T SDK base URL (e.g. https://api.example.com/v1)")
                a2at_key = ask_secret("A2A-T SDK API key")
                a2at = {"model": a2at_model, "baseUrl": a2at_url, "key": a2at_key}

        llm_config = {}
        for component in enabled:
            component_config = {}
            for capability in ("chat", "embed", "rerank"):
                model_config = llm[component].get(capability)
                if model_config:
                    component_config[capability] = {
                        "model": model_config[0],
                        "url": model_config[1],
                        "api_key": model_config[2],
                    }
            if component == "orchestration" and a2at:
                component_config["a2at"] = {
                    "model": a2at["model"],
                    "base_url": a2at["baseUrl"],
                    "api_key": a2at["key"],
                }
            llm_config[component] = component_config
        llm_plans = llm_contract.plan_components(release, enabled, llm_config)
    elif configure_llm == "keep":
        preserved_llm = None
        if previous_values is not None:
            try:
                preserved_llm = _validate_previous_llm(previous_values, enabled)
            except ValueError:
                if llm_handoff is None:
                    raise
                preserved_llm = None
        if preserved_llm is not None:
            if llm_handoff is not None:
                print("  Current Helm LLM values are already canonical; ignoring legacy migration handoff.")
        elif llm_handoff is not None:
            handoff_previous = _previous_values_from_handoff(
                llm_handoff, namespace, release, enabled
            )
            preserved_llm = _validate_previous_llm(handoff_previous, enabled)
        else:
            preserved_llm = _validate_previous_llm(previous_values, enabled)
        print("  Keeping previous LLM configuration; no LLM inputs collected.")
    elif configure_llm == "clear":
        llm_plans = llm_contract.placeholder_plan_components(enabled)
        print("  LLM configuration cleared; the Chart placeholder models will be rendered.")
    else:
        raise ValueError(f"Unsupported LLM configuration choice: {configure_llm}")

    # ------------------------------------------------------------------
    # Step 5: Signing & Secrets
    # ------------------------------------------------------------------
    step_banner(5, 5, "Signing & Secrets")

    signing_ref = None
    if components["registry"]:
        if choose("Registry signing material", ["auto", "secret"], "auto") == "secret":
            signing_ref = ask("Existing registry signing Secret (sign.cer, sign_key.pem, cert_pwd)")

    agent_registry_url = None
    if components["orchestration"] and not components["registry"]:
        for attempt in range(MAX_ATTEMPTS):
            agent_registry_url = ask("External agent registry URL for orchestration (http(s)://...)")
            if re.match(r"^https?://", agent_registry_url):
                break
            print(f"  [WARN] URL must start with http:// or https:// ({attempt + 1}/{MAX_ATTEMPTS})")
        else:
            # Issue #40: offer skip-or-abort after MAX_ATTEMPTS instead of
            # raising immediately; a skipped value leaves the default.
            if _offer_skip("agent registry URL"):
                agent_registry_url = ""
            else:
                raise ValueError("Agent registry URL must start with http:// or https://")

    # Check public references before collecting/creating any credentials.
    if signing_ref:
        result = _kubectl_json(["get", "secret", signing_ref, "-n", namespace, "-o", "name"])
        if result.returncode:
            raise ValueError(f"Required signing reference is missing or inaccessible: {signing_ref}")

    print()
    print("  Setting up secrets (input is hidden)...")
    print()

    # Database password: the bundled backend's bootstrap credential, or the
    # external SQL credential shared by both services' Secrets.
    db_password_label = ("External SQL password (8+ characters, shared by both services)"
                         if not db_bundled else f"{db_type} password (8+ characters)")
    for attempt in range(MAX_ATTEMPTS):
        db_password = ask_secret(db_password_label)
        if len(db_password) >= 8:
            break
        print(f"  [WARN] Password must be at least 8 characters ({attempt + 1}/{MAX_ATTEMPTS})")
    else:
        # Issue #40: offer skip-or-abort after MAX_ATTEMPTS.
        if _offer_skip("Database password"):
            db_password = ""
        else:
            raise ValueError("Database password must be at least 8 characters")

    # Admin password
    admin = None
    if components["orchestration"]:
        pwd_hint = "8+ chars, lower/upper/digit/special"
        for attempt in range(MAX_ATTEMPTS):
            admin = ask_secret(f"Initial admin password ({pwd_hint})")
            if (len(admin) >= 8
                    and re.search(r"[a-z]", admin) and re.search(r"[A-Z]", admin)
                    and re.search(r"[0-9]", admin) and re.search(r"[^a-zA-Z0-9]", admin)):
                break
            print(f"  [WARN] Password does not meet requirements ({pwd_hint}) ({attempt + 1}/{MAX_ATTEMPTS})")
        else:
            # Issue #40: offer skip-or-abort after MAX_ATTEMPTS.
            if _offer_skip("admin password"):
                admin = None
            else:
                raise ValueError(f"Admin password does not meet requirements: {pwd_hint}")

    # --- Service-token machinery (registry <-> orchestration pairing) ---------
    token = hmac_key = fingerprint = credential = None
    if components["registry"]:
        token, hmac_key, fingerprint = (secrets.token_urlsafe(48) for _ in range(3))
        credential = ("credential.orchestration.identity=orchestration-service\n"
                      "credential.orchestration.role=partner_service\n"
                      "credential.orchestration.enabled=true\ncredential.orchestration.token_hash="
                      + hmac.new(hmac_key.encode(), token.encode(), hashlib.sha256).hexdigest() + "\n")

    # --- HTTPS selection and entry address (read-only kubectl lookups) --------
    https_enabled = choose("Enable HTTPS with self-signed certificates", ["yes", "no"], "yes")
    https_config = {}
    ingress_host = ""
    san_ips = []
    if https_enabled == "yes":
        # VIP of the ingress-nginx LoadBalancer, when a MetalLB pool assigned one.
        vip = subprocess.run(
            ["kubectl", "get", "svc", "-n", "ingress-nginx", "ingress-nginx-controller",
             "-o", "jsonpath={.status.loadBalancer.ingress[0].ip}"],
            capture_output=True, text=True)
        vip_ip = vip.stdout.strip() if vip.returncode == 0 else ""
        # First node IP: the NodePort entry through ingress-nginx when no VIP exists.
        node = subprocess.run(
            ["kubectl", "get", "nodes", "-o",
             "jsonpath={.items[0].status.addresses[?(@.type=='InternalIP')].address}"],
            capture_output=True, text=True)
        node_ip = node.stdout.strip() if node.returncode == 0 else ""
        # Both addresses go into the certificate SAN (offline-install contract):
        # the platform stays reachable with a verifying certificate whether the
        # cluster gained (or lost) its VIP, and https://<node-IP>:<NodePort> works.
        san_ips = [ip for ip in (vip_ip, node_ip) if ip]
        if not san_ips:
            raise RuntimeError(
                "No ingress VIP or node IP found for the HTTPS certificate; "
                "configure a MetalLB pool or check kubectl access")
        ingress_host = vip_ip or node_ip
        https_config = {
            "tls": {"enabled": True, "verifyClient": False},
            "backendTls": {"verifyServer": True, "existingSecret": prefix + "ingress-client"},
        }

    # --- Assemble non-secret values -------------------------------------------
    # Registry-only deploys no frontend: the frontend tag is only assigned
    # inside the orchestration guard (Step 2) and is meaningless when the
    # frontend is disabled — read it with a default so the values assembly
    # never depends on which components were selected (issue #62).
    frontend_values = {"image": {"tag": tags.get("frontend", "")}}
    if components["orchestration"]:
        frontend_values["type"] = frontend_type or "workflow-designer"
    if https_enabled == "yes":
        # Chart contract (values.yaml/validate.yaml): nested under
        # frontend.backendTls.{verifyServer,existingSecret} — NOT flat keys.
        frontend_values["backendTls"] = https_config["backendTls"]
    database_values = {"bundled": db_bundled, "type": db_type}
    if db_bundled:
        database_values["existingSecret"] = prefix + db_suffix
    else:
        database_values.update({"host": db_host, "port": int(db_port)})
        if components["registry"]:
            database_values["registry"] = {"existingSecret": prefix + "rc-db"}
        if components["orchestration"]:
            database_values["orchestration"] = {"existingSecret": prefix + "oc-db"}
    values = {"namespace": namespace, "frontend": frontend_values,
              "database": database_values}
    if storage_node is not None:
        storage_block = {"createStorageClass": True, "storageClassName": local_storage_class}
        if db_bundled:
            storage_block.update({"createPV": True, "useHostPath": True, "nodeName": storage_node})
        values["database"]["storage"] = storage_block
    if components["registry"]:
        values["registry"] = {"runtimeSecret": prefix + "rc-runtime",
                              "credentialSecret": prefix + "rc-credentials",
                              "modelsConfigMap": "", "image": {"tag": tags["registry"]}}
        if configure_llm in ("now", "clear"):
            values["registry"].update(copy.deepcopy(llm_plans["registry"].values))
        else:
            values["registry"]["llm"] = copy.deepcopy(preserved_llm["registry"]["llm"])
            values["registry"]["llmRevision"] = preserved_llm["registry"]["llmRevision"]
        if https_enabled == "yes":
            values["registry"]["tls"] = {"enabled": True, "verifyClient": False,
                                          "mode": "secret", "existingSecret": prefix + "rc-tls"}
            values["registry"]["ingressClientSecret"] = prefix + "ingress-client"
        if signing_ref:
            values["registry"]["signing"] = {"mode": "secret", "existingSecret": signing_ref}
        else:
            values["registry"]["signing"] = {"mode": "auto"}
        if storage_node is not None:
            values["registry"]["persistence"] = {
                "storageClassName": local_storage_class, "createPV": True,
                "useHostPath": True, "nodeName": storage_node}
    else:
        values["registry"] = {"enabled": False}
    if components["orchestration"]:
        values["orchestration"] = {"runtimeSecret": prefix + "oc-runtime",
                                   "modelsConfigMap": "",
                                   "image": {"tag": tags["orchestration"]}}
        if configure_llm in ("now", "clear"):
            values["orchestration"].update(copy.deepcopy(llm_plans["orchestration"].values))
        else:
            values["orchestration"]["llm"] = copy.deepcopy(preserved_llm["orchestration"]["llm"])
            values["orchestration"]["llmRevision"] = preserved_llm["orchestration"]["llmRevision"]
            values["orchestration"]["a2atLlm"] = copy.deepcopy(
                preserved_llm["orchestration"]["a2atLlm"])
        if https_enabled == "yes":
            values["orchestration"]["tls"] = {"enabled": True, "verifyClient": False,
                                               "mode": "secret", "existingSecret": prefix + "oc-tls"}
            values["orchestration"]["ingressClientSecret"] = prefix + "ingress-client"
            values["orchestration"]["clientVerifyServer"] = True
            values["orchestration"]["registryClientSecret"] = prefix + "registry-client"
        if agent_registry_url:
            values["orchestration"]["agentRegistryUrl"] = agent_registry_url
        if storage_node is not None:
            values["orchestration"]["persistence"] = {
                "storageClassName": local_storage_class, "createPV": True,
                "useHostPath": True, "nodeName": storage_node}
    else:
        values["orchestration"] = {"enabled": False}
        values["frontend"] = {"enabled": False, "image": {"tag": tags.get("frontend", "")}}
    # The external entry follows the discovered address: HTTPS writes the
    # ingress-nginx entry IP as the Ingress host (SAN IP in the certificate,
    # catch-all rule in the chart — Kubernetes rejects bare IPs in rules[]);
    # HTTP keeps the empty catch-all host for direct IP access.
    values["ingress"] = {"host": ingress_host}
    if https_enabled == "yes" and ingress_host:
        values["ingress"]["tls"] = {"enabled": True, "secretName": prefix + "public-tls"}

    values_text = llm_contract.serialize_values(values)

    # ==================================================================
    # Validate: Helm render gate before any cluster mutation.
    # ==================================================================
    llm_contract.validate_helm_render(
        CHART_DIR, release, namespace, values_text, helm_bin=helm_bin
    )

    # ==================================================================
    # Preflight: ownership checks for every target resource.
    # ==================================================================
    target_secret_names = []
    if db_bundled:
        target_secret_names.append(prefix + db_suffix)
    else:
        if components["registry"]:
            target_secret_names.append(prefix + "rc-db")
        if components["orchestration"]:
            target_secret_names.append(prefix + "oc-db")
    if components["registry"]:
        target_secret_names.extend([prefix + "rc-runtime", prefix + "rc-credentials"])
    if components["orchestration"]:
        target_secret_names.append(prefix + "oc-runtime")
    if https_enabled == "yes":
        target_secret_names.extend([
            prefix + "rc-tls", prefix + "oc-tls", prefix + "ingress-client",
            prefix + "registry-client", prefix + "public-tls",
        ])
    new_llm_secret_names = []
    if configure_llm == "now":
        for component in enabled:
            plan = llm_plans[component]
            if plan.secret_name and plan.secret_values:
                new_llm_secret_names.append(plan.secret_name)

    chart_configmap_names = []
    for component in COMPONENTS:
        if components[component]:
            chart_configmap_names.extend([
                "registry-center-config" if component == "registry"
                else "orchestration-center-config",
                "registry-center-models" if component == "registry"
                else "orchestration-center-models",
            ])
    if components["orchestration"] and frontend_type == "workflow-designer":
        chart_configmap_names.append("openan-frontend-nginx-config")
    for name in chart_configmap_names:
        llm_contract.preflight_chart_configmap(namespace, release, name)
    chart_secret_names = []
    if components["registry"]:
        chart_secret_names.append("registry-center-secret")
        if signing_ref is None:
            chart_secret_names.append("registry-center-signing")
    if components["orchestration"]:
        chart_secret_names.append("orchestration-center-secret")
    for name in chart_secret_names:
        llm_contract.preflight_chart_secret(namespace, release, name)
    if configure_llm == "keep":
        _preflight_kept_llm_refs(namespace, preserved_llm)
    for name in target_secret_names:
        llm_contract.preflight_secret_absent_or_owned(namespace, name, INSTALLER)
    for name in new_llm_secret_names:
        found = llm_contract.classify_resource("secret", namespace, name)
        if found is None:
            continue
        document, owner = found
        if owner.kind != "current" or owner.installer != INSTALLER:
            raise llm_contract.OwnershipConflictError(
                f"Secret {namespace}/{name} is not owned by installer {INSTALLER!r}"
            )
        raise llm_contract.OwnershipConflictError(
            f"LLM Secret {namespace}/{name} already exists; refusing to overwrite"
        )

    # ==================================================================
    # Apply: only after all gates pass may secrets/values be written.
    # ==================================================================
    # Namespace creation is idempotent and carries no secret material.
    ns = subprocess.run(["kubectl", "create", "namespace", namespace, "--dry-run=client", "-o", "json"],
                        capture_output=True, text=True, check=True)
    subprocess.run(["kubectl", "apply", "-f", "-"], input=ns.stdout, text=True, check=True)

    # --- Create Secrets -------------------------------------------------------
    if db_bundled:
        # Bundled backend credential: name and key follow the chart's
        # database.backends descriptor (openan-pg/postgres-password,
        # openan-mysql/mysql-root-password, ...).
        create_secret(namespace, prefix + db_suffix, {db_key: db_password})
    else:
        # Per-service external SQL credentials (chart contract:
        # database.<service>.existingSecret, key db-password).
        if components["registry"]:
            create_secret(namespace, prefix + "rc-db", {"db-password": db_password})
        if components["orchestration"]:
            create_secret(namespace, prefix + "oc-db", {"db-password": db_password})

    if configure_llm == "now":
        for component in enabled:
            plan = llm_plans[component]
            if plan.secret_name and plan.secret_values:
                document = llm_contract.secret_document(
                    namespace, plan.secret_name, plan.secret_values, INSTALLER
                )
                llm_contract.create_owned_secret(namespace, document)

    rc_runtime = {"INTEGRATION_TOKEN_HMAC_KEY": hmac_key, "INTEGRATION_FINGERPRINT_KEY": fingerprint} \
        if components["registry"] else None
    oc_runtime = {}
    if admin is not None:
        oc_runtime["OC_ADMIN_INITIAL_PASSWORD"] = admin
        if components["registry"]:
            oc_runtime["REGISTRY_ACCESS_TOKEN"] = token
    if rc_runtime is not None:
        create_secret(namespace, prefix + "rc-runtime", rc_runtime)
        create_secret(namespace, prefix + "rc-credentials", {"integration_credentials.conf": credential})
    if components["orchestration"]:
        create_secret(namespace, prefix + "oc-runtime", oc_runtime)

    # --- HTTPS (optional, self-signed) ---------------------------------------
    if https_enabled == "yes":
        # Generate self-signed certificates with the standalone gen_certs.py
        # tool (cryptography library only; no source-tree dependency). The
        # tool lives in the repo-root tool/ directory (moved there from the
        # per-line tool/ copies); resolve it relative to this file:
        # containerized/online-install/ -> parents[2] is the repo root.
        cert_dir = output.parent / "certs"
        cert_dir.mkdir(exist_ok=True)
        script_dir = Path(__file__).resolve().parents[2]
        gen_script = script_dir / "tool" / "gen_certs.py"
        if not gen_script.is_file():
            raise ValueError(f"gen_certs.py not found at {gen_script}")
        gen_cmd = [
            sys.executable, str(gen_script),
            "--out", str(cert_dir),
            "--namespace", namespace,
        ]
        for san_ip in san_ips:
            gen_cmd += ["--ingress-ip", san_ip]
        result = subprocess.run(gen_cmd, capture_output=True, text=True)
        if result.returncode != 0:
            raise RuntimeError(f"Certificate generation failed: {result.stderr.strip()}")
        print(f"  Certificates generated in {cert_dir}")

        # Create TLS Secrets for each component.
        create_secret(namespace, prefix + "rc-tls", {
            "server.cer": (cert_dir / "registry-center" / "server.cer").read_text(),
            "server_key.pem": (cert_dir / "registry-center" / "server_key.pem").read_text(),
            "cert_pwd": (cert_dir / "registry-center" / "cert_pwd").read_text(),
            "trust.cer": (cert_dir / "registry-center" / "trust.cer").read_text(),
        })
        create_secret(namespace, prefix + "oc-tls", {
            "server.cer": (cert_dir / "orchestration-center" / "server.cer").read_text(),
            "server_key.pem": (cert_dir / "orchestration-center" / "server_key.pem").read_text(),
            "cert_pwd": (cert_dir / "orchestration-center" / "cert_pwd").read_text(),
            "trust.cer": (cert_dir / "orchestration-center" / "trust.cer").read_text(),
        })
        create_secret(namespace, prefix + "ingress-client", {
            "tls.crt": (cert_dir / "ingress-client" / "tls.crt").read_text(),
            "tls.key": (cert_dir / "ingress-client" / "tls.key").read_text(),
            "ca.crt": (cert_dir / "ca" / "ca.cer").read_text(),
        })
        create_secret(namespace, prefix + "registry-client", {
            "trust.cer": (cert_dir / "ca" / "ca.cer").read_text(),
            "client.cer": (cert_dir / "ingress-client" / "tls.crt").read_text(),
            "client_key.pem": (cert_dir / "ingress-client" / "tls.key").read_text(),
        })
        create_secret(namespace, prefix + "public-tls", {
            "tls.crt": (cert_dir / "ingress" / "tls.crt").read_text(),
            "tls.key": (cert_dir / "ingress" / "tls.key").read_text(),
        })

    # Only non-secret JSON/YAML-compatible values. Exclusive creation preserves operator files.
    with output.open("x", encoding="utf-8") as stream:
        stream.write(values_text)
    print("Non-secret values created. Secrets are stored only in Kubernetes. Use reviewed HTTPS values for production.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--namespace")
    parser.add_argument("--release")
    parser.add_argument("--output", type=Path)
    parser.add_argument("--tag", help="Default image tag for components that don't specify one")
    parser.add_argument("--previous-values", type=Path,
                        help="Previous Helm release values JSON (helm get values -o json)")
    parser.add_argument("--llm-handoff", type=Path,
                        help="Non-secret migration handoff JSON for keep mode")
    parser.add_argument("--helm-bin", default="helm", help="Helm binary (default: helm)")
    parser.add_argument("--sanitize-previous-values", action="store_true",
                        help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.sanitize_previous_values:
        try:
            raw_values = json.load(sys.stdin)
            sanitized_values = sanitize_previous_values(raw_values)
        except (ValueError, OSError) as error:
            print(f"Previous values sanitization failed: {error}", file=sys.stderr)
            raise SystemExit(1)
        json.dump(sanitized_values, sys.stdout, sort_keys=True, indent=2)
        sys.stdout.write("\n")
        raise SystemExit(0)
    if not args.namespace or not args.release or args.output is None:
        parser.error("--namespace, --release and --output are required")
    for name in (args.namespace, args.release):
        if not re.fullmatch(r"[a-z0-9](?:[-a-z0-9]*[a-z0-9])?", name) or len(name) > 53:
            parser.error("Invalid namespace/release")
    try:
        previous_values = None
        if args.previous_values is not None:
            with args.previous_values.open("r", encoding="utf-8") as stream:
                try:
                    parsed_previous = json.load(stream)
                except json.JSONDecodeError as error:
                    raise ValueError("Previous values file is not valid JSON") from error
            if parsed_previous is not None:
                if not isinstance(parsed_previous, dict):
                    raise ValueError("Previous values file must contain a JSON object")
                previous_values = parsed_previous
        configure(args.namespace, args.release, args.output, tag=args.tag,
                  previous_values=previous_values, helm_bin=args.helm_bin,
                  llm_handoff=args.llm_handoff)
    except (ValueError, RuntimeError, OSError, EOFError,
            subprocess.SubprocessError, llm_contract.ContractError) as error:
        # Concrete reason, never the value: every raise site is audited to
        # exclude secrets (and kubectl stderr, which can echo submitted objects).
        parser.exit(2, f"Configuration failed: {error}\n"
                      "Secret values are never echoed; operator-created Secrets are never overwritten.\n")
