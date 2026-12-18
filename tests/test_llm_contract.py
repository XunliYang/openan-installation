# Copyright (c) 2026 Huawei Technologies Co., Ltd.
# All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Tests for the shared online/offline LLM contract helpers."""
import base64
import copy
import importlib.util
import json
from pathlib import Path
import subprocess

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


def test_secret_name_accepts_dns1123_release_boundaries():
    c = contract()
    revision = c.new_revision()
    assert c.secret_name("a", "registry", revision) == f"a-rc-llm-keys-{revision}"
    release = "a" * 53
    assert c.secret_name(release, "orchestration", revision) == f"{release}-oc-llm-keys-{revision}"


@pytest.mark.parametrize(
    "release",
    [
        "",
        "openan-",
        "-openan",
        "OpenAN",
        "open_an",
        " openan",
        "openan ",
        "a" * 54,
    ],
)
def test_secret_name_rejects_invalid_release(release):
    c = contract()
    with pytest.raises(c.ContractError):
        c.secret_name(release, "registry", c.new_revision())


def test_invalid_component_capability_and_revision():
    c = contract()
    with pytest.raises(c.ContractError):
        c.validate_component("gateway")
    with pytest.raises(c.ContractError):
        c.secret_key("gateway", "chat")
    with pytest.raises(c.ContractError):
        c.secret_key("registry", "vision")
    for bad_revision in ("", "rev-123", "rev-" + "g" * 16, "rev-" + "a" * 15, "rev-" + "a" * 17):
        with pytest.raises(c.ContractError):
            c.secret_name("openan", "registry", bad_revision)
    with pytest.raises(c.ContractError):
        c.plan_components("openan", ["gateway"], {})
    with pytest.raises(c.ContractError):
        c.plan_components("openan", ["registry", "registry"], {})
    with pytest.raises(c.ContractError):
        c.plan_components("Bad_Release", ["registry"], {})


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


def test_required_text_fields_are_stripped():
    c = contract()
    plans = c.plan_components(
        "openan",
        ["registry", "orchestration"],
        {
            "registry": {
                "chat": {"model": "  model  ", "url": "  https://x/v1  ", "api_key": "  key  "}
            },
            "orchestration": {
                "chat": {"model": "  chat-m  ", "url": "  https://o  ", "api_key": "  key-o  "},
                "a2at": {
                    "provider": "  openai  ",
                    "model": "  a2at-m  ",
                    "base_url": "  https://a2at  ",
                    "api_key": "  key-a  ",
                },
            },
        },
    )
    registry = plans["registry"]
    assert registry.values["llm"]["chat"] == {
        "provider": "openai_compatible",
        "model": "model",
        "url": "https://x/v1",
        "existingSecret": registry.secret_name,
        "existingSecretKey": "registry-llm-chat-api-key",
    }
    assert registry.secret_values == {"registry-llm-chat-api-key": "key"}
    orchestration = plans["orchestration"]
    assert orchestration.values["llm"]["chat"] == {
        "provider": "openai_compatible",
        "model": "chat-m",
        "url": "https://o",
        "existingSecret": orchestration.secret_name,
        "existingSecretKey": "orchestration-llm-chat-api-key",
    }
    assert orchestration.values["a2atLlm"] == {
        "provider": "openai",
        "model": "a2at-m",
        "baseUrl": "https://a2at",
        "existingSecret": orchestration.secret_name,
        "existingSecretKey": "orchestration-a2at-api-key",
    }
    assert orchestration.secret_values == {
        "orchestration-llm-chat-api-key": "key-o",
        "orchestration-a2at-api-key": "key-a",
    }


@pytest.mark.parametrize("field", ["model", "url", "api_key"])
def test_plan_components_rejects_missing_or_whitespace_llm_fields(field):
    c = contract()
    base = {"model": "model", "url": "https://llm", "api_key": "key"}
    for value in (None, "", "   "):
        cfg = dict(base)
        if value is None:
            cfg.pop(field)
        else:
            cfg[field] = value
        with pytest.raises(c.ContractError):
            c.plan_components("openan", ["registry"], {"registry": {"chat": cfg}})


@pytest.mark.parametrize("field", ["model", "base_url", "api_key"])
def test_a2at_rejects_missing_or_whitespace_fields(field):
    c = contract()
    base = {
        "provider": "openai",
        "model": "a2at-m",
        "base_url": "https://a2at",
        "api_key": "key-a",
    }
    for value in (None, "", "   "):
        cfg = dict(base)
        if value is None:
            cfg.pop(field)
        else:
            cfg[field] = value
        with pytest.raises(c.ContractError):
            c.plan_components("openan", ["orchestration"], {"orchestration": {"a2at": cfg}})


def test_a2at_provider_validation_and_base_url_alias():
    c = contract()
    base_cfg = {
        "model": "a2at-m",
        "base_url": "https://a2at",
        "api_key": "key-a",
    }
    for provider in ("   ", 123):
        cfg = dict(base_cfg, provider=provider)
        with pytest.raises(c.ContractError):
            c.plan_components("openan", ["orchestration"], {"orchestration": {"a2at": cfg}})
    cfg = dict(base_cfg)
    cfg.pop("base_url")
    cfg["baseUrl"] = "  https://a2at-alias  "
    plans = c.plan_components("openan", ["orchestration"], {"orchestration": {"a2at": cfg}})
    assert plans["orchestration"].values["a2atLlm"]["provider"] == "openai"
    assert plans["orchestration"].values["a2atLlm"]["baseUrl"] == "https://a2at-alias"


@pytest.mark.parametrize("a2at", [None, {}, False, {"enabled": False}])
def test_disabled_a2at_has_canonical_empty_output(a2at):
    c = contract()
    plans = c.plan_components(
        "openan",
        ["orchestration"],
        {
            "orchestration": {
                "chat": {"model": "m", "url": "https://x", "api_key": "key-o"},
                "a2at": a2at,
            }
        },
    )
    assert plans["orchestration"].values["a2atLlm"] == {
        "provider": "",
        "model": "",
        "baseUrl": "",
        "existingSecret": "",
        "existingSecretKey": "",
    }
    assert "orchestration-a2at-api-key" not in plans["orchestration"].secret_values


@pytest.mark.parametrize("component_config", [[], "", 0, False, ["chat"]])
def test_plan_components_rejects_falsey_non_mapping_component_config(component_config):
    c = contract()
    with pytest.raises(c.ContractError):
        c.plan_components("openan", ["registry"], {"registry": component_config})


def test_plan_components_allows_none_config_and_component_config():
    c = contract()
    plans = c.plan_components("openan", ["registry"], None)
    assert plans["registry"].values["llm"]["chat"]["model"] == ""
    plans = c.plan_components("openan", ["registry"], {"registry": None})
    assert plans["registry"].values["llm"]["chat"]["model"] == ""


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
    c = contract()
    doc = c.secret_document("openan", "openan-rc-llm-keys-rev-x", {"k": "v"}, "online")
    assert doc["metadata"]["labels"] == c.owner_labels()
    assert doc["metadata"]["annotations"][c.INSTALLER_ANNOTATION] == "online"
    assert base64.b64decode(doc["data"]["k"]) == b"v"


def test_owner_metadata_validates_installer_and_lifecycle():
    c = contract()
    metadata = c.owner_metadata("offline", c.DEPRECATED)
    assert metadata["labels"] == c.owner_labels()
    assert metadata["annotations"] == {
        c.INSTALLER_ANNOTATION: "offline",
        c.LIFECYCLE_ANNOTATION: c.DEPRECATED,
    }
    with pytest.raises(c.ContractError):
        c.owner_metadata("cloud")
    with pytest.raises(c.ContractError):
        c.owner_metadata("online", "active")


def test_owner_classification_only_current_metadata():
    c = contract()
    assert c.classify_owner({
        "labels": {c.MANAGED_BY_LABEL: c.MANAGED_BY_VALUE},
        "annotations": {c.INSTALLER_ANNOTATION: "offline"},
    }).installer == "offline"
    assert c.classify_owner({
        "labels": {"openan-online-installer": "true"},
    }).kind == "foreign"


@pytest.mark.parametrize(
    "metadata",
    [
        None,
        {},
        {"labels": None},
        {"labels": {}},
        {"labels": [], "annotations": {"openan.kubernetes.io/installer": "online"}},
        {"labels": {"app.kubernetes.io/managed-by": "other"}},
    ],
)
def test_classify_owner_handles_none_missing_and_unmatched_metadata(metadata):
    c = contract()
    owner = c.classify_owner(metadata)
    assert owner.kind == "foreign"
    assert owner.installer is None
    current = c.classify_owner({"labels": {c.MANAGED_BY_LABEL: c.MANAGED_BY_VALUE}})
    assert current.kind == "current"
    assert current.installer is None


def test_values_serialization_is_valid_json_with_sorted_keys():
    c = contract()
    text = c.serialize_values({"b": 1, "a": "x#y"})
    assert json.loads(text) == {"a": "x#y", "b": 1}
    assert text.index('"a"') < text.index('"b"')
    assert text.endswith("\n")


def test_special_character_url_round_trip():
    c = contract()
    url = "https://llm.example:8443/v1/chat/completions?api-version=1&a=1#fragment"
    plans = c.plan_components(
        "openan",
        ["registry"],
        {"registry": {"chat": {"model": "m:1 #x", "url": url, "api_key": "key"}}},
    )
    text = c.serialize_values(plans["registry"].values)
    parsed = json.loads(text)
    assert parsed["llm"]["chat"]["url"] == url
    assert parsed["llm"]["chat"]["model"] == "m:1 #x"


def test_validate_helm_render_runs_lint_then_template_with_temp_file(monkeypatch):
    c = contract()
    values = c.serialize_values({"marker": "values-only-in-file"})
    rendered = "apiVersion: v1\nkind: ConfigMap\n"
    calls = []
    temp_paths = []

    def fake_run(command, **kwargs):
        temp_path = Path(command[command.index("-f") + 1])
        temp_paths.append(temp_path)
        assert temp_path.exists()
        assert temp_path.read_text(encoding="utf-8") == values
        calls.append((list(command), kwargs))
        if command[1] == "lint":
            return subprocess.CompletedProcess(command, 0, "lint ok\n", "")
        return subprocess.CompletedProcess(command, 0, rendered, "")

    monkeypatch.setattr(c.subprocess, "run", fake_run)
    result = c.validate_helm_render("/charts/openan", "openan", "openan", values)
    assert result == rendered
    assert [command[1] for command, _ in calls] == ["lint", "template"]
    assert calls[0][0] == [
        "helm", "lint", "/charts/openan", "--namespace", "openan", "-f", str(temp_paths[0])
    ]
    assert calls[1][0] == [
        "helm", "template", "openan", "/charts/openan", "--namespace", "openan",
        "-f", str(temp_paths[1]),
    ]
    for command, kwargs in calls:
        for arg in command:
            assert values not in arg
            assert "values-only-in-file" not in arg
        assert kwargs["timeout"] > 0
    assert temp_paths[0] == temp_paths[1]
    assert all(not path.exists() for path in temp_paths)


@pytest.mark.parametrize("failing", ["lint", "template"])
def test_validate_helm_render_failure_raises_and_removes_temp(monkeypatch, failing):
    c = contract()
    calls = []
    temp_paths = []

    def fake_run(command, **kwargs):
        temp_paths.append(Path(command[command.index("-f") + 1]))
        action = command[1]
        calls.append(action)
        return subprocess.CompletedProcess(
            command, 1 if action == failing else 0, "stdout detail", "stderr detail"
        )

    monkeypatch.setattr(c.subprocess, "run", fake_run)
    with pytest.raises(c.HelmRenderError, match=f"helm {failing} failed"):
        c.validate_helm_render("/chart", "openan", "openan", "{}\n")
    assert calls == (["lint"] if failing == "lint" else ["lint", "template"])
    assert temp_paths
    assert all(not path.exists() for path in temp_paths)


def test_validate_helm_render_missing_helm_is_contract_error_and_cleans_temp(monkeypatch):
    c = contract()
    temp_paths = []

    def fake_run(command, **kwargs):
        temp_paths.append(Path(command[command.index("-f") + 1]))
        raise FileNotFoundError("helm not found")

    monkeypatch.setattr(c.subprocess, "run", fake_run)
    with pytest.raises(c.HelmRenderError, match="helm lint failed to start"):
        c.validate_helm_render("/chart", "openan", "openan", "{}\n")
    assert temp_paths and not temp_paths[0].exists()


def test_validate_helm_render_timeout_is_contract_error_and_cleans_temp(monkeypatch):
    c = contract()
    temp_paths = []

    def fake_run(command, **kwargs):
        temp_paths.append(Path(command[command.index("-f") + 1]))
        raise subprocess.TimeoutExpired(command, kwargs["timeout"])

    monkeypatch.setattr(c.subprocess, "run", fake_run)
    with pytest.raises(c.HelmRenderError, match="helm lint timed out"):
        c.validate_helm_render("/chart", "openan", "openan", "{}\n")
    assert temp_paths and not temp_paths[0].exists()


def test_validate_helm_render_truncates_error_output(monkeypatch):
    c = contract()
    temp_paths = []

    def fake_run(command, **kwargs):
        temp_paths.append(Path(command[command.index("-f") + 1]))
        return subprocess.CompletedProcess(command, 1, "", "x" * 5000)

    monkeypatch.setattr(c.subprocess, "run", fake_run)
    with pytest.raises(c.HelmRenderError) as excinfo:
        c.validate_helm_render("/chart", "openan", "openan", "{}\n")
    message = str(excinfo.value)
    assert "truncated" in message
    assert len(message) < 2500
    assert temp_paths and not temp_paths[0].exists()


class FakeKube:
    """Small stateful kubectl fake for ownership/lifecycle tests."""

    def __init__(self):
        self.objects = {}
        self.operations = []
        self.fail_create = None

    def seed(self, kind, namespace, name, document):
        normalized_kind = kind.lower()
        doc = copy.deepcopy(document)
        metadata = doc.setdefault("metadata", {})
        metadata.setdefault("name", name)
        metadata.setdefault("namespace", namespace)
        metadata.setdefault("resourceVersion", "1")
        doc.setdefault("apiVersion", "v1")
        doc.setdefault("kind", kind.capitalize())
        self.objects[(normalized_kind, namespace, name)] = doc
        return doc

    def _completed(self, args, returncode=0, stdout="", stderr=""):
        return subprocess.CompletedProcess(["kubectl", *args], returncode, stdout, stderr)

    @staticmethod
    def _option(args, flag):
        if flag in args:
            index = args.index(flag)
            if index + 1 < len(args):
                return args[index + 1]
        return None

    def _get(self, args):
        kind = args[1].lower()
        namespace = self._option(args, "-n")
        selector = self._option(args, "-l")
        output = self._option(args, "-o")
        if selector:
            key, value = selector.split("=", 1)
            items = []
            for (item_kind, item_ns, _), doc in sorted(self.objects.items()):
                if item_kind != kind or item_ns != namespace:
                    continue
                labels = doc.get("metadata", {}).get("labels", {})
                if isinstance(labels, dict) and labels.get(key) == value:
                    items.append(copy.deepcopy(doc))
            return self._completed(args, 0, json.dumps({"items": items}), "")
        name = args[2]
        doc = self.objects.get((kind, namespace, name))
        if doc is None:
            if "--ignore-not-found" in args:
                return self._completed(args, 0, "", "")
            return self._completed(args, 1, "", f"{kind} {name} not found")
        if output and output.startswith("jsonpath="):
            path = output[len("jsonpath="):].strip("{}").lstrip(".")
            value = doc
            if path.startswith("metadata.labels."):
                label = path[len("metadata.labels."):]
                value = doc.get("metadata", {}).get("labels", {}).get(label)
            else:
                for part in path.split("."):
                    if isinstance(value, dict):
                        value = value.get(part)
                    else:
                        value = None
                        break
            if value is None:
                text = ""
            elif isinstance(value, (dict, list)):
                text = json.dumps(value)
            else:
                text = str(value)
            return self._completed(args, 0, text, "")
        return self._completed(args, 0, json.dumps(doc), "")

    def _create(self, args, stdin):
        if self.fail_create is not None:
            return self._completed(args, 1, "secret=top-secret-stdout", self.fail_create)
        if stdin is None:
            return self._completed(args, 1, "", "missing input")
        try:
            doc = json.loads(stdin)
        except json.JSONDecodeError:
            return self._completed(args, 1, "", "invalid input")
        metadata = doc.get("metadata", {})
        name = metadata.get("name")
        namespace = metadata.get("namespace")
        kind = str(doc.get("kind", "")).lower()
        key = (kind, namespace, name)
        if key in self.objects:
            return self._completed(args, 1, "", f'{kind} "{name}" already exists')
        metadata["resourceVersion"] = "1"
        self.objects[key] = copy.deepcopy(doc)
        self.operations.append(("create", kind, namespace, name))
        return self._completed(args, 0, json.dumps(doc), "")

    def _replace(self, args, stdin):
        if stdin is None:
            return self._completed(args, 1, "", "missing input")
        doc = json.loads(stdin)
        metadata = doc.get("metadata", {})
        name = metadata.get("name")
        namespace = metadata.get("namespace")
        kind = str(doc.get("kind", "")).lower()
        key = (kind, namespace, name)
        existing = self.objects.get(key)
        if existing is None:
            return self._completed(args, 1, "", f'{kind} "{name}" not found')
        previous = int(existing.get("metadata", {}).get("resourceVersion", "0") or 0)
        metadata["resourceVersion"] = str(previous + 1)
        self.objects[key] = copy.deepcopy(doc)
        self.operations.append(("replace", kind, namespace, name))
        return self._completed(args, 0, json.dumps(doc), "")

    @staticmethod
    def _merge(target, patch):
        for key, value in patch.items():
            if isinstance(value, dict) and isinstance(target.get(key), dict):
                FakeKube._merge(target[key], value)
            else:
                target[key] = copy.deepcopy(value)

    def _patch(self, args):
        kind = args[1].lower()
        name = args[2]
        namespace = self._option(args, "-n")
        payload = self._option(args, "-p")
        doc = self.objects.get((kind, namespace, name))
        if doc is None:
            return self._completed(args, 1, "", f"{kind} {name} not found")
        self._merge(doc, json.loads(payload))
        metadata = doc.setdefault("metadata", {})
        previous = int(metadata.get("resourceVersion", "0") or 0)
        metadata["resourceVersion"] = str(previous + 1)
        self.operations.append(("patch", kind, namespace, name))
        return self._completed(args, 0, json.dumps(doc), "")

    def _delete(self, args):
        kind = args[1].lower()
        name = args[2]
        namespace = self._option(args, "-n")
        key = (kind, namespace, name)
        if key not in self.objects:
            if "--ignore-not-found" in args:
                return self._completed(args, 0, "", "")
            return self._completed(args, 1, "", f"{kind} {name} not found")
        del self.objects[key]
        self.operations.append(("delete", kind, namespace, name))
        return self._completed(args, 0, "", "")

    def run(self, args, stdin=None):
        args = [str(arg) for arg in args]
        command = args[0]
        if command == "get":
            return self._get(args)
        if command == "create":
            return self._create(args, stdin)
        if command == "replace":
            return self._replace(args, stdin)
        if command == "patch":
            return self._patch(args)
        if command == "delete":
            return self._delete(args)
        return self._completed(args, 1, "", f"unsupported kubectl command: {command}")


def use_kube(monkeypatch, c):
    kube = FakeKube()
    monkeypatch.setattr(c, "_kubectl_json", kube.run)
    return kube


def owned_secret_document(c, namespace, name, installer="online", deprecated=False):
    lifecycle = c.DEPRECATED if deprecated else None
    return c.secret_document(namespace, name, {"k": "v"}, installer, lifecycle)


def seed_owned_secret(c, kube, namespace, name, installer="online", deprecated=False):
    return kube.seed(
        "secret",
        namespace,
        name,
        owned_secret_document(c, namespace, name, installer, deprecated),
    )


def test_preflight_secret_rejects_foreign_existing_without_mutation(monkeypatch):
    c = contract()
    kube = use_kube(monkeypatch, c)
    kube.seed(
        "secret",
        "openan",
        "openan-rc-llm-keys-rev-0000000000000001",
        {"metadata": {"labels": {"app": "other"}}},
    )
    with pytest.raises(c.OwnershipConflictError):
        c.preflight_secret_absent_or_owned(
            "openan", "openan-rc-llm-keys-rev-0000000000000001", "online"
        )
    assert kube.operations == []


def test_create_owned_secret_creates_once_and_refuses_overwrite(monkeypatch):
    c = contract()
    kube = use_kube(monkeypatch, c)
    name = "openan-rc-llm-keys-rev-0000000000000001"
    doc = owned_secret_document(c, "openan", name)
    c.create_owned_secret("openan", doc)
    assert kube.operations == [("create", "secret", "openan", name)]
    assert kube.objects[("secret", "openan", name)]["data"] == doc["data"]
    with pytest.raises(c.OwnershipConflictError):
        c.create_owned_secret("openan", doc)
    assert kube.operations == [("create", "secret", "openan", name)]


def test_create_owned_secret_error_is_sanitized(monkeypatch):
    c = contract()
    kube = use_kube(monkeypatch, c)
    kube.fail_create = "token=super-secret-stderr"
    name = "openan-rc-llm-keys-rev-0000000000000001"
    doc = owned_secret_document(c, "openan", name)
    with pytest.raises(c.ContractError) as excinfo:
        c.create_owned_secret("openan", doc)
    message = str(excinfo.value)
    assert "super-secret" not in message
    assert "top-secret" not in message
    assert "data" not in message
    assert kube.operations == []


def test_retire_values_resources_marks_only_old_owned_secret_deprecated(monkeypatch):
    c = contract()
    kube = use_kube(monkeypatch, c)
    old_rc = "openan-rc-llm-keys-rev-0000000000000001"
    current_rc = "openan-rc-llm-keys-rev-0000000000000002"
    current_oc = "openan-oc-llm-keys-rev-0000000000000003"
    foreign = "openan-oc-llm-keys-rev-0000000000000004"
    seed_owned_secret(c, kube, "openan", old_rc)
    seed_owned_secret(c, kube, "openan", current_rc)
    seed_owned_secret(c, kube, "openan", current_oc)
    kube.seed(
        "secret",
        "openan",
        foreign,
        {"metadata": {"labels": {"app": "foreign"}, "annotations": {}}},
    )
    values = {
        "registry": {"llm": {"chat": {"existingSecret": current_rc}}},
        "orchestration": {"llm": {"chat": {"existingSecret": current_oc}}},
    }
    c.retire_values_resources("openan", "openan", values, "online")
    assert kube.operations == [("patch", "secret", "openan", old_rc)]
    old_doc = kube.objects[("secret", "openan", old_rc)]
    assert old_doc["metadata"]["annotations"][c.LIFECYCLE_ANNOTATION] == c.DEPRECATED
    assert old_doc["metadata"]["annotations"][c.INSTALLER_ANNOTATION] == "online"
    assert c.LIFECYCLE_ANNOTATION not in kube.objects[("secret", "openan", current_rc)][
        "metadata"
    ]["annotations"]
    assert c.LIFECYCLE_ANNOTATION not in kube.objects[("secret", "openan", current_oc)][
        "metadata"
    ]["annotations"]
    assert not kube.objects[("secret", "openan", foreign)]["metadata"]["annotations"]


@pytest.mark.parametrize(
    "values,old_name",
    [
        (
            {
                "registry": {"llm": {"chat": {"existingSecret": "current-rc"}}},
                "orchestration": {"enabled": False},
            },
            "openan-rc-llm-keys-rev-0000000000000001",
        ),
        (
            {
                "registry": {"llm": {"chat": {"existingSecret": "current-rc"}}},
            },
            "openan-rc-llm-keys-rev-0000000000000001",
        ),
        (
            {
                "registry": {"enabled": False},
                "orchestration": {
                    "llm": {"chat": {"existingSecret": "current-oc"}},
                    "a2atLlm": {"existingSecret": "current-oc"},
                },
            },
            "openan-oc-llm-keys-rev-0000000000000002",
        ),
    ],
)
def test_retire_values_resources_skips_disabled_or_absent_component(
    monkeypatch, values, old_name
):
    c = contract()
    kube = use_kube(monkeypatch, c)
    seed_owned_secret(c, kube, "openan", old_name)
    c.retire_values_resources("openan", "openan", values, "online")
    assert kube.operations == [("patch", "secret", "openan", old_name)]
    annotations = kube.objects[("secret", "openan", old_name)]["metadata"]["annotations"]
    assert annotations[c.LIFECYCLE_ANNOTATION] == c.DEPRECATED


def test_retire_values_resources_deduplicates_old_names(monkeypatch):
    c = contract()
    monkeypatch.setattr(c, "_owned_names", lambda kind, namespace, prefix, installer=None: [
        f"{prefix}rev-b", f"{prefix}rev-a", f"{prefix}rev-a"
    ])
    marked = []
    monkeypatch.setattr(
        c,
        "mark_deprecated",
        lambda kind, namespace, name, installer=None: marked.append(name),
    )
    values = {
        "registry": {"llm": {"chat": {"existingSecret": "current-rc"}}},
        "orchestration": {"llm": {"chat": {"existingSecret": "current-oc"}}},
    }
    c.retire_values_resources("openan", "openan", values, "online")
    assert marked == sorted(set(marked))
    assert len(marked) == 4


def test_list_deprecated_owned_returns_only_deprecated_owned_matching_prefix(monkeypatch):
    c = contract()
    kube = use_kube(monkeypatch, c)
    prefix = "openan-rc-llm-keys-"
    active = f"{prefix}rev-0000000000000001"
    old = f"{prefix}rev-0000000000000002"
    foreign = f"{prefix}rev-0000000000000003"
    other_release = "other-rc-llm-keys-rev-0000000000000004"
    seed_owned_secret(c, kube, "openan", active)
    seed_owned_secret(c, kube, "openan", old, deprecated=True)
    seed_owned_secret(c, kube, "openan", other_release, deprecated=True)
    kube.seed(
        "secret",
        "openan",
        foreign,
        {
            "metadata": {
                "labels": {c.MANAGED_BY_LABEL: "other"},
                "annotations": {c.LIFECYCLE_ANNOTATION: c.DEPRECATED},
            }
        },
    )
    assert c.list_deprecated_owned("secret", "openan", prefix) == [old]
    assert c.list_deprecated_owned("secret", "openan", prefix, "online") == [old]


def test_cleanup_cli_dry_run_and_delete_protect_non_owned(monkeypatch, capsys):
    c = contract()
    kube = use_kube(monkeypatch, c)
    old_rc = "openan-rc-llm-keys-rev-0000000000000001"
    old_oc = "openan-oc-llm-keys-rev-0000000000000002"
    active = "openan-rc-llm-keys-rev-0000000000000003"
    foreign = "openan-rc-llm-keys-rev-0000000000000004"
    seed_owned_secret(c, kube, "openan", old_rc, deprecated=True)
    seed_owned_secret(c, kube, "openan", old_oc, deprecated=True)
    seed_owned_secret(c, kube, "openan", active)
    kube.seed(
        "secret",
        "openan",
        foreign,
        {
            "metadata": {
                "labels": {c.MANAGED_BY_LABEL: "other"},
                "annotations": {c.LIFECYCLE_ANNOTATION: c.DEPRECATED},
            }
        },
    )

    assert c.main([
        "cleanup", "--namespace", "openan", "--release", "openan",
        "--installer", "online", "--dry-run",
    ]) == 0
    out = capsys.readouterr().out
    assert f"cleanup openan/secret/{old_rc}" in out
    assert f"cleanup openan/secret/{old_oc}" in out
    assert active not in out
    assert foreign not in out
    assert kube.operations == []
    assert ("secret", "openan", old_rc) in kube.objects
    assert ("secret", "openan", old_oc) in kube.objects

    assert c.main([
        "cleanup", "--namespace", "openan", "--release", "openan",
        "--installer", "online",
    ]) == 0
    out = capsys.readouterr().out
    assert f"cleanup openan/secret/{old_rc}" in out
    assert f"cleanup openan/secret/{old_oc}" in out
    assert sorted(kube.operations) == sorted([
        ("delete", "secret", "openan", old_rc),
        ("delete", "secret", "openan", old_oc),
    ])
    assert ("secret", "openan", old_rc) not in kube.objects
    assert ("secret", "openan", old_oc) not in kube.objects
    assert ("secret", "openan", active) in kube.objects
    assert ("secret", "openan", foreign) in kube.objects


def test_retire_cli_reads_values_json(monkeypatch, tmp_path):
    c = contract()
    kube = use_kube(monkeypatch, c)
    old_rc = "openan-rc-llm-keys-rev-0000000000000001"
    current_rc = "openan-rc-llm-keys-rev-0000000000000002"
    current_oc = "openan-oc-llm-keys-rev-0000000000000003"
    seed_owned_secret(c, kube, "openan", old_rc)
    seed_owned_secret(c, kube, "openan", current_rc)
    seed_owned_secret(c, kube, "openan", current_oc)
    values_path = tmp_path / "values.json"
    values_path.write_text(
        json.dumps({
            "registry": {"llm": {"chat": {"existingSecret": current_rc}}},
            "orchestration": {"llm": {"chat": {"existingSecret": current_oc}}},
        }),
        encoding="utf-8",
    )
    assert c.main([
        "retire",
        "--namespace", "openan",
        "--release", "openan",
        "--installer", "online",
        "--values", str(values_path),
    ]) == 0
    assert kube.operations == [("patch", "secret", "openan", old_rc)]


def test_preflight_chart_configmap_accepts_missing_and_matching_helm_owner(monkeypatch):
    c = contract()
    kube = use_kube(monkeypatch, c)
    c.preflight_chart_configmap("openan", "openan", "openan-values")
    kube.seed(
        "configmap",
        "openan",
        "openan-values",
        {
            "metadata": {
                "labels": {c.HELM_MANAGED_BY_LABEL: c.HELM_MANAGED_BY_VALUE},
                "annotations": {
                    c.HELM_RELEASE_NAME_ANNOTATION: "openan",
                    c.HELM_RELEASE_NAMESPACE_ANNOTATION: "openan",
                },
            }
        },
    )
    c.preflight_chart_configmap("openan", "openan", "openan-values")
    assert kube.operations == []


@pytest.mark.parametrize(
    "metadata",
    [
        {"labels": {}, "annotations": {}},
        {"labels": {"app.kubernetes.io/managed-by": "Helm"}, "annotations": {}},
        {
            "labels": {"app.kubernetes.io/managed-by": "Helm"},
            "annotations": {
                "meta.helm.sh/release-name": "other",
                "meta.helm.sh/release-namespace": "openan",
            },
        },
        {
            "labels": {"app.kubernetes.io/managed-by": "Helm"},
            "annotations": {
                "meta.helm.sh/release-name": "openan",
                "meta.helm.sh/release-namespace": "other",
            },
        },
        {
            "labels": {"app.kubernetes.io/managed-by": "other"},
            "annotations": {
                "meta.helm.sh/release-name": "openan",
                "meta.helm.sh/release-namespace": "openan",
            },
        },
    ],
)
def test_preflight_chart_configmap_rejects_foreign_or_other_release(monkeypatch, metadata):
    c = contract()
    kube = use_kube(monkeypatch, c)
    kube.seed("configmap", "openan", "openan-values", {"metadata": metadata})
    before = copy.deepcopy(kube.objects)
    with pytest.raises(c.OwnershipConflictError) as excinfo:
        c.preflight_chart_configmap("openan", "openan", "openan-values")
    message = str(excinfo.value)
    assert "ConfigMap" in message
    assert "openan" in message
    assert kube.operations == []
    assert kube.objects == before


def test_preflight_secret_ownership_and_deprecation_rules(monkeypatch):
    c = contract()
    kube = use_kube(monkeypatch, c)
    name = "openan-rc-llm-keys-rev-0000000000000001"
    c.preflight_secret_absent_or_owned("openan", name, "online")

    seed_owned_secret(c, kube, "openan", name, installer="online")
    c.preflight_secret_absent_or_owned("openan", name, "online")
    with pytest.raises(c.OwnershipConflictError):
        c.preflight_secret_absent_or_owned("openan", name, "offline")

    seed_owned_secret(c, kube, "openan", name, installer="online", deprecated=True)
    with pytest.raises(c.OwnershipConflictError):
        c.preflight_secret_absent_or_owned("openan", name, "online")
    c.preflight_secret_absent_or_owned("openan", name, "online", allow_deprecated=True)
    with pytest.raises(c.OwnershipConflictError):
        c.preflight_secret_absent_or_owned("openan", name, "offline", allow_deprecated=True)

    kube.seed(
        "secret",
        "openan",
        name,
        {"metadata": {"labels": {"app": "foreign"}, "annotations": {}}},
    )
    with pytest.raises(c.OwnershipConflictError):
        c.preflight_secret_absent_or_owned("openan", name, "online", allow_deprecated=True)
    assert kube.operations == []


def test_mark_deprecated_noops_missing_and_foreign_and_patches_owned(monkeypatch):
    c = contract()
    kube = use_kube(monkeypatch, c)
    name = "openan-rc-llm-keys-rev-0000000000000001"
    c.mark_deprecated("secret", "openan", name)
    assert kube.operations == []

    kube.seed(
        "secret",
        "openan",
        name,
        {"metadata": {"labels": {"app": "foreign"}, "annotations": {"x": "y"}}},
    )
    original = copy.deepcopy(kube.objects[("secret", "openan", name)])
    c.mark_deprecated("secret", "openan", name)
    assert kube.operations == []
    assert kube.objects[("secret", "openan", name)] == original

    seed_owned_secret(c, kube, "openan", name)
    before_data = copy.deepcopy(kube.objects[("secret", "openan", name)]["data"])
    c.mark_deprecated("secret", "openan", name, installer="online")
    assert kube.operations == [("patch", "secret", "openan", name)]
    document = kube.objects[("secret", "openan", name)]
    assert document["data"] == before_data
    annotations = document["metadata"]["annotations"]
    assert annotations[c.LIFECYCLE_ANNOTATION] == c.DEPRECATED
    assert annotations[c.INSTALLER_ANNOTATION] == "online"
    assert set(annotations) == {c.LIFECYCLE_ANNOTATION, c.INSTALLER_ANNOTATION}
    c.mark_deprecated("secret", "openan", name, installer="online")
    assert kube.operations == [("patch", "secret", "openan", name)]


def test_delete_owned_resource_refuses_foreign_and_deletes_owned(monkeypatch):
    c = contract()
    kube = use_kube(monkeypatch, c)
    name = "openan-rc-llm-keys-rev-0000000000000001"
    c.delete_owned_resource("secret", "openan", name)
    assert kube.operations == []

    kube.seed(
        "secret",
        "openan",
        name,
        {"metadata": {"labels": {"app": "foreign"}}},
    )
    with pytest.raises(c.OwnershipConflictError):
        c.delete_owned_resource("secret", "openan", name)
    assert kube.operations == []
    assert ("secret", "openan", name) in kube.objects

    seed_owned_secret(c, kube, "openan", name)
    c.delete_owned_resource("secret", "openan", name, installer="online")
    assert kube.operations == [("delete", "secret", "openan", name)]
    assert ("secret", "openan", name) not in kube.objects


def test_get_json_failure_and_empty_output_handling(monkeypatch):
    c = contract()
    kube = use_kube(monkeypatch, c)
    assert c._get_json("secret", "openan", "missing") is None
    monkeypatch.setattr(
        c,
        "_kubectl_json",
        lambda args, stdin=None: subprocess.CompletedProcess(
            ["kubectl", *args], 1, "", "boom"
        ),
    )
    with pytest.raises(c.ContractError):
        c._get_json("secret", "openan", "missing")


def test_retire_values_resources_preserves_embed_and_a2at_active_secrets(monkeypatch):
    c = contract()
    kube = use_kube(monkeypatch, c)
    old_rc = "openan-rc-llm-keys-rev-0000000000000001"
    old_oc = "openan-oc-llm-keys-rev-0000000000000002"
    active_rc = "openan-rc-llm-keys-rev-0000000000000003"
    active_oc = "openan-oc-llm-keys-rev-0000000000000004"
    for name in (old_rc, old_oc, active_rc, active_oc):
        seed_owned_secret(c, kube, "openan", name)
    values = {
        "registry": {
            "llm": {
                "chat": {"existingSecret": ""},
                "embed": {"existingSecret": active_rc},
                "rerank": {"existingSecret": ""},
            }
        },
        "orchestration": {
            "llm": {
                "chat": {"existingSecret": ""},
                "embed": {"existingSecret": ""},
                "rerank": {"existingSecret": ""},
            },
            "a2atLlm": {"existingSecret": active_oc},
        },
    }
    c.retire_values_resources("openan", "openan", values, "online")
    assert kube.operations == sorted([
        ("patch", "secret", "openan", old_rc),
        ("patch", "secret", "openan", old_oc),
    ])
    for active in (active_rc, active_oc):
        annotations = kube.objects[("secret", "openan", active)]["metadata"]["annotations"]
        assert c.LIFECYCLE_ANNOTATION not in annotations
    for old in (old_rc, old_oc):
        annotations = kube.objects[("secret", "openan", old)]["metadata"]["annotations"]
        assert annotations[c.LIFECYCLE_ANNOTATION] == c.DEPRECATED


@pytest.mark.parametrize(
    "values",
    [
        [],
        {"registry": [], "orchestration": {}},
        {"registry": {"llm": []}, "orchestration": {}},
        {"registry": {"llm": {"chat": "x"}}, "orchestration": {}},
        {"registry": {"llm": {"chat": {"existingSecret": 5}}}, "orchestration": {}},
        {"registry": {"llm": {}}, "orchestration": {"llm": {}, "a2atLlm": "x"}},
        {
            "registry": {"llm": {}},
            "orchestration": {"llm": {}, "a2atLlm": {"existingSecret": 5}},
        },
    ],
)
def test_retire_values_resources_validates_value_mapping_types(monkeypatch, values):
    c = contract()
    kube = use_kube(monkeypatch, c)
    with pytest.raises(c.ContractError):
        c.retire_values_resources("openan", "openan", values, "online")
    assert kube.operations == []


def test_create_owned_secret_rejects_mismatched_document_before_kubectl(monkeypatch):
    c = contract()
    kube = use_kube(monkeypatch, c)
    name = "openan-rc-llm-keys-rev-0000000000000001"
    base = owned_secret_document(c, "openan", name)
    bad_docs = []

    doc = copy.deepcopy(base)
    doc["kind"] = "ConfigMap"
    bad_docs.append(doc)

    doc = copy.deepcopy(base)
    doc["metadata"]["namespace"] = "other"
    bad_docs.append(doc)

    doc = copy.deepcopy(base)
    doc["metadata"]["name"] = ""
    bad_docs.append(doc)

    doc = copy.deepcopy(base)
    doc["metadata"]["labels"] = {}
    bad_docs.append(doc)

    doc = copy.deepcopy(base)
    doc["metadata"]["labels"][c.MANAGED_BY_LABEL] = "other"
    bad_docs.append(doc)

    doc = copy.deepcopy(base)
    del doc["metadata"]["annotations"][c.INSTALLER_ANNOTATION]
    bad_docs.append(doc)

    doc = copy.deepcopy(base)
    doc["metadata"]["annotations"][c.INSTALLER_ANNOTATION] = "cloud"
    bad_docs.append(doc)

    doc = copy.deepcopy(base)
    del doc["metadata"]
    bad_docs.append(doc)
    bad_docs.append(["not", "a", "mapping"])

    for bad in bad_docs:
        with pytest.raises(c.ContractError):
            c.create_owned_secret("openan", bad)
    assert kube.operations == []
    assert kube.objects == {}


def test_owned_names_requires_canonical_revision_suffix(monkeypatch):
    c = contract()
    kube = use_kube(monkeypatch, c)
    prefix = "openan-rc-llm-keys-"
    valid = f"{prefix}rev-0000000000000001"
    collision = "openan-rc-llm-keys-rc-llm-keys-rev-0000000000000002"
    junk_suffix = f"{prefix}rev-0000000000000003-junk"
    short_revision = f"{prefix}rev-000000000000004"
    non_revision = f"{prefix}latest"
    for name in (valid, collision, junk_suffix, short_revision, non_revision):
        seed_owned_secret(c, kube, "openan", name, deprecated=True)
    assert c._owned_names("secret", "openan", prefix, "online") == [valid]
    assert c.list_deprecated_owned("secret", "openan", prefix, "online") == [valid]


def test_retire_and_cleanup_filter_installer_and_require_annotation(monkeypatch, capsys):
    c = contract()
    kube = use_kube(monkeypatch, c)
    online_old = "openan-rc-llm-keys-rev-0000000000000001"
    offline_old = "openan-rc-llm-keys-rev-0000000000000002"
    unlabeled_old = "openan-rc-llm-keys-rev-0000000000000003"
    active_rc = "openan-rc-llm-keys-rev-0000000000000004"
    active_oc = "openan-oc-llm-keys-rev-0000000000000005"
    seed_owned_secret(c, kube, "openan", online_old)
    seed_owned_secret(c, kube, "openan", offline_old, installer="offline")
    kube.seed(
        "secret",
        "openan",
        unlabeled_old,
        {
            "metadata": {
                "labels": {c.MANAGED_BY_LABEL: c.MANAGED_BY_VALUE},
                "annotations": {},
            }
        },
    )
    seed_owned_secret(c, kube, "openan", active_rc)
    seed_owned_secret(c, kube, "openan", active_oc)
    values = {
        "registry": {"llm": {"chat": {"existingSecret": active_rc}}},
        "orchestration": {"llm": {"chat": {"existingSecret": active_oc}}},
    }
    c.retire_values_resources("openan", "openan", values, "online")
    assert kube.operations == [("patch", "secret", "openan", online_old)]
    for untouched in (offline_old, unlabeled_old):
        assert c.LIFECYCLE_ANNOTATION not in kube.objects[
            ("secret", "openan", untouched)
        ]["metadata"].get("annotations", {})

    assert c.main([
        "cleanup", "--namespace", "openan", "--release", "openan",
        "--installer", "online", "--dry-run",
    ]) == 0
    out = capsys.readouterr().out
    assert out.strip().splitlines() == [f"cleanup openan/secret/{online_old}"]
    assert kube.operations == [("patch", "secret", "openan", online_old)]

    assert c.main([
        "cleanup", "--namespace", "openan", "--release", "openan",
        "--installer", "online",
    ]) == 0
    assert kube.operations == [
        ("patch", "secret", "openan", online_old),
        ("delete", "secret", "openan", online_old),
    ]
    for preserved in (offline_old, unlabeled_old, active_rc, active_oc):
        assert ("secret", "openan", preserved) in kube.objects


def test_mark_and_delete_enforce_installer_annotation(monkeypatch):
    c = contract()
    kube = use_kube(monkeypatch, c)
    name = "openan-rc-llm-keys-rev-0000000000000001"
    seed_owned_secret(c, kube, "openan", name, installer="offline", deprecated=True)

    c.mark_deprecated("secret", "openan", name, installer="online")
    assert kube.operations == []
    with pytest.raises(c.OwnershipConflictError):
        c.delete_owned_resource("secret", "openan", name, installer="online")
    assert kube.operations == []

    kube.seed(
        "secret",
        "openan",
        name,
        {
            "metadata": {
                "labels": {c.MANAGED_BY_LABEL: c.MANAGED_BY_VALUE},
                "annotations": {},
            }
        },
    )
    c.mark_deprecated("secret", "openan", name)
    c.mark_deprecated("secret", "openan", name, installer="online")
    assert kube.operations == []
    with pytest.raises(c.OwnershipConflictError):
        c.delete_owned_resource("secret", "openan", name)
    with pytest.raises(c.OwnershipConflictError):
        c.delete_owned_resource("secret", "openan", name, installer="online")
    assert kube.operations == []


def test_kubectl_json_timeout_and_oserror_translate_to_contract_error(monkeypatch):
    c = contract()
    captured = {}

    def fake_run(command, **kwargs):
        captured["command"] = command
        captured["kwargs"] = kwargs
        if kwargs.get("input") == "timeout":
            raise subprocess.TimeoutExpired(command, kwargs["timeout"])
        if kwargs.get("input") == "oserror":
            raise FileNotFoundError("kubectl not found secret-detail")
        return subprocess.CompletedProcess(command, 0, "{}", "")

    monkeypatch.setattr(c.subprocess, "run", fake_run)
    result = c._kubectl_json(["get", "secret", "x"], stdin="ok")
    assert result.returncode == 0
    assert captured["kwargs"]["timeout"] == c.KUBECTL_TIMEOUT_SECONDS
    assert captured["kwargs"]["encoding"] == "utf-8"
    assert captured["kwargs"]["text"] is True
    assert captured["command"] == ["kubectl", "get", "secret", "x"]

    with pytest.raises(c.ContractError, match="timed out"):
        c._kubectl_json(["get", "secret", "x"], stdin="timeout")
    with pytest.raises(c.ContractError, match="failed to start") as excinfo:
        c._kubectl_json(["get", "secret", "x"], stdin="oserror")
    assert "secret-detail" not in str(excinfo.value)


def test_list_patch_delete_failures_raise_contract_error(monkeypatch):
    c = contract()

    monkeypatch.setattr(
        c,
        "_kubectl_json",
        lambda args, stdin=None: subprocess.CompletedProcess(
            ["kubectl", *args], 1, "", "list failed"
        ),
    )
    with pytest.raises(c.ContractError):
        c._owned_names("secret", "openan", "openan-rc-llm-keys-", "online")

    monkeypatch.setattr(
        c,
        "_kubectl_json",
        lambda args, stdin=None: subprocess.CompletedProcess(
            ["kubectl", *args], 0, json.dumps({"items": {}}), ""
        ),
    )
    with pytest.raises(c.ContractError):
        c._owned_names("secret", "openan", "openan-rc-llm-keys-", "online")

    kube = use_kube(monkeypatch, c)
    name = "openan-rc-llm-keys-rev-0000000000000001"
    seed_owned_secret(c, kube, "openan", name)

    def failing_run(failing_command):
        def run(args, stdin=None):
            if args[0] == failing_command:
                return subprocess.CompletedProcess(
                    ["kubectl", *args], 1, "", f"{failing_command} failed"
                )
            return kube.run(args, stdin)
        return run

    monkeypatch.setattr(c, "_kubectl_json", failing_run("patch"))
    with pytest.raises(c.ContractError):
        c.mark_deprecated("secret", "openan", name, installer="online")

    monkeypatch.setattr(c, "_kubectl_json", failing_run("delete"))
    with pytest.raises(c.ContractError):
        c.delete_owned_resource("secret", "openan", name, installer="online")


def test_kubectl_json_uses_kubectl_bin_env_default_kubectl(monkeypatch):
    c = contract()
    captured = []

    def fake_run(command, **kwargs):
        captured.append((list(command), kwargs))
        return subprocess.CompletedProcess(command, 0, "{}", "")

    monkeypatch.setattr(c.subprocess, "run", fake_run)
    monkeypatch.delenv(c.KUBECTL_BIN_ENV, raising=False)
    c._kubectl_json(["get", "secret", "x"])
    assert captured[-1][0] == ["kubectl", "get", "secret", "x"]

    monkeypatch.setenv(c.KUBECTL_BIN_ENV, "/bundle/deps/bin/kubectl-linux-amd64")
    c._kubectl_json(["get", "configmap", "y"])
    assert captured[-1][0] == [
        "/bundle/deps/bin/kubectl-linux-amd64", "get", "configmap", "y"
    ]

    monkeypatch.setenv(c.KUBECTL_BIN_ENV, "   ")
    c._kubectl_json(["get", "secret", "z"])
    assert captured[-1][0] == ["kubectl", "get", "secret", "z"]


def test_cli_main_reports_errors_concisely(monkeypatch, capsys):
    c = contract()
    monkeypatch.setattr(
        c,
        "_kubectl_json",
        lambda args, stdin=None: (_ for _ in ()).throw(c.ContractError("boom")),
    )
    assert c.main([
        "cleanup", "--namespace", "openan", "--release", "openan",
        "--installer", "online", "--dry-run",
    ]) == 1
    err = capsys.readouterr().err
    assert "boom" in err
    assert "Traceback" not in err

    assert c.main([
        "retire", "--namespace", "openan", "--release", "openan",
        "--installer", "cloud", "--values", "missing.json",
    ]) == 1
    err = capsys.readouterr().err
    assert "invalid installer" in err
    assert "Traceback" not in err


def test_cleanup_removes_deprecated_legacy_resources_only(monkeypatch, capsys):
    c = contract()
    kube = use_kube(monkeypatch, c)

    def configmap_document(name, deprecated=False):
        metadata = c.owner_metadata("offline", c.DEPRECATED if deprecated else None)
        metadata["name"] = name
        metadata["namespace"] = "openan"
        return {"metadata": metadata, "data": {}}

    legacy_secret = "openan-llm-keys"
    legacy_cms = ("openan-rc-models", "registry-center-models")
    kube.seed(
        "secret", "openan", legacy_secret,
        c.secret_document(
            "openan", legacy_secret, {"registry-chat": "value"},
            "offline", c.DEPRECATED,
        ),
    )
    for name in legacy_cms:
        kube.seed("configmap", "openan", name, configmap_document(name, True))
    active_secret = "openan-rc-llm-keys-rev-0000000000000001"
    seed_owned_secret(c, kube, "openan", active_secret, installer="offline")
    kube.seed("configmap", "openan", "active-cm", configmap_document("active-cm", False))
    kube.seed("secret", "openan", "foreign-secret", {
        "metadata": {
            "labels": {"app": "operator"},
            "annotations": {c.LIFECYCLE_ANNOTATION: c.DEPRECATED},
        },
        "data": {},
    })
    kube.seed("configmap", "openan", "foreign-cm", {
        "metadata": {
            "labels": {"app": "operator"},
            "annotations": {c.LIFECYCLE_ANNOTATION: c.DEPRECATED},
        },
        "data": {},
    })

    assert c.main([
        "cleanup", "--namespace", "openan", "--release", "openan",
        "--installer", "offline", "--dry-run",
    ]) == 0
    captured = capsys.readouterr()
    out = captured.out
    assert f"cleanup openan/secret/{legacy_secret}" in out
    assert "cleanup openan/configmap/openan-rc-models" in out
    assert "cleanup openan/configmap/registry-center-models" not in out
    assert "not attributable to release openan" in captured.err
    assert "active" not in out
    assert "foreign" not in out
    assert kube.operations == []

    assert c.main([
        "cleanup", "--namespace", "openan", "--release", "openan",
        "--installer", "offline",
    ]) == 0
    deleted = sorted(op for op in kube.operations if op[0] == "delete")
    assert deleted == sorted([
        ("delete", "secret", "openan", legacy_secret),
        ("delete", "configmap", "openan", "openan-rc-models"),
    ])
    for retained in (
        ("secret", "openan", active_secret),
        ("secret", "openan", "foreign-secret"),
        ("configmap", "openan", "active-cm"),
        ("configmap", "openan", "foreign-cm"),
        ("configmap", "openan", "registry-center-models"),
    ):
        assert retained in kube.objects


def test_retire_then_cleanup_legacy_alias_preserves_active_and_foreign(
    monkeypatch, capsys
):
    c = contract()
    kube = use_kube(monkeypatch, c)
    old = "openan-rc-llm-keys-rev-0000000000000001"
    active_rc = "openan-rc-llm-keys-rev-0000000000000002"
    active_oc = "openan-oc-llm-keys-rev-0000000000000003"
    foreign = "openan-rc-llm-keys-rev-0000000000000004"
    seed_owned_secret(c, kube, "openan", old, installer="online")
    seed_owned_secret(c, kube, "openan", active_rc, installer="online")
    seed_owned_secret(c, kube, "openan", active_oc, installer="online")
    kube.seed(
        "secret",
        "openan",
        foreign,
        {
            "metadata": {
                "labels": {c.MANAGED_BY_LABEL: "other"},
                "annotations": {c.LIFECYCLE_ANNOTATION: c.DEPRECATED},
            },
            "data": {},
        },
    )
    old_data_before = copy.deepcopy(kube.objects[("secret", "openan", old)]["data"])

    c.retire_values_resources(
        "openan",
        "openan",
        {
            "registry": {"llm": {"chat": {"existingSecret": active_rc}}},
            "orchestration": {"llm": {"chat": {"existingSecret": active_oc}}},
        },
        "online",
    )
    assert kube.operations == [("patch", "secret", "openan", old)]
    old_doc = kube.objects[("secret", "openan", old)]
    assert old_doc["data"] == old_data_before
    assert old_doc["metadata"]["annotations"][c.LIFECYCLE_ANNOTATION] == c.DEPRECATED
    for current in (active_rc, active_oc):
        annotations = kube.objects[("secret", "openan", current)]["metadata"]["annotations"]
        assert c.LIFECYCLE_ANNOTATION not in annotations

    assert "cleanup-legacy" in c._build_parser().format_help()
    assert c.main([
        "cleanup-legacy", "--namespace", "openan", "--release", "openan",
        "--installer", "online", "--dry-run",
    ]) == 0
    out = capsys.readouterr().out
    assert out.strip().splitlines() == [f"cleanup openan/secret/{old}"]
    assert active_rc not in out and active_oc not in out and foreign not in out
    assert kube.operations == [("patch", "secret", "openan", old)]

    assert c.main([
        "cleanup-legacy", "--namespace", "openan", "--release", "openan",
        "--installer", "online",
    ]) == 0
    assert kube.operations == [
        ("patch", "secret", "openan", old),
        ("delete", "secret", "openan", old),
    ]
    assert ("secret", "openan", old) not in kube.objects
    for preserved in (active_rc, active_oc, foreign):
        assert ("secret", "openan", preserved) in kube.objects


def _owned_configmap(c, kube, name, installer="online", deprecated=True):
    metadata = c.owner_metadata(
        installer, c.DEPRECATED if deprecated else None
    )
    metadata["name"] = name
    metadata["namespace"] = "openan"
    return kube.seed(
        "configmap", "openan", name,
        {"metadata": metadata, "data": {}},
    )


def test_cleanup_scopes_resources_to_release_and_skips_unattributed(
    monkeypatch, capsys
):
    c = contract()
    kube = use_kube(monkeypatch, c)
    alpha_rc = "alpha-rc-llm-keys-rev-0000000000000001"
    alpha_oc = "alpha-oc-llm-keys-rev-0000000000000002"
    beta_rc = "beta-rc-llm-keys-rev-0000000000000003"
    alpha_other = "alpha-llm-keys"
    for name in (alpha_rc, alpha_oc, beta_rc, alpha_other):
        seed_owned_secret(c, kube, "openan", name, deprecated=True)
    _owned_configmap(c, kube, "alpha-rc-models")
    _owned_configmap(c, kube, "beta-rc-models")
    _owned_configmap(c, kube, "registry-center-models")

    assert c.main([
        "cleanup", "--namespace", "openan", "--release", "alpha",
        "--installer", "online", "--dry-run",
    ]) == 0
    captured = capsys.readouterr()
    assert sorted(captured.out.strip().splitlines()) == sorted([
        "cleanup openan/secret/alpha-rc-llm-keys-rev-0000000000000001",
        "cleanup openan/secret/alpha-oc-llm-keys-rev-0000000000000002",
        "cleanup openan/secret/alpha-llm-keys",
        "cleanup openan/configmap/alpha-rc-models",
    ])
    assert "not attributable to release alpha" in captured.err
    assert beta_rc not in captured.out and "beta-rc-models" not in captured.out
    assert "registry-center-models" not in captured.out
    assert kube.operations == []

    assert c.main([
        "cleanup", "--namespace", "openan", "--release", "alpha",
        "--installer", "online",
    ]) == 0
    deleted = sorted(op for op in kube.operations if op[0] == "delete")
    assert deleted == sorted([
        ("delete", "secret", "openan", alpha_rc),
        ("delete", "secret", "openan", alpha_oc),
        ("delete", "secret", "openan", alpha_other),
        ("delete", "configmap", "openan", "alpha-rc-models"),
    ])
    for retained, kind in (
        (beta_rc, "secret"),
        ("beta-rc-models", "configmap"),
        ("registry-center-models", "configmap"),
    ):
        assert (kind, "openan", retained) in kube.objects


def test_cleanup_legacy_shared_secret_only_for_release_openan(monkeypatch, capsys):
    c = contract()
    kube = use_kube(monkeypatch, c)
    legacy = "openan-llm-keys"
    seed_owned_secret(c, kube, "openan", legacy, installer="offline", deprecated=True)

    assert c.main([
        "cleanup", "--namespace", "openan", "--release", "other",
        "--installer", "offline", "--dry-run",
    ]) == 0
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "not attributable to release other" in captured.err
    assert kube.operations == []

    assert c.main([
        "cleanup", "--namespace", "openan", "--release", "openan",
        "--installer", "offline", "--dry-run",
    ]) == 0
    captured = capsys.readouterr()
    assert captured.out.strip().splitlines() == [
        f"cleanup openan/secret/{legacy}"
    ]
    assert kube.operations == []

    assert c.main([
        "cleanup", "--namespace", "openan", "--release", "openan",
        "--installer", "offline",
    ]) == 0
    assert kube.operations == [("delete", "secret", "openan", legacy)]
    assert ("secret", "openan", legacy) not in kube.objects


def test_delete_owned_resource_require_deprecated_refuses_active(monkeypatch):
    c = contract()
    kube = use_kube(monkeypatch, c)
    active = "openan-rc-llm-keys-rev-0000000000000001"
    old = "openan-rc-llm-keys-rev-0000000000000002"
    seed_owned_secret(c, kube, "openan", active)
    with pytest.raises(c.OwnershipConflictError, match="non-deprecated"):
        c.delete_owned_resource(
            "secret", "openan", active,
            installer="online", require_deprecated=True,
        )
    assert kube.operations == []
    assert ("secret", "openan", active) in kube.objects

    seed_owned_secret(c, kube, "openan", old, deprecated=True)
    c.delete_owned_resource(
        "secret", "openan", old,
        installer="online", require_deprecated=True,
    )
    assert kube.operations == [("delete", "secret", "openan", old)]
    assert ("secret", "openan", old) not in kube.objects


def test_cleanup_parser_restricts_installer_choices():
    c = contract()
    parser = c._build_parser()
    with pytest.raises(SystemExit):
        parser.parse_args([
            "cleanup", "--namespace", "openan", "--release", "openan",
            "--installer", "cloud",
        ])
    with pytest.raises(SystemExit):
        parser.parse_args([
            "cleanup-legacy", "--namespace", "openan", "--release", "openan",
            "--installer", "cloud",
        ])
