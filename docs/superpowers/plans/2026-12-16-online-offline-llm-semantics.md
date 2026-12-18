# Online/Offline LLM Execution Semantics Alignment Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Make online and offline installers use the same LLM resource model and execution semantics: Chart-rendered model configs, revisioned dedicated LLM Secrets, pre-mutation Helm/ownership gates, safe explicit migration/retirement/cleanup, and full chat/embed/rerank/A2AT capability parity.

**Architecture:** A stdlib-only shared module `containerized/common/llm_contract.py` owns resource naming, canonical values generation, ownership metadata, Helm render validation, revisioned Secret documents, retirement/cleanup and legacy migration. Both Charts render non-secret model configs from values. Installers only create LLM Secrets and values; old resources are retained as deprecated after success and physical cleanup is explicit.

**Tech Stack:** Python 3 stdlib, Bash, Helm 3.14+, Kubernetes kubectl stdin JSON, pytest, PyYAML.

**Working tree note:** Preliminary issue #75 changes are already present in `containerized/online-install/configure.py`, online Chart and `tests/test_online_llm_rerun.py`. Treat them as starting code to be refactored by this plan. Do not run `git commit` unless the user explicitly asks.

---

### Task 1: Shared LLM contract core (`llm_contract.py`)

**Files:**
- Create: `containerized/common/__init__.py`
- Create: `containerized/common/llm_contract.py`
- Test: `tests/test_llm_contract.py`

- [ ] **Step 1: Write failing tests for naming, canonical values, placeholder, special characters and ownership**

```python
# tests/test_llm_contract.py
import importlib.util
from pathlib import Path
import pytest

ROOT = Path(__file__).resolve().parents[1]


def contract():
    path = ROOT / "containerized/common/llm_contract.py"
    spec = importlib.util.spec_from_file_location("llm_contract_test", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_revision_secret_name_and_keys():
    c = contract()
    revision = c.new_revision()
    assert c.REVISION_RE.fullmatch(revision)
    assert c.secret_name("openan", "registry", revision) == f"openan-rc-llm-keys-{revision}"
    assert c.secret_name("openan", "orchestration", revision) == f"openan-oc-llm-keys-{revision}"
    assert c.secret_key("registry", "chat") == "registry-llm-chat-api-key"
    assert c.secret_key("orchestration", "rerank") == "orchestration-llm-rerank-api-key"
    assert c.A2AT_SECRET_KEY == "orchestration-a2at-api-key"


def test_canonical_values_include_disabled_capabilities_and_clear_stale_entries():
    c = contract()
    plans = c.plan_components(
        "openan",
        ["registry", "orchestration"],
        {
            "registry": {"chat": {"model": "m:1 #x", "url": "https://x/v1?a=1#f", "api_key": "key-r"}},
            "orchestration": {
                "chat": {"model": "m", "url": "https://x", "api_key": "key-o"},
                "a2at": {"model": "a2at-m", "base_url": "https://a2at", "api_key": "key-a"},
            },
        },
    )
    rv = plans["registry"].values
    assert rv["llmRevision"].startswith("rev-")
    assert rv["llm"]["chat"]["model"] == "m:1 #x"
    assert rv["llm"]["embed"] == {
        "provider": "openai_compatible", "model": "", "url": "",
        "existingSecret": "", "existingSecretKey": "",
    }
    assert rv["llm"]["rerank"]["model"] == ""
    assert plans["registry"].secret_values == {"registry-llm-chat-api-key": "key-r"}
    ov = plans["orchestration"].values
    assert ov["a2atLlm"] == {
        "provider": "openai", "model": "a2at-m", "baseUrl": "https://a2at",
        "existingSecret": plans["orchestration"].secret_name,
        "existingSecretKey": "orchestration-a2at-api-key",
    }
    assert plans["orchestration"].secret_values["orchestration-a2at-api-key"] == "key-a"


def test_placeholder_values_have_no_secret_reference_and_no_revision_secret():
    c = contract()
    plans = c.placeholder_plan_components(["registry", "orchestration"])
    for component in ("registry", "orchestration"):
        plan = plans[component]
        assert plan.revision == ""
        assert plan.secret_name is None
        assert plan.secret_values == {}
        assert plan.values["llmRevision"] == ""
        assert plan.values["llm"]["chat"]["model"] == "your-chat-model"
        assert plan.values["llm"]["chat"]["existingSecret"] == ""
        assert plan.values["llm"]["embed"]["model"] == ""
        assert plan.values["llm"]["rerank"]["model"] == ""
    assert plans["orchestration"].values["a2atLlm"]["existingSecret"] == ""


def test_secret_document_has_unified_ownership_and_base64_values():
    import base64
    c = contract()
    doc = c.secret_document("openan", "openan-rc-llm-keys-rev-x", {"k": "v"}, "online")
    assert doc["metadata"]["labels"] == c.owner_labels()
    assert doc["metadata"]["annotations"][c.INSTALLER_ANNOTATION] == "online"
    assert base64.b64decode(doc["data"]["k"]) == b"v"


def test_owner_classification_only_current_metadata():
    c = contract()
    assert c.classify_owner({
        "labels": {c.MANAGED_BY_LABEL: c.MANAGED_BY_VALUE},
        "annotations": {c.INSTALLER_ANNOTATION: "offline"},
    }).installer == "offline"
    assert c.classify_owner({
        "labels": {"openan-online-installer": "true"},
    }).kind == "foreign"


def test_values_serialization_is_valid_json_with_sorted_keys():
    import json
    c = contract()
    text = c.serialize_values({"b": 1, "a": "x#y"})
    assert json.loads(text) == {"a": "x#y", "b": 1}
    assert text.index('"a"') < text.index('"b"')
```

- [ ] **Step 2: Run tests to verify they fail because module does not exist**

Run: `python -m pytest tests/test_llm_contract.py -q`  
Expected: collection/import failure `FileNotFoundError` for `containerized/common/llm_contract.py`.

- [ ] **Step 3: Implement the shared contract core**

```python
# containerized/common/__init__.py
# Package marker for shared installer contracts.
```

```python
# containerized/common/llm_contract.py
"""Stdlib-only LLM resource contract shared by online and offline installers."""
from dataclasses import dataclass
import base64
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import sys
import tempfile

MANAGED_BY_LABEL = "app.kubernetes.io/managed-by"
MANAGED_BY_VALUE = "openan-installer"
INSTALLER_ANNOTATION = "openan.kubernetes.io/installer"
LIFECYCLE_ANNOTATION = "openan.kubernetes.io/lifecycle"
DEPRECATED = "deprecated"
A2AT_SECRET_KEY = "orchestration-a2at-api-key"
CAPABILITIES = ("chat", "embed", "rerank")
COMPONENTS = ("registry", "orchestration")
REVISION_RE = re.compile(r"^rev-[0-9a-f]{16}$")
COMPONENT_SLUG = {"registry": "rc", "orchestration": "oc"}
KEY_PROVIDER = {"registry": "registry", "orchestration": "orchestration"}
PLACEHOLDER_CHAT = {
    "model": "your-chat-model",
    "url": "https://your-llm-provider.com/v1/chat/completions",
}


class ContractError(RuntimeError):
    pass


class HelmRenderError(ContractError):
    pass


class OwnershipConflictError(ContractError):
    pass


@dataclass(frozen=True)
class Owner:
    kind: str
    installer: str = ""


@dataclass(frozen=True)
class ComponentPlan:
    component: str
    revision: str
    secret_name: str | None
    secret_values: dict
    values: dict


def new_revision():
    return "rev-" + secrets.token_hex(8)


def validate_component(component):
    if component not in COMPONENTS:
        raise ContractError(f"unknown component: {component}")


def secret_name(release, component, revision):
    validate_component(component)
    if not REVISION_RE.fullmatch(revision):
        raise ContractError(f"invalid llmRevision: {revision}")
    return f"{release}-{COMPONENT_SLUG[component]}-llm-keys-{revision}"


def secret_key(component, capability):
    validate_component(component)
    if capability not in CAPABILITIES:
        raise ContractError(f"unknown capability: {capability}")
    return f"{KEY_PROVIDER[component]}-llm-{capability}-api-key"


def _empty_capability():
    return {
        "provider": "openai_compatible",
        "model": "",
        "url": "",
        "existingSecret": "",
        "existingSecretKey": "",
    }


def _capability_values(model_config, *, secret_name_value, component, capability):
    if not model_config:
        return _empty_capability()
    model = str(model_config.get("model", "")).strip()
    url = str(model_config.get("url", "")).strip()
    api_key = str(model_config.get("api_key", "")).strip()
    if not model or not url or not api_key:
        raise ContractError(f"{component} {capability} requires model, url and api_key")
    return {
        "provider": str(model_config.get("provider", "openai_compatible")),
        "model": model,
        "url": url,
        "existingSecret": secret_name_value,
        "existingSecretKey": secret_key(component, capability),
    }


def _empty_a2at():
    return {
        "provider": "",
        "model": "",
        "baseUrl": "",
        "existingSecret": "",
        "existingSecretKey": "",
    }


def plan_components(release, components, config):
    plans = {}
    for component in components:
        validate_component(component)
        component_config = config.get(component) or {}
        revision = new_revision()
        name = secret_name(release, component, revision)
        values = {"llmRevision": revision, "llm": {}}
        secret_values = {}
        for capability in CAPABILITIES:
            model_config = component_config.get(capability)
            values["llm"][capability] = _capability_values(
                model_config, secret_name_value=name if model_config else "",
                component=component, capability=capability,
            )
            if model_config:
                secret_values[secret_key(component, capability)] = str(model_config["api_key"])
        if component == "orchestration":
            a2at = component_config.get("a2at")
            if a2at:
                model = str(a2at.get("model", "")).strip()
                base_url = str(a2at.get("base_url", "")).strip()
                api_key = str(a2at.get("api_key", "")).strip()
                if not model or not base_url or not api_key:
                    raise ContractError("orchestration a2at requires model, base_url and api_key")
                values["a2atLlm"] = {
                    "provider": "openai", "model": model, "baseUrl": base_url,
                    "existingSecret": name, "existingSecretKey": A2AT_SECRET_KEY,
                }
                secret_values[A2AT_SECRET_KEY] = api_key
            else:
                values["a2atLlm"] = _empty_a2at()
        plans[component] = ComponentPlan(component, revision, name, secret_values, values)
    return plans


def placeholder_plan_components(components):
    plans = {}
    for component in components:
        validate_component(component)
        values = {"llmRevision": "", "llm": {}}
        for capability in CAPABILITIES:
            values["llm"][capability] = _empty_capability()
        values["llm"]["chat"].update(PLACEHOLDER_CHAT)
        if component == "orchestration":
            values["a2atLlm"] = _empty_a2at()
        plans[component] = ComponentPlan(component, "", None, {}, values)
    return plans


def owner_labels():
    return {MANAGED_BY_LABEL: MANAGED_BY_VALUE}


def owner_metadata(installer, lifecycle=None):
    if installer not in ("online", "offline"):
        raise ContractError(f"invalid installer type: {installer}")
    annotations = {INSTALLER_ANNOTATION: installer}
    if lifecycle == DEPRECATED:
        annotations[LIFECYCLE_ANNOTATION] = DEPRECATED
    return {"labels": owner_labels(), "annotations": annotations}


def secret_document(namespace, name, values, installer, lifecycle=None):
    metadata = {"namespace": namespace, "name": name, **owner_metadata(installer, lifecycle)}
    return {
        "apiVersion": "v1",
        "kind": "Secret",
        "type": "Opaque",
        "metadata": metadata,
        "data": {key: base64.b64encode(str(value).encode()).decode() for key, value in values.items()},
    }


def serialize_values(values):
    return json.dumps(values, indent=2, sort_keys=True, ensure_ascii=False) + "\n"


def classify_owner(metadata):
    labels = (metadata or {}).get("labels") or {}
    annotations = (metadata or {}).get("annotations") or {}
    if labels.get(MANAGED_BY_LABEL) == MANAGED_BY_VALUE:
        return Owner("current", annotations.get(INSTALLER_ANNOTATION, "unknown"))
    return Owner("foreign")


def validate_helm_render(chart_dir, release, namespace, values_text, helm_bin="helm"):
    fd, path = tempfile.mkstemp(prefix="openan-values-", suffix=".json")
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(values_text)
        for command in (
            [helm_bin, "lint", str(chart_dir), "--namespace", namespace, "-f", path],
            [helm_bin, "template", release, str(chart_dir), "--namespace", namespace, "-f", path],
        ):
            result = subprocess.run(command, capture_output=True, text=True, encoding="utf-8")
            if result.returncode:
                raise HelmRenderError("Helm render validation failed: " + (result.stderr.strip() or result.stdout.strip()))
    finally:
        try:
            os.unlink(path)
        except FileNotFoundError:
            pass
```

Note: `test_secret_document_has_unified_ownership_and_base64_values` uses `owner_labels()` without installer argument and decodes base64 directly; `owner_metadata` keeps lifecycle in annotations only.

- [ ] **Step 4: Run shared contract tests**

Run: `python -m pytest tests/test_llm_contract.py -q`  
Expected: all tests PASS.

---

### Task 2: Ownership preflight, Secret apply, retirement, explicit cleanup and Helm gate

**Files:**
- Modify: `containerized/common/llm_contract.py`
- Test: `tests/test_llm_contract.py`

- [ ] **Step 1: Add failing tests using a stateful fake kubectl**

Add to `tests/test_llm_contract.py`:

```python
import base64
import json
import subprocess


class FakeKube:
    def __init__(self):
        self.objects = {}
        self.operations = []
        self.revision = 0

    def _cp(self, argv, code=0, out="", err=""):
        return subprocess.CompletedProcess(argv, code, out, err)

    def run(self, args, stdin=None):
        argv = ["kubectl", *args]
        if len(args) >= 3 and args[0] == "get" and args[1] in ("secret", "configmap"):
            kind = args[1]
            if "-l" in args:
                selector = args[args.index("-l") + 1]
                key_name, expected = selector.split("=", 1)
                items = []
                for (obj_kind, _name), obj in sorted(self.objects.items()):
                    if obj_kind != kind:
                        continue
                    labels = obj.get("metadata", {}).get("labels", {})
                    if labels.get(key_name) == expected:
                        items.append(obj)
                return self._cp(argv, 0, json.dumps({"items": items}))
            name = args[2]
            obj = self.objects.get((kind, name))
            joined = " ".join(args)
            if "-o json" in joined:
                return self._cp(argv, 0, json.dumps(obj) if obj else "")
            if "--ignore-not-found" in args:
                return self._cp(argv, 0, f"{kind}/{name}\n" if obj else "")
            if obj is None:
                return self._cp(argv, 1, "", "NotFound")
            if ".metadata.labels." in joined:
                key = joined.split(".metadata.labels.", 1)[1].split("}", 1)[0]
                return self._cp(argv, 0, obj["metadata"].get("labels", {}).get(key, ""))
            if ".metadata.resourceVersion" in joined:
                return self._cp(argv, 0, obj["metadata"].get("resourceVersion", ""))
        if len(args) >= 3 and args[0] in ("create", "replace") and args[1:3] == ["-f", "-"]:
            doc = json.loads(stdin)
            key = (doc["kind"].lower(), doc["metadata"]["name"])
            action = args[0]
            if action == "create" and key in self.objects:
                return self._cp(argv, 1, "", "AlreadyExists")
            self.revision += 1
            doc["metadata"]["resourceVersion"] = str(self.revision)
            self.objects[key] = doc
            self.operations.append((action, key))
            return self._cp(argv, 0, f"{key[0]}/{key[1]}\n")
        if len(args) >= 3 and args[0] == "patch":
            action_kind = args[1]
            doc_name = args[2]
            key = (action_kind, doc_name)
            if key not in self.objects:
                return self._cp(argv, 1, "", "NotFound")
            patch = json.loads(args[args.index("-p") + 1])
            metadata = patch.get("metadata", {})
            self.objects[key]["metadata"].setdefault("labels", {}).update(metadata.get("labels", {}))
            self.objects[key]["metadata"].setdefault("annotations", {}).update(metadata.get("annotations", {}))
            self.operations.append(("patch", key))
            return self._cp(argv, 0, "patched\n")
        if len(args) >= 3 and args[0] == "delete":
            key = (args[1], args[2])
            self.objects.pop(key, None)
            self.operations.append(("delete", key))
            return self._cp(argv, 0, "")
        raise AssertionError(f"unexpected kubectl call: {args}")


def test_preflight_rejects_foreign_secret_before_apply(monkeypatch):
    c = contract()
    kube = FakeKube()
    kube.objects[("secret", "openan-rc-llm-keys-rev-x")] = {
        "apiVersion": "v1", "kind": "Secret", "metadata": {
            "name": "openan-rc-llm-keys-rev-x", "namespace": "openan",
            "resourceVersion": "1", "labels": {}, "annotations": {},
        }, "data": {},
    }
    monkeypatch.setattr(c, "_kubectl_json", kube.run)
    with pytest.raises(c.OwnershipConflictError):
        c.preflight_secret_absent_or_owned("openan", "openan-rc-llm-keys-rev-x", "online")
    assert kube.operations == []


def test_apply_creates_only_new_secret_and_never_overwrites(monkeypatch):
    c = contract()
    kube = FakeKube()
    monkeypatch.setattr(c, "_kubectl_json", kube.run)
    doc = c.secret_document("openan", "openan-rc-llm-keys-rev-x", {"k": "v"}, "online")
    c.create_owned_secret("openan", doc)
    assert kube.operations == [("create", ("secret", "openan-rc-llm-keys-rev-x"))]
    with pytest.raises(c.OwnershipConflictError):
        c.create_owned_secret("openan", doc)


def test_retire_and_cleanup_only_deprecated_owned_resources(monkeypatch):
    c = contract()
    kube = FakeKube()
    kube.objects[("secret", "openan-rc-llm-keys-rev-old")] = {
        "apiVersion": "v1", "kind": "Secret", "metadata": {
            "name": "openan-rc-llm-keys-rev-old", "namespace": "openan",
            "resourceVersion": "1", **c.owner_metadata("online"),
        }, "data": {},
    }
    monkeypatch.setattr(c, "_kubectl_json", kube.run)
    c.mark_deprecated("secret", "openan", "openan-rc-llm-keys-rev-old")
    assert kube.objects[("secret", "openan-rc-llm-keys-rev-old")]["metadata"]["annotations"][
        c.LIFECYCLE_ANNOTATION] == c.DEPRECATED
    assert c.list_deprecated_owned("secret", "openan", "openan-rc-llm-keys-") == [
        "openan-rc-llm-keys-rev-old"]
```

- [ ] **Step 2: Run tests and observe failures for missing functions**

Run: `python -m pytest tests/test_llm_contract.py -q`  
Expected: failures for missing `_kubectl_json`, `preflight_secret_absent_or_owned`, `create_owned_secret`, `mark_deprecated`, `list_deprecated_owned`.

- [ ] **Step 3: Implement kubectl-backed operations and CLI helpers**

Append to `containerized/common/llm_contract.py`:

```python
def _kubectl_json(args, stdin=None):
    return subprocess.run(["kubectl", *args], input=stdin, capture_output=True, text=True)


def _get_json(kind, namespace, name):
    result = _kubectl_json(["get", kind, name, "-n", namespace, "--ignore-not-found", "-o", "json"])
    if result.returncode:
        raise ContractError(f"Could not read {kind} '{name}' in namespace '{namespace}'")
    if not result.stdout.strip():
        return None
    return json.loads(result.stdout)


def classify_resource(kind, namespace, name):
    document = _get_json(kind, namespace, name)
    if document is None:
        return None
    return document, classify_owner(document.get("metadata") or {})


def preflight_chart_configmap(namespace, release, name):
    found = classify_resource("configmap", namespace, name)
    if found is None:
        return
    document, _owner = found
    metadata = document.get("metadata") or {}
    labels = metadata.get("labels") or {}
    annotations = metadata.get("annotations") or {}
    if (labels.get("app.kubernetes.io/managed-by") != "Helm"
            or annotations.get("meta.helm.sh/release-name") != release
            or annotations.get("meta.helm.sh/release-namespace") != namespace):
        raise OwnershipConflictError(
            f"ConfigMap '{name}' in namespace '{namespace}' is not owned by Helm release '{release}'"
        )


def preflight_secret_absent_or_owned(namespace, name, installer, *, allow_deprecated=False):
    found = classify_resource("secret", namespace, name)
    if found is None:
        return
    document, owner = found
    if owner.kind != "current":
        raise OwnershipConflictError(
            f"Secret '{name}' in namespace '{namespace}' is not owned by openan-installer; "
            "migrate legacy ownership or remove it before retrying"
        )
    if owner.installer != installer:
        raise OwnershipConflictError(
            f"Secret '{name}' in namespace '{namespace}' belongs to installer '{owner.installer}'"
        )
    if not allow_deprecated and document.get("metadata", {}).get("annotations", {}).get(
            LIFECYCLE_ANNOTATION) == DEPRECATED:
        raise OwnershipConflictError(f"Secret '{name}' is deprecated; choose a new llmRevision")


def create_owned_secret(namespace, document):
    name = document["metadata"]["name"]
    found = classify_resource("secret", namespace, name)
    if found is not None:
        _document, owner = found
        raise OwnershipConflictError(
            f"Secret '{name}' already exists with owner kind '{owner.kind}'; revisioned creation never overwrites"
        )
    result = _kubectl_json(["create", "-f", "-"], stdin=json.dumps(document))
    if result.returncode:
        raise ContractError(
            f"Creating Secret '{name}' failed; inspect Kubernetes status without exposing credentials"
        )


def mark_deprecated(kind, namespace, name):
    found = classify_resource(kind, namespace, name)
    if found is None:
        return
    _document, owner = found
    if owner.kind != "current":
        return
    patch = {"metadata": {"annotations": {LIFECYCLE_ANNOTATION: DEPRECATED}}}
    result = _kubectl_json(
        ["patch", kind, name, "-n", namespace, "--type", "merge", "-p", json.dumps(patch)]
    )
    if result.returncode:
        raise ContractError(f"Could not mark deprecated {kind}/{name}")


def list_deprecated_owned(kind, namespace, name_prefix):
    result = _kubectl_json([
        "get", kind, "-n", namespace,
        "-l", f"{MANAGED_BY_LABEL}={MANAGED_BY_VALUE}",
        "-o", "json",
    ])
    if result.returncode:
        raise ContractError(f"Could not list {kind} in namespace '{namespace}'")
    documents = json.loads(result.stdout or "{}").get("items", [])
    names = []
    for document in documents:
        metadata = document.get("metadata") or {}
        name = metadata.get("name", "")
        if not name.startswith(name_prefix):
            continue
        if classify_owner(metadata).kind != "current":
            continue
        if (metadata.get("annotations") or {}).get(LIFECYCLE_ANNOTATION) != DEPRECATED:
            continue
        names.append(name)
    return sorted(names)


def delete_owned_resource(kind, namespace, name):
    found = classify_resource(kind, namespace, name)
    if found is None:
        return
    _document, owner = found
    if owner.kind != "current":
        raise OwnershipConflictError(f"Refusing to delete non-owned {kind}/{name}")
    result = _kubectl_json(["delete", kind, name, "-n", namespace, "--ignore-not-found"])
    if result.returncode:
        raise ContractError(f"Failed to delete {kind}/{name}")


def retire_values_resources(namespace, release, values):
    for component in COMPONENTS:
        component_values = values.get(component) or {}
        current = (component_values.get("llm") or {}).get("chat", {}).get("existingSecret")
        prefix = f"{release}-{COMPONENT_SLUG[component]}-llm-keys-"
        for name in sorted(set(_owned_names("secret", namespace, prefix))):
            if name != current:
                mark_deprecated("secret", namespace, name)


def _owned_names(kind, namespace, name_prefix):
    result = _kubectl_json([
        "get", kind, "-n", namespace, "-l", f"{MANAGED_BY_LABEL}={MANAGED_BY_VALUE}", "-o", "json"
    ])
    if result.returncode:
        raise ContractError(f"Could not list {kind} in namespace '{namespace}'")
    names = []
    for document in json.loads(result.stdout or "{}").get("items", []):
        metadata = document.get("metadata") or {}
        name = metadata.get("name", "")
        if name.startswith(name_prefix) and classify_owner(metadata).kind == "current":
            names.append(name)
    return sorted(names)
```

Append to `containerized/common/llm_contract.py`:

```python
def main(argv=None):
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command", required=True)

    retire = sub.add_parser("retire")
    retire.add_argument("--namespace", required=True)
    retire.add_argument("--release", required=True)
    retire.add_argument("--values", required=True, type=Path)

    cleanup = sub.add_parser("cleanup")
    cleanup.add_argument("--namespace", required=True)
    cleanup.add_argument("--release", required=True)
    cleanup.add_argument("--dry-run", action="store_true")

    args = parser.parse_args(argv)
    if args.command == "retire":
        values = json.loads(args.values.read_text(encoding="utf-8"))
        retire_values_resources(args.namespace, args.release, values)
        return 0
    if args.command == "cleanup":
        for component in COMPONENTS:
            prefix = f"{args.release}-{COMPONENT_SLUG[component]}-llm-keys-"
            for name in list_deprecated_owned("secret", args.namespace, prefix):
                print(f"cleanup {args.namespace}/secret/{name}")
                if not args.dry_run:
                    delete_owned_resource("secret", args.namespace, name)
        return 0
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
```

- [ ] **Step 4: Run tests**

Run: `python -m pytest tests/test_llm_contract.py -q`  
Expected: all PASS.

---

### Task 3: Align online and offline Chart contracts

**Files:**
- Modify: `containerized/online-install/openan-chart/values.yaml`
- Modify: `containerized/online-install/openan-chart/templates/validate.yaml`
- Modify: `containerized/online-install/openan-chart/templates/registry-center/models.yaml`
- Modify: `containerized/online-install/openan-chart/templates/orchestration-center/models.yaml`
- Modify: `containerized/offline-install/chart/values.yaml`
- Modify: `containerized/offline-install/chart/templates/registry-center/models.yaml`
- Modify: `containerized/offline-install/chart/templates/registry-center/deployment.yaml`
- Modify: `containerized/offline-install/chart/templates/registry-center/configmap.yaml`
- Modify: `containerized/offline-install/chart/templates/orchestration-center/configmap.yaml`
- Modify: `containerized/offline-install/chart/templates/orchestration-center/deployment.yaml`
- Modify: `containerized/offline-install/chart/templates/orchestration-center/models.yaml`
- Modify: `containerized/offline-install/chart/templates/orchestration-center/retrieval-validation.yaml`
- Create: `tests/test_llm_chart_contract.py`

- [ ] **Step 1: Write failing Helm render tests**

```python
# tests/test_llm_chart_contract.py
from pathlib import Path
import subprocess
import yaml
import pytest

ROOT = Path(__file__).resolve().parents[1]
HELM = __import__("os").environ.get("HELM_BIN") or __import__("shutil").which("helm")


def helm_template(chart, values):
    if not HELM:
        pytest.skip("Set HELM_BIN")
    args = [HELM, "template", "openan", str(chart), "--namespace", "openan"]
    for key, value in values.items():
        if value == "":
            args += ["--set", f"{key}="]
        else:
            args += ["--set", f"{key}={value}"]
    result = subprocess.run(args, capture_output=True, text=True, encoding="utf-8")
    assert result.returncode == 0, result.stderr
    return {d["metadata"]["name"]: d for d in yaml.safe_load_all(result.stdout) if d}


@pytest.mark.parametrize("chart", [
    ROOT / "containerized/online-install/openan-chart",
    ROOT / "containerized/offline-install/chart",
])
def test_optional_defaults_are_empty_and_revision_string_is_safe(chart):
    settings = {
        "registry.enabled": "true", "registry.image.tag": "t",
        "registry.runtimeSecret": "rc-runtime", "registry.credentialSecret": "rc-cred",
        "registry.modelsConfigMap": "custom-models",
        "registry.llmRevision": "123456",
        "orchestration.enabled": "false", "frontend.enabled": "false",
        "database.bundled": "true", "database.existingSecret": "db",
        "registry.signing.mode": "off",
        "registry.llm.chat.model": "m", "registry.llm.chat.url": "https://x",
        "registry.llm.embed.model": "", "registry.llm.embed.url": "",
        "registry.llm.rerank.model": "", "registry.llm.rerank.url": "",
    }
    docs = helm_template(chart, settings)
    assert "registry-center-models" not in docs
    dep = docs["registry-center"]
    volumes = {v["name"]: v for v in dep["spec"]["template"]["spec"]["volumes"]}
    assert volumes["models"]["configMap"]["name"] == "custom-models"
    assert dep["spec"]["template"]["metadata"]["annotations"]["checksum/llm"]


def test_offline_legacy_llm_env_removed_and_a2at_wired():
    chart = ROOT / "containerized/offline-install/chart"
    settings = {
        "registry.enabled": "true", "registry.image.tag": "t",
        "registry.runtimeSecret": "rc-runtime", "registry.credentialSecret": "rc-cred",
        "registry.modelsConfigMap": "models", "registry.llmRevision": "rev-x",
        "orchestration.enabled": "true", "orchestration.image.tag": "t",
        "orchestration.modelsConfigMap": "oc-models", "orchestration.runtimeSecret": "oc-runtime",
        "orchestration.admin.existingSecret": "oc-admin",
        "orchestration.llmRevision": "rev-y",
        "orchestration.a2atLlm.model": "a2at",
        "orchestration.a2atLlm.baseUrl": "https://a2at",
        "orchestration.a2atLlm.existingSecret": "oc-llm-keys",
        "frontend.enabled": "false", "database.bundled": "true",
        "database.existingSecret": "db",
    }
    docs = helm_template(chart, settings)
    rc_conf = docs["registry-center-config"]["data"]
    assert "LLM_CHAT_MODEL" not in rc_conf
    oc_conf = docs["orchestration-center-config"]["data"]
    assert oc_conf["A2AT_LLM_MODEL"] == "a2at"
    env = docs["orchestration-center"]["spec"]["template"]["spec"]["containers"][0]["env"]
    ref = next(e for e in env if e["name"] == "A2AT_LLM_API_KEY")["valueFrom"]["secretKeyRef"]
    assert ref == {"name": "oc-llm-keys", "key": "orchestration-a2at-api-key"}
```

- [ ] **Step 2: Run tests and verify failures**

Run: `HELM_BIN=<helm> python -m pytest tests/test_llm_chart_contract.py -q`  
Expected: failures for missing registry `modelsConfigMap` support in offline Chart, legacy env still present, missing A2AT, missing checksum/llm, default optional models nonempty.

- [ ] **Step 3: Modify both Charts**

Apply these exact changes:

1. In both `values.yaml` optional embed/rerank defaults:
```yaml
registry:
  llm:
    chat:
      model: "your-chat-model"
      url: "https://your-llm-provider.com/v1/chat/completions"
    embed:
      model: ""
      url: ""
    rerank:
      model: ""
      url: ""
```
Keep existing `existingSecret`, `existingSecretKey`, `apiKey` fields; ensure `llmRevision: ""` exists in both `registry` and `orchestration` and `a2atLlm` has `existingSecret`/`existingSecretKey` in offline Chart (copy online structure).
2. Charts templates string-quote model/url/provider fields:
```yaml
# models.yaml templates
provider: {{ default "openai_compatible" $model.provider | quote }}
model: {{ $model.model | quote }}
url: {{ $model.url | quote }}
```
Registry template also uses exact quote form and wraps rendering in `{{- with .Values.registry.llm.chat.model }}` / capability conditions, and supports:
```yaml
{{- if and .Values.registry.enabled (not .Values.registry.modelsConfigMap) }}
```
3. Offline registry `deployment.yaml` add model volume name dynamic and checksum annotations:
```yaml
metadata:
  annotations:
    checksum/models: {{ include (print $.Template.BasePath "/registry-center/models.yaml") . | sha256sum }}
    checksum/llm: {{ default "" .Values.registry.llmRevision | toString | sha256sum }}
# existing deployment metadata/labels/spec remain unchanged
volumes:
- name: models
  configMap:
    name: {{ default "registry-center-models" .Values.registry.modelsConfigMap }}
```
Add same `checksum/llm` annotation in offline orchestration Deployment. Online deployments already have checksum annotations; change `default "" $c.llmRevision | sha256sum` to `default "" $c.llmRevision | toString | sha256sum`.
4. Remove lines emitting `LLM_CHAT_MODEL`, `LLM_CHAT_URL`, `LLM_EMBED_MODEL`, `LLM_EMBED_URL`, `LLM_RERANK_MODEL`, `LLM_RERANK_URL` from offline `registry-center/configmap.yaml` and `orchestration-center/configmap.yaml`.
5. Add A2AT config values to offline `orchestration-center/configmap.yaml` copied from online `configmap.yaml`:
```yaml
{{- with .Values.orchestration.a2atLlm.provider }}
A2AT_LLM_PROVIDER: {{ . | quote }}
{{- end }}
{{- with .Values.orchestration.a2atLlm.model }}
A2AT_LLM_MODEL: {{ . | quote }}
{{- end }}
{{- with .Values.orchestration.a2atLlm.baseUrl }}
A2AT_LLM_BASE_URL: {{ . | quote }}
{{- end }}
```
6. Offline orchestration Deployment env condition align with online:
```yaml
{{- range $cap, $model := .Values.orchestration.llm }}
{{- if or $model.existingSecret $model.apiKey }}
- name: LLM_{{ upper $cap }}_API_KEY
  valueFrom:
    secretKeyRef:
      name: {{ default "orchestration-center-secret" $model.existingSecret }}
      key: {{ ternary $model.existingSecretKey (printf "llm-%s-api-key" $cap) (not (empty $model.existingSecret)) }}
{{- end }}
{{- end }}
{{- if .Values.orchestration.a2atLlm.existingSecret }}
- name: A2AT_LLM_API_KEY
  valueFrom:
    secretKeyRef:
      name: {{ .Values.orchestration.a2atLlm.existingSecret }}
      key: {{ .Values.orchestration.a2atLlm.existingSecretKey }}
{{- end }}
```
7. Add `a2atLlm.existingSecretKey` validation to offline validation template using the same message as online: `orchestration.a2atLlm.existingSecretKey is required when existingSecret is set`.

- [ ] **Step 4: Run chart tests**

Run: `HELM_BIN=<helm> python -m pytest tests/test_llm_chart_contract.py tests/test_deployment_contract.py tests/test_offline_chart_contract.py -q`  
Expected: PASS (skip Helm-dependent tests if Helm unavailable, but run with Helm in CI).

---

### Task 4: Online wizard integration: plan, Helm gate, ownership preflight, keep/clear

**Files:**
- Modify: `containerized/online-install/configure.py`
- Modify: `containerized/online-install/install.sh`
- Modify: `tests/test_online_llm_rerun.py`
- Modify: `tests/test_review_remediation.py`

- [ ] **Step 1: Write failing tests for online execution order and semantics**

Add tests to `tests/test_online_llm_rerun.py`:

```python
def test_online_rerun_uses_revisioned_secret_and_chart_models(tmp_path, monkeypatch):
    module = wizard()
    kube = FakeKubernetes()
    validate_calls = []
    real_validate = module.llm_contract.validate_helm_render
    def fake_validate(chart, release, namespace, values_text, helm_bin="helm"):
        validate_calls.append((chart, release, namespace, values_text))
    monkeypatch.setattr(module.llm_contract, "validate_helm_render", fake_validate)
    t.core_configure_run(module, monkeypatch, kube, tmp_path / "v1.json", "m1", "k1")
    values = json.loads((tmp_path / "v1.json").read_text(encoding="utf-8"))
    revision = values["registry"]["llmRevision"]
    assert revision.startswith("rev-")
    secret_name = values["registry"]["llm"]["chat"]["existingSecret"]
    assert secret_name == f"openan-rc-llm-keys-{revision}"
    assert ("secret", secret_name) in kube.objects
    assert "modelsConfigMap" not in values["registry"] or not values["registry"]["modelsConfigMap"]
    assert values["registry"]["llm"]["embed"] == {
        "provider": "openai_compatible", "model": "", "url": "",
        "existingSecret": "", "existingSecretKey": "",
    }
    assert validate_calls and values["registry"]["llm"]["chat"]["model"] == "m1"


def test_online_rerun_keep_preserves_existing_llm_without_new_secret(tmp_path, monkeypatch):
    module = wizard()
    kube = FakeKubernetes()
    first = tmp_path / "v1.json"
    configure_core_run(module, monkeypatch, kube, first, "m1", "k1", mode="now")
    first_values = json.loads(first.read_text(encoding="utf-8"))
    kube.operations.clear()
    second = tmp_path / "v2.json"
    configure_core_run(module, monkeypatch, kube, second, "ignored", "ignored",
                       mode="keep", previous_values=first_values)
    second_values = json.loads(second.read_text(encoding="utf-8"))
    assert second_values["registry"]["llmRevision"] == first_values["registry"]["llmRevision"]
    assert second_values["registry"]["llm"]["chat"]["existingSecret"] == \
        first_values["registry"]["llm"]["chat"]["existingSecret"]
    assert not any(op[0] == "create" and "llm-keys" in op[2] for op in kube.operations)
```

Define `configure_core_run(..., mode="now", previous_values=None)` in the test file with the existing `FakeKubernetes` mocks, calling `module.configure(..., previous_values=previous_values)` and mapping the `"Configure LLM now"` choice to `mode`:

```python
def configure_core_run(module, monkeypatch, kube, output, model, api_key, *,
                       mode="now", previous_values=None):
    choices = {
        "components": "all", "frontend image": "workflow-designer",
        "Database": "in-cluster", "Database backend": "postgresql",
        "Configure LLM now": mode,
        "Use same LLM for orchestration": "yes",
        "Registry signing material": "auto",
        "Enable HTTPS with self-signed certificates": "no",
    }
    asks = iter(["v1.0.0", "v1.0.0", model, "https://llm.example/v1/chat/completions"])
    secrets = iter([api_key, "PgSecret9!", "AdminPassw0rd!xy"])
    optional = iter(["", "", ""])
    monkeypatch.setattr(module, "_kubectl_json", kube.kubectl_json)
    monkeypatch.setattr(module.subprocess, "run", fake_subprocess)
    monkeypatch.setattr(module, "choose", lambda label, options, default: choices[label])
    monkeypatch.setattr(module, "ask", lambda *args, **kwargs: next(asks))
    monkeypatch.setattr(module, "ask_optional", lambda *args, **kwargs: next(optional))
    monkeypatch.setattr(module, "secret_input", lambda *args, **kwargs: next(secrets))
    monkeypatch.setattr(module, "probe_llm", lambda *args, **kwargs: True)
    monkeypatch.setattr(module, "has_default_storageclass", lambda: True)
    module.configure("openan", "openan", output, tag="tested",
                     previous_values=previous_values)
```

Add test that Helm validation failure happens before secret creation:

```python
def test_online_helm_render_failure_has_no_secret_side_effects(tmp_path, monkeypatch):
    module = wizard()
    kube = FakeKubernetes()
    def fail_render(*args, **kwargs):
        raise module.llm_contract.HelmRenderError("synthetic helm failure")
    monkeypatch.setattr(module.llm_contract, "validate_helm_render", fail_render)
    with pytest.raises(module.llm_contract.HelmRenderError):
        t.core_configure_run(module, monkeypatch, kube, tmp_path / "values.json", "m", "k")
    assert kube.operations == []
```

- [ ] **Step 2: Run tests and verify failures**

Run: `python -m pytest tests/test_online_llm_rerun.py -q`  
Expected: new tests fail because wizard still uses stable secret names, external model ConfigMap, creates secrets before validation, and lacks keep mode.

- [ ] **Step 3: Refactor `configure.py` into prepare/validate/apply phases**

Concrete changes:

1. Import shared module:
```python
from pathlib import Path
import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "common"))
import llm_contract
```
2. Replace `create_secret/create_configmap/llm_key_secret_name/llm_key_secret_entry/A2AT_LLM_SECRET_KEY` ownership logic with shared module `secret_document`, `plan_components`, `placeholder_plan_components`, `validate_helm_render`, `preflight_secret_absent_or_owned`, `preflight_chart_configmap`.
3. Step 4 produce an in-memory `llm_config` dict instead of creating resources:
```python
llm_config = {}
for component in enabled:
    component_config = dict(llm[component])
    if component == "orchestration" and a2at:
        component_config["a2at"] = a2at
    llm_config[component] = component_config
```
`choose("Configure LLM now", ["now", "keep", "clear"], default_for_mode)` use default `"keep"` when a Helm release exists (via `helm get values`/existing generated values in install.sh handoff) and `"now"` for fresh interactive.
4. Build all Secret documents and values in memory before applying:
   - database/admin/runtime/credential/TLS secret docs (existing helper returns doc instead of creating),
   - `llm_plans = llm_contract.plan_components(release, enabled, llm_config)` for configure; `placeholder_plan_components` for skip/clear.
   - values dict includes `registry.llm`, `registry.llmRevision`, `orchestration.llm`, `orchestration.llmRevision`, `orchestration.a2atLlm` from plans; remove `modelsConfigMap` for wizard-created config; keep `modelsConfigMap: ""`.
5. Before any `kubectl` create:
```python
values_text = llm_contract.serialize_values(values)
llm_contract.validate_helm_render(
    Path(__file__).resolve().parent / "openan-chart",
    release, namespace, values_text,
)
expected_chart_configmaps = [
    "registry-center-models" if "registry" in enabled else None,
    "orchestration-center-models" if "orchestration" in enabled else None,
]
for name in (n for n in expected_chart_configmaps if n):
    llm_contract.preflight_chart_configmap(namespace, release, name)
for name in expected_installer_secrets:
    llm_contract.preflight_secret_absent_or_owned(namespace, name, "online")
```
6. Apply new LLM Secret documents only with `llm_contract.create_owned_secret`; apply ordinary secrets with existing helpers but only after preflight. Keep old helper refusal behavior for ordinary secrets, but new revision names mean no conflict.
7. Write values after successful validation/apply via existing exclusive output; for `keep` mode, read previous values from `--previous-values` file passed by install.sh (`helm get values` nonsecret output) and preserve `registry.llm*`, `orchestration.llm*`, `registry.llmRevision`, `orchestration.llmRevision`, `a2atLlm`; do not create new LLM secrets.
8. `install.sh` passes previous release values only if release exists:
```bash
PREV_VALUES=""
if helm status "$RELEASE" -n "$NAMESPACE" >/dev/null 2>&1; then
    PREV_VALUES="$PWD/.previous-values.json"
    helm get values "$RELEASE" -n "$NAMESPACE" -o json > "$PREV_VALUES"
    chmod 600 "$PREV_VALUES"
fi
python3 "$SCRIPT_DIR/configure.py" "${CONFIGURE_ARGS[@]}" ${PREV_VALUES:+--previous-values "$PREV_VALUES"}
```
Delete temp previous values after configure; values file is non-secret.
9. After successful Helm upgrade in `install.sh`, invoke retirement:
```bash
python3 "$SCRIPT_DIR/../common/llm_contract.py" retire \
  --namespace "$NAMESPACE" --release "$RELEASE" --values "$VALUES"
```
On success only; failures printed as warning.

- [ ] **Step 4: Run online tests**

Run: `python -m pytest tests/test_online_llm_rerun.py tests/test_review_remediation.py -q`  
Expected: PASS; update any existing monkeypatch signatures to accept additional arguments.

---

### Task 5: Offline installer full LLM capabilities and shared contract integration

**Files:**
- Modify: `containerized/offline-install/config.env.example`
- Modify: `containerized/offline-install/scripts/install.sh`
- Modify: `containerized/offline-install/scripts/lib/common.sh`
- Modify: `containerized/offline-install/build/build-offline.sh`
- Modify: `containerized/offline-install/QUICKSTART.md`
- Modify: `containerized/offline-install/README.md`
- Modify: `tests/test_offline_install_llm_contract.py` (create)

- [ ] **Step 1: Write failing offline contract tests**

Create `tests/test_offline_install_llm_contract.py`:

```python
from pathlib import Path
import importlib.util

ROOT = Path(__file__).resolve().parents[1]


def test_offline_bundle_copies_shared_module():
    text = (ROOT / "containerized/offline-install/build/build-offline.sh").read_text(encoding="utf-8")
    assert "containerized/common/llm_contract.py" in text
    assert "$BUNDLE/scripts/lib/llm_contract.py" in text


def test_offline_install_exposes_full_capabilities_and_mode():
    text = (ROOT / "containerized/offline-install/scripts/install.sh").read_text(encoding="utf-8")
    for key in (
        "REGISTRY_EMBED_MODEL", "REGISTRY_EMBED_URL", "REGISTRY_EMBED_APIKEY",
        "REGISTRY_RERANK_MODEL", "REGISTRY_RERANK_URL", "REGISTRY_RERANK_APIKEY",
        "ORCH_EMBED_MODEL", "ORCH_EMBED_URL", "ORCH_EMBED_APIKEY",
        "ORCH_RERANK_MODEL", "ORCH_RERANK_URL", "ORCH_RERANK_APIKEY",
        "ORCH_A2AT_MODEL", "ORCH_A2AT_BASE_URL", "ORCH_A2AT_APIKEY",
        "LLM_MODE",
    ):
        assert key in text
    assert "registry-center-config" not in text or "LLM_CHAT_MODEL" not in text


def test_offline_install_uses_shared_serializer_and_preflight():
    text = (ROOT / "containerized/offline-install/scripts/install.sh").read_text(encoding="utf-8")
    assert "llm_contract.py" in text
    assert "serialize_values" in text
    assert "validate_helm_render" in text
    assert "create_owned_secret" in text
    assert "preflight_secret_absent_or_owned" in text
```

- [ ] **Step 2: Run tests and verify failures**

Run: `python -m pytest tests/test_offline_install_llm_contract.py -q`  
Expected: failures for missing bundle copy, missing config keys, missing shared calls.

- [ ] **Step 3: Update offline config/prompts and values generation**

Exact changes:

1. Append new variables to `config.env.example` and default initialization in `scripts/install.sh`; update `scripts/lib/common.sh` config persistence to include all new fields and `LLM_MODE`.
2. Add interactive prompts in `scripts/install.sh` after existing chat prompts:
   - ask `Configure / Keep / Clear LLM` when existing release detected; default keep;
   - ask registry embed/rerank model/url/API key; orchestration embed/rerank model/url/API key; orchestration A2AT model/base URL/API key; all optional empty skip.
3. Resolve config into JSON passed to Python via stdin (never command-line arguments for API keys):
```bash
LLM_CONFIG_JSON="$(python3 - <<'PY'
import json, os
component_env = {
    "registry": "REGISTRY",
    "orchestration": "ORCH",
}
fields = {}
for component, prefix in component_env.items():
    capabilities = {}
    for capability in ("chat", "embed", "rerank"):
        suffix = capability.upper()
        model = os.environ.get(f"{prefix}_{suffix}_MODEL", "")
        url = os.environ.get(f"{prefix}_{suffix}_URL", "")
        api_key = os.environ.get(f"{prefix}_{suffix}_APIKEY", "")
        capabilities[capability] = (
            {"model": model, "url": url, "api_key": api_key}
            if model or url or api_key else None
        )
    if component == "orchestration":
        model = os.environ.get("ORCH_A2AT_MODEL", "")
        base_url = os.environ.get("ORCH_A2AT_BASE_URL", "")
        api_key = os.environ.get("ORCH_A2AT_APIKEY", "")
        capabilities["a2at"] = (
            {"model": model, "base_url": base_url, "api_key": api_key}
            if model or base_url or api_key else None
        )
    fields[component] = capabilities
print(json.dumps(fields))
PY
)"
```
Use a helper Python invocation in `scripts/lib/common.sh` to build all maps and call `llm_contract.plan_components`, `serialize_values`, `validate_helm_render`, `preflight_chart_configmap`, `preflight_secret_absent_or_owned`, `create_owned_secret`; emit resulting values JSON to `config.values.yaml` only after all gates pass. Keep values file mode 0600.
4. For `LLM_MODE=keep`, read existing Helm release values (`helm get values openan -n ... -o json`) or migration handoff, preserve `registry.llm*`/`orchestration.llm*`/`llmRevision`/`a2atLlm`; do not create new secrets/values changes. For `LLM_MODE=clear` use `placeholder_plan_components`.
5. Update bundle build script after `cp -r "$OFFLINE_SRC/scripts" "$BUNDLE/scripts"`:
```bash
mkdir -p "$BUNDLE/scripts/lib"
cp "$REPO_ROOT/containerized/common/llm_contract.py" "$BUNDLE/scripts/lib/llm_contract.py"
```
```bash
export BUNDLE_DIR="$BUNDLE_DIR"
python3 - <<'PY'
import importlib.util
import os
from pathlib import Path
path = Path(os.environ["BUNDLE_DIR"]) / "scripts" / "lib" / "llm_contract.py"
spec = importlib.util.spec_from_file_location("llm_contract", path)
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
assert module.REVISION_RE.fullmatch(module.new_revision())
PY
```
6. After successful Helm upgrade in offline `scripts/install.sh`, call shared retirement command with `$VALUES`:
```bash
python3 "$BUNDLE_DIR/scripts/lib/llm_contract.py" retire \
  --namespace "$K8S_NAMESPACE" --release openan --values "$VALUES" || log_warn "retire warning"
```

- [ ] **Step 4: Run offline contract and chart tests**

Run: `python -m pytest tests/test_offline_install_llm_contract.py tests/test_offline_chart_contract.py tests/test_llm_chart_contract.py -q`  
Expected: PASS.

---

### Task 6: One-time legacy migration and handoff

**Files:**
- Modify: `containerized/common/llm_contract.py`
- Create: `tests/test_llm_migration.py`
- Modify: `containerized/online-install/configure.py`
- Modify: `containerized/offline-install/scripts/install.sh`

- [ ] **Step 1: Write failing migration tests**

Create `tests/test_llm_migration.py`:

```python
import base64
import json
import subprocess
from pathlib import Path
import importlib.util
import pytest

ROOT = Path(__file__).resolve().parents[1]


def contract():
    path = ROOT / "containerized/common/llm_contract.py"
    spec = importlib.util.spec_from_file_location("llm_contract_migration", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_migrate_legacy_dry_run_lists_and_does_not_mutate(monkeypatch, tmp_path):
    c = contract()
    calls = []
    def fake(args, stdin=None):
        calls.append(args)
        if args[0] == "get" and args[1] == "secret" and "--ignore-not-found" not in args:
            name = args[2]
            if name == "openan-llm-keys":
                return subprocess.CompletedProcess(args, 0, json.dumps({
                    "apiVersion": "v1", "kind": "Secret",
                    "metadata": {"name": name, "namespace": "openan",
                                 "labels": {"openan-offline-installer": "true"},
                                 "annotations": {}, "resourceVersion": "1"},
                    "data": {"registry-chat": base64.b64encode(b"old-key").decode()},
                }), "")
        if args[0] == "get" and args[1] == "secret":
            return subprocess.CompletedProcess(args, 0, "", "")
        return subprocess.CompletedProcess(args, 0, "", "")
    monkeypatch.setattr(c, "_kubectl_json", fake)
    plan = c.migrate_legacy_plan("openan", "openan", legacy_labels_only=True)
    assert plan["legacy_secrets"] == ["openan-llm-keys"]
    assert not any(call[0] in ("create", "patch") for call in calls)


def test_handoff_contains_references_not_secret_values(tmp_path, monkeypatch):
    c = contract()
    handoff = tmp_path / "handoff.json"
    c.write_handoff(handoff, {
        "namespace": "openan", "release": "openan",
        "registry": {"llmRevision": "rev-0123456789abcdef",
                     "secret": "openan-rc-llm-keys-rev-0123456789abcdef",
                     "models": {"chat": {"model": "m", "url": "https://x"}}},
    })
    text = handoff.read_text(encoding="utf-8")
    assert "old-key" not in text and "api_key" not in text
    assert oct(handoff.stat().st_mode & 0o777) == "0o600"
```

- [ ] **Step 2: Run tests and verify failures**

Run: `python -m pytest tests/test_llm_migration.py -q`  
Expected: failures for missing migration functions.

- [ ] **Step 3: Implement migration command and handoff consumption**

Add to `llm_contract.py`:

```python
LEGACY_LABELS = {
    "openan-online-installer": "online",
    "openan-offline-installer": "offline",
}
LEGACY_LLM_SECRET = "openan-llm-keys"


def _kubectl_get_json(kind, namespace, name):
    result = _kubectl_json(["get", kind, name, "-n", namespace, "-o", "json"])
    if result.returncode:
        return None
    return json.loads(result.stdout)


def migrate_legacy_plan(release, namespace, *, legacy_labels_only=True):
    secrets = []
    for name in (LEGACY_LLM_SECRET,):
        document = _kubectl_get_json("secret", namespace, name)
        if not document:
            continue
        metadata = document.get("metadata") or {}
        labels = metadata.get("labels") or {}
        if legacy_labels_only and not any(k in labels for k in LEGACY_LABELS):
            continue
        secrets.append({"name": name, "kind": "secret", "legacy_labels": {
            k: v for k, v in labels.items() if k in LEGACY_LABELS}})
    return {"legacy_secrets": [s["name"] for s in secrets], "items": secrets}


def _current_release_values(namespace, release):
    result = subprocess.run(
        ["helm", "get", "values", release, "-n", namespace, "-o", "json"],
        capture_output=True, text=True, encoding="utf-8",
    )
    if result.returncode:
        return {}
    return json.loads(result.stdout or "{}")


def _model_pair_from_text(text):
    model = ""
    url = ""
    in_chat = False
    for line in text.splitlines():
        stripped = line.strip()
        if stripped == "chat:":
            in_chat = True
            continue
        if in_chat and stripped and not stripped.startswith("#"):
            if stripped.startswith("model:"):
                model = stripped.split(":", 1)[1].strip().strip('"')
            elif stripped.startswith("url:"):
                url = stripped.split(":", 1)[1].strip().strip('"')
            elif stripped.endswith(":") and not stripped.startswith("api_key_env"):
                break
    return model, url


def _legacy_model_pair(namespace, release, component, release_values):
    component_values = release_values.get(component) or {}
    model_config = (component_values.get("llm") or {}).get("chat") or {}
    model = str(model_config.get("model", "")).strip()
    url = str(model_config.get("url", "")).strip()
    if model and url:
        return model, url
    configmap_name = component_values.get("modelsConfigMap")
    if configmap_name:
        document = _kubectl_get_json("configmap", namespace, configmap_name)
        if document:
            return _model_pair_from_text((document.get("data") or {}).get("models.yaml", ""))
    return "", ""


def _legacy_llm_keys(namespace, release, installer):
    result = {}
    if installer == "offline":
        document = _kubectl_get_json("secret", namespace, LEGACY_LLM_SECRET)
        if document:
            data = {k: base64.b64decode(v).decode() for k, v in (document.get("data") or {}).items()}
            if data.get("registry-chat"):
                result["registry"] = data["registry-chat"]
            if data.get("orch-chat"):
                result["orchestration"] = data["orch-chat"]
        return result
    for component in COMPONENTS:
        name = f"{release}-{COMPONENT_SLUG[component]}-runtime"
        document = _kubectl_get_json("secret", namespace, name)
        if not document:
            continue
        data = {k: base64.b64decode(v).decode() for k, v in (document.get("data") or {}).items()}
        if data.get("LLM_CHAT_API_KEY"):
            result[component] = data["LLM_CHAT_API_KEY"]
    return result


def _adopt_legacy_ownership(namespace, installer):
    legacy_label = "openan-offline-installer" if installer == "offline" else "openan-online-installer"
    for kind in ("secret", "configmap"):
        result = _kubectl_json(["get", kind, "-n", namespace, "-l", f"{legacy_label}=true", "-o", "json"])
        if result.returncode:
            continue
        for document in json.loads(result.stdout or "{}").get("items", []):
            metadata = document.get("metadata") or {}
            name = metadata.get("name", "")
            annotations = {INSTALLER_ANNOTATION: installer}
            labels = {MANAGED_BY_LABEL: MANAGED_BY_VALUE}
            patch = {"metadata": {"labels": labels, "annotations": annotations}}
            _kubectl_json(
                ["patch", kind, name, "-n", namespace, "--type", "merge", "-p", json.dumps(patch)]
            )


def migrate_legacy_apply(release, namespace, installer, handoff_path, *, helm_bin="helm"):
    plan = migrate_legacy_plan(release, namespace, legacy_labels_only=True)
    if not any(item["name"] == LEGACY_LLM_SECRET for item in plan["items"]):
        return plan
    release_values = _current_release_values(namespace, release)
    legacy_keys = _legacy_llm_keys(namespace, release, installer)
    config = {}
    for component in COMPONENTS:
        if component not in legacy_keys:
            continue
        model, url = _legacy_model_pair(namespace, release, component, release_values)
        if not model or not url:
            raise ContractError(
                f"legacy {component} model/url not found in Helm release or models ConfigMap; "
                "run configure/now instead of keep migration"
            )
        config[component] = {
            "chat": {
                "model": model, "url": url,
                "api_key": legacy_keys[component],
            },
        }
    plans = plan_components(release, list(config), config)
    created = {}
    for component, component_plan in plans.items():
        document = secret_document(
            namespace, component_plan.secret_name, component_plan.secret_values, installer
        )
        create_owned_secret(namespace, document)
        created[component] = {
            "llmRevision": component_plan.revision,
            "secret": component_plan.secret_name,
            "values": component_plan.values,
        }
    _adopt_legacy_ownership(namespace, installer)
    for item in plan["items"]:
        if item["name"] == LEGACY_LLM_SECRET:
            mark_deprecated("secret", namespace, item["name"])
    write_handoff(Path(handoff_path), {
        "namespace": namespace, "release": release,
        "installer": installer, "components": created,
    })
    return plan


def write_handoff(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        json.dump(data, stream, indent=2, sort_keys=True)
    os.chmod(path, 0o600)
```

The handoff contains only revision/secret names, canonical model/URL values and non-secret values fragments; no API Key is written. The test fixture must create the legacy Helm release values before applying (using a fake `helm` or monkeypatching `_current_release_values`) so migrated model/url are real values, never `"migrated"` placeholders. Add this mock to `test_handoff_contains_references_not_secret_values`:

```python
monkeypatch.setattr(c, "_current_release_values", lambda ns, rel: {
    "registry": {"llm": {"chat": {"model": "legacy-model", "url": "https://legacy/v1"}}},
    "orchestration": {"llm": {"chat": {"model": "legacy-model", "url": "https://legacy/v1"}}},
})
monkeypatch.setattr(c, "_legacy_llm_keys", lambda ns, rel, inst: {
    "registry": "old-key", "orchestration": "old-key",
})
```

Add CLI subcommand:

```python
migrate = sub.add_parser("migrate-legacy")
migrate.add_argument("--namespace", required=True)
migrate.add_argument("--release", required=True)
migrate.add_argument("--installer", required=True, choices=["online", "offline"])
migrate.add_argument("--handoff", type=Path, required=True)
migrate.add_argument("--dry-run", action="store_true")
```

When `--dry-run`, print plan JSON only; when apply, call `migrate_legacy_apply`.

Modify online `configure.py` and offline `install.sh` to accept optional `--handoff`/`LLM_HANDOFF_FILE` and use keep mode values from handoff. Add tests that `keep` with handoff writes values preserving handoff references and does not create secrets.

- [ ] **Step 4: Run migration tests**

Run: `python -m pytest tests/test_llm_migration.py tests/test_llm_contract.py -q`  
Expected: PASS.

---

### Task 7: Documentation, install scripts integration and final acceptance

**Files:**
- Modify: `containerized/online-install/QUICKSTART.md`
- Modify: `containerized/online-install/QUICKSTART.zh.md`
- Modify: `containerized/online-install/openan-chart/README.md`
- Modify: `containerized/offline-install/QUICKSTART.md`
- Modify: `containerized/offline-install/README.md`
- Modify: `containerized/offline-install/config.env.example`
- Modify: `containerized/online-install/install.sh`
- Modify: `containerized/offline-install/scripts/install.sh`
- Modify: `tests/test_online_llm_rerun.py`
- Modify: `tests/test_offline_install_llm_contract.py`

- [ ] **Step 1: Add acceptance tests for post-Helm retirement and explicit cleanup**

Add to `tests/test_online_llm_rerun.py` using `FakeKubernetes`:

```python
def test_old_revision_is_marked_deprecated_only_after_success(monkeypatch):
    from test_llm_contract import FakeKube, contract
    c = contract()
    kube = FakeKube()
    old_name = "openan-rc-llm-keys-rev-0000000000000000"
    new_name = "openan-rc-llm-keys-rev-1111111111111111"
    for name in (old_name, new_name):
        kube.objects[("secret", name)] = c.secret_document(
            "openan", name, {"registry-llm-chat-api-key": "x"}, "online")
    monkeypatch.setattr(c, "_kubectl_json", kube.run)
    values = {"registry": {"llm": {"chat": {"existingSecret": new_name}}}}
    c.retire_values_resources("openan", "openan", values)
    old = kube.objects[("secret", old_name)]["metadata"]["annotations"]
    new = kube.objects[("secret", new_name)]["metadata"]["annotations"]
    assert old[c.LIFECYCLE_ANNOTATION] == c.DEPRECATED
    assert c.LIFECYCLE_ANNOTATION not in new
```

Add to `tests/test_offline_install_llm_contract.py` assertions that both docs describe `keep`, `clear`, `migrate-legacy`, `--cleanup-legacy`, `helm rollback`, and revisioned Secret names.

- [ ] **Step 2: Wire install scripts and docs**

In online `install.sh`:
- pass previous values for keep;
- run `llm_contract.py retire` after successful `helm upgrade` and before summary; warnings only;
- document no downgrade to old installer and explicit cleanup command.

In offline `scripts/install.sh`:
- print legacy migration command when existing old labels detected and normal runtime requires unified ownership;
- run retire after successful Helm;
- expose `--cleanup-legacy` documented command using shared CLI;
- ensure `config.env` mode 0600 check before reading secrets.

In both docs replace old "delete openan-llm-keys" rotation instructions with:
- rerun configure/now;
- keep preserves current LLM;
- clear requires explicit mode;
- migration command for legacy;
- rollback works pre-cleanup, explicit cleanup disables rollback to cleaned revisions.

- [ ] **Step 3: Run final contract tests**

Run:
```bash
python -m pytest tests/test_llm_contract.py tests/test_llm_migration.py tests/test_llm_chart_contract.py tests/test_online_llm_rerun.py tests/test_offline_install_llm_contract.py tests/test_review_remediation.py tests/test_deployment_contract.py tests/test_offline_chart_contract.py -q
```
Expected: all tests PASS with Helm available; only explicitly documented environment skips allowed.

- [ ] **Step 4: Manual cluster acceptance checklist**

On a disposable Kubernetes cluster:

```bash
# fresh online/offline install with chat + embed + A2AT
# verify values references, revisioned Secrets, models ConfigMap, Deployment checksum/llm
kubectl -n openan get secret -l app.kubernetes.io/managed-by=openan-installer
kubectl -n openan get configmap registry-center-models orchestration-center-models
kubectl -n openan get deploy registry-center orchestration-center \
  -o jsonpath='{range .items[*]}{.metadata.name}{" "}{.spec.template.metadata.annotations.checksum/llm}{"\n"}{end}'

# rerun configure with new model/key; verify new revision Secret and old deprecated retained
# helm rollback openan <previous-revision>; verify old pods become Ready
# run explicit cleanup; verify only deprecated owned resources removed
```
