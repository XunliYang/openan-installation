# Copyright (c) 2026 Huawei Technologies Co., Ltd.
# All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Online wizard LLM contract: revisioned Secrets, Helm gate and keep/clear."""
import base64
import copy
import importlib.util
import json
import re
from pathlib import Path
import subprocess
import sys

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
LLM_SECRET_RE = {
    "registry": re.compile(r"^openan-rc-llm-keys-rev-[0-9a-f]{16}$"),
    "orchestration": re.compile(r"^openan-oc-llm-keys-rev-[0-9a-f]{16}$"),
}
CANONICAL_EMPTY_CAPABILITY = {
    "provider": "openai_compatible",
    "model": "",
    "url": "",
    "existingSecret": "",
    "existingSecretKey": "",
}
CANONICAL_EMPTY_A2AT = {
    "provider": "",
    "model": "",
    "baseUrl": "",
    "existingSecret": "",
    "existingSecretKey": "",
}


def wizard():
    path = ROOT / "containerized/online-install/configure.py"
    spec = importlib.util.spec_from_file_location("guided_config_issue75", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class FakeKubernetes:
    def __init__(self):
        self.objects = {}
        self.operations = []
        self.calls = []
        self.revision = 0

    @staticmethod
    def result(command, returncode=0, stdout="", stderr=""):
        return subprocess.CompletedProcess(command, returncode, stdout, stderr)

    def seed(self, kind, name, document):
        stored = copy.deepcopy(document)
        metadata = stored.setdefault("metadata", {})
        metadata.setdefault("name", name)
        metadata.setdefault("namespace", "openan")
        metadata.setdefault("resourceVersion", str(self.revision + 1))
        stored.setdefault("apiVersion", "v1")
        stored.setdefault("kind", "Secret" if kind == "secret" else "ConfigMap")
        self.objects[(kind, name)] = stored

    def kubectl_json(self, args, stdin=None):
        self.calls.append([str(arg) for arg in args])
        command = ["kubectl", *args]
        if args and args[0] == "get" and len(args) >= 3 and args[1] in ("secret", "configmap"):
            kind = args[1]
            name = args[2]
            obj = self.objects.get((kind, name))
            output = args[args.index("-o") + 1] if "-o" in args else None
            if output == "name":
                if obj is None:
                    if "--ignore-not-found" in args:
                        return self.result(command, 0, "")
                    return self.result(command, 1, "", "NotFound")
                return self.result(command, 0, f"{kind}/{name}\n")
            if obj is None:
                if "--ignore-not-found" in args:
                    return self.result(command, 0, "")
                return self.result(command, 1, "", "not found")
            return self.result(command, 0, json.dumps(obj))
        if args[:2] == ["create", "-f"]:
            document = json.loads(stdin)
            kind = document["kind"].lower()
            name = document["metadata"]["name"]
            key = (kind, name)
            if key in self.objects:
                return self.result(command, 1, "", "AlreadyExists")
            self.revision += 1
            stored = copy.deepcopy(document)
            stored.setdefault("metadata", {})["resourceVersion"] = str(self.revision)
            self.objects[key] = stored
            self.operations.append(("create", kind, name))
            return self.result(command, 0, f"{kind}/{name}\n")
        raise AssertionError(f"Unexpected kubectl call: {args}")


def fake_subprocess(command, **kwargs):
    if command[:2] == ["kubectl", "create"] and "namespace" in command:
        return subprocess.CompletedProcess(
            command, 0,
            json.dumps({"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": "openan"}}),
            "",
        )
    if command[:2] == ["kubectl", "apply"]:
        return subprocess.CompletedProcess(command, 0, "", "")
    raise AssertionError(f"Unexpected subprocess call: {command}")


def configure_llm_run(module, monkeypatch, kubernetes, output, model="model-a", api_key="key-a",
                      llm_choice="now", previous_values=None, helm_bin="helm",
                      validate_hook=None, validation_log=None, asks_override=None,
                      secrets_override=None, optional_override=None,
                      llm_handoff=None, component_choice="all",
                      frontend_choice="workflow-designer"):
    choices = {
        "components": component_choice,
        "frontend image": frontend_choice,
        "Database": "in-cluster",
        "Database backend": "postgresql",
        "Configure LLM now": llm_choice,
        "Use same LLM for orchestration": "yes",
        "Registry signing material": "auto",
        "Enable HTTPS with self-signed certificates": "no",
    }
    enabled = (
        ["registry", "orchestration"] if component_choice == "all"
        else [component_choice]
    )
    tag_asks = []
    if "registry" in enabled:
        tag_asks.append("v1.0.0")
    if "orchestration" in enabled:
        tag_asks.append("v1.0.0")
        if frontend_choice == "portal":
            tag_asks.append("v1.0.0")
    if llm_choice == "now":
        asks = asks_override or (
            tag_asks + [model, "https://llm.example/v1/chat/completions"]
        )
        if component_choice == "orchestration" and not asks_override:
            asks.append("https://registry.example")
        secrets_values = secrets_override or (
            [api_key, "PgSecret9!"]
            + (["AdminPassw0rd!xy"] if "orchestration" in enabled else [])
        )
        optional_values = optional_override or ["", "", ""]
    else:
        asks = asks_override or tag_asks
        if component_choice == "orchestration" and not asks_override:
            asks.append("https://registry.example")
        secrets_values = secrets_override or (
            ["PgSecret9!"]
            + (["AdminPassw0rd!xy"] if "orchestration" in enabled else [])
        )
        optional_values = optional_override or []
    asks = iter(asks)
    secrets = iter(secrets_values)
    optional = iter(optional_values)
    monkeypatch.setattr(module, "_kubectl_json", kubernetes.kubectl_json)
    monkeypatch.setattr(module.llm_contract, "_kubectl_json", kubernetes.kubectl_json)
    monkeypatch.setattr(module.subprocess, "run", fake_subprocess)
    monkeypatch.setattr(module, "choose", lambda label, options, default: choices[label])
    monkeypatch.setattr(module, "ask", lambda *args, **kwargs: next(asks))
    monkeypatch.setattr(module, "ask_optional", lambda *args, **kwargs: next(optional))
    monkeypatch.setattr(module, "secret_input", lambda *args, **kwargs: next(secrets))
    monkeypatch.setattr(module, "probe_llm", lambda *args, **kwargs: True)
    monkeypatch.setattr(module, "has_default_storageclass", lambda: True)

    def fake_validate(chart_dir, release, namespace, values_text, helm_bin="helm"):
        if validation_log is not None:
            validation_log.append({
                "operations_before": list(kubernetes.operations),
                "calls_before": list(kubernetes.calls),
                "values_text": values_text,
                "helm_bin": helm_bin,
            })
        if validate_hook is not None:
            return validate_hook(chart_dir, release, namespace, values_text, helm_bin=helm_bin)
        return ""

    monkeypatch.setattr(module.llm_contract, "validate_helm_render", fake_validate)
    module.configure("openan", "openan", output, tag="tested",
                     previous_values=previous_values, helm_bin=helm_bin,
                     llm_handoff=llm_handoff)


def secret_values(kubernetes, name):
    document = kubernetes.objects[("secret", name)]
    return {key: base64.b64decode(value).decode() for key, value in document["data"].items()}


def assert_unified_owner(document):
    metadata = document["metadata"]
    assert metadata["labels"] == {"app.kubernetes.io/managed-by": "openan-installer"}
    assert metadata["annotations"] == {"openan.kubernetes.io/installer": "online"}


def previous_llm_values(revision="rev-0000000000000001", registry_ref="",
                        orchestration_ref="", a2at_ref=""):
    def llm_block(secret, component):
        return {
            capability: {
                "provider": "openai_compatible",
                "model": "model-a",
                "url": "https://llm.example/v1/chat/completions",
                "existingSecret": secret,
                "existingSecretKey": f"{component}-llm-{capability}-api-key",
            }
            for capability in ("chat", "embed", "rerank")
        }

    return {
        "registry": {
            "llm": llm_block(registry_ref, "registry"),
            "llmRevision": revision,
        },
        "orchestration": {
            "llm": llm_block(orchestration_ref, "orchestration"),
            "llmRevision": revision,
            "a2atLlm": {
                "provider": "openai",
                "model": "a2at-model",
                "baseUrl": "https://a2at.example/v1",
                "existingSecret": a2at_ref,
                "existingSecretKey": "orchestration-a2at-api-key",
            },
        },
    }


def seed_owned_secret(module, kubernetes, name, deprecated=False):
    document = module.llm_contract.secret_document(
        "openan", name, {"test": "value"}, "online"
    )
    if deprecated:
        document["metadata"]["annotations"][
            module.llm_contract.LIFECYCLE_ANNOTATION
        ] = module.llm_contract.DEPRECATED
    kubernetes.seed("secret", name, document)


def _previous_wrong_secret_type():
    values = previous_llm_values()
    values["registry"]["llm"]["chat"]["existingSecret"] = 123
    return values


def _previous_wrong_a2at_type():
    values = previous_llm_values()
    values["orchestration"]["a2atLlm"]["existingSecret"] = ["not", "a", "string"]
    return values


def _previous_wrong_revision_type():
    values = previous_llm_values()
    values["registry"]["llmRevision"] = 7
    return values


def _previous_invalid_revision():
    values = previous_llm_values()
    values["registry"]["llmRevision"] = "legacy-revision"
    return values


def _previous_empty_revision_with_ref():
    return previous_llm_values(
        revision="", registry_ref="openan-rc-llm-keys-rev-0000000000000001"
    )


def test_first_configure_creates_revisioned_llm_secrets_and_chart_model_values(
        tmp_path, monkeypatch, capsys):
    module = wizard()
    kubernetes = FakeKubernetes()
    validation_log = []
    output = tmp_path / "run1.json"
    configure_llm_run(module, monkeypatch, kubernetes, output, "model-a", "key-a",
                      validation_log=validation_log)

    assert len(validation_log) == 1
    assert validation_log[0]["operations_before"] == []
    assert validation_log[0]["calls_before"] == []
    assert validation_log[0]["helm_bin"] == "helm"

    values = json.loads(output.read_text(encoding="utf-8"))
    rc_secret = values["registry"]["llm"]["chat"]["existingSecret"]
    oc_secret = values["orchestration"]["llm"]["chat"]["existingSecret"]
    assert LLM_SECRET_RE["registry"].fullmatch(rc_secret)
    assert LLM_SECRET_RE["orchestration"].fullmatch(oc_secret)
    assert rc_secret != oc_secret
    assert values["registry"]["llm"]["chat"] == {
        "provider": "openai_compatible",
        "model": "model-a",
        "url": "https://llm.example/v1/chat/completions",
        "existingSecret": rc_secret,
        "existingSecretKey": "registry-llm-chat-api-key",
    }
    assert values["orchestration"]["llm"]["chat"] == {
        "provider": "openai_compatible",
        "model": "model-a",
        "url": "https://llm.example/v1/chat/completions",
        "existingSecret": oc_secret,
        "existingSecretKey": "orchestration-llm-chat-api-key",
    }
    for component in ("registry", "orchestration"):
        assert values[component]["llm"]["embed"] == CANONICAL_EMPTY_CAPABILITY
        assert values[component]["llm"]["rerank"] == CANONICAL_EMPTY_CAPABILITY
        assert not values[component].get("modelsConfigMap")
        assert values[component]["llmRevision"].startswith("rev-")
    assert values["orchestration"]["a2atLlm"] == CANONICAL_EMPTY_A2AT

    assert secret_values(kubernetes, rc_secret) == {
        "registry-llm-chat-api-key": "key-a",
    }
    assert secret_values(kubernetes, oc_secret) == {
        "orchestration-llm-chat-api-key": "key-a",
    }
    assert_unified_owner(kubernetes.objects[("secret", rc_secret)])
    assert_unified_owner(kubernetes.objects[("secret", oc_secret)])
    assert "LLM_CHAT_API_KEY" not in secret_values(kubernetes, "openan-rc-runtime")
    assert "LLM_CHAT_API_KEY" not in secret_values(kubernetes, "openan-oc-runtime")
    assert not any(kind == "configmap" for kind, _ in kubernetes.objects)
    assert all(op[0] == "create" and op[1] == "secret" for op in kubernetes.operations)
    assert "key-a" not in capsys.readouterr().out


def test_rerun_creates_new_llm_revisions_and_preserves_runtime_and_old_secrets(
        tmp_path, monkeypatch, capsys):
    module = wizard()
    kubernetes = FakeKubernetes()
    configure_llm_run(module, monkeypatch, kubernetes, tmp_path / "run1.json", "model-a", "key-a")
    run1 = json.loads((tmp_path / "run1.json").read_text(encoding="utf-8"))
    old_rc = run1["registry"]["llm"]["chat"]["existingSecret"]
    old_oc = run1["orchestration"]["llm"]["chat"]["existingSecret"]
    runtime_before = {
        name: copy.deepcopy(kubernetes.objects[("secret", name)])
        for name in ("openan-rc-runtime", "openan-oc-runtime")
    }
    old_llm_before = {
        name: copy.deepcopy(kubernetes.objects[("secret", name)])
        for name in (old_rc, old_oc)
    }
    kubernetes.operations.clear()

    configure_llm_run(module, monkeypatch, kubernetes, tmp_path / "run2.json", "model-b", "key-b")
    run2 = json.loads((tmp_path / "run2.json").read_text(encoding="utf-8"))
    output_text = capsys.readouterr().out

    new_rc = run2["registry"]["llm"]["chat"]["existingSecret"]
    new_oc = run2["orchestration"]["llm"]["chat"]["existingSecret"]
    assert new_rc != old_rc and LLM_SECRET_RE["registry"].fullmatch(new_rc)
    assert new_oc != old_oc and LLM_SECRET_RE["orchestration"].fullmatch(new_oc)
    assert secret_values(kubernetes, new_rc) == {"registry-llm-chat-api-key": "key-b"}
    assert secret_values(kubernetes, new_oc) == {"orchestration-llm-chat-api-key": "key-b"}
    for name, before in old_llm_before.items():
        assert kubernetes.objects[("secret", name)] == before
    for name, before in runtime_before.items():
        assert kubernetes.objects[("secret", name)] == before
    assert run2["registry"]["llmRevision"] != run1["registry"]["llmRevision"]
    assert run2["orchestration"]["llmRevision"] != run1["orchestration"]["llmRevision"]
    assert all(op[0] == "create" for op in kubernetes.operations)
    assert ("create", "secret", new_rc) in kubernetes.operations
    assert ("create", "secret", new_oc) in kubernetes.operations
    assert not any(op[1] == "configmap" for op in kubernetes.operations)
    assert "key-a" not in output_text and "key-b" not in output_text


def test_keep_preserves_previous_llm_values_and_creates_no_llm_secret(tmp_path, monkeypatch):
    module = wizard()
    kubernetes = FakeKubernetes()
    configure_llm_run(module, monkeypatch, kubernetes, tmp_path / "run1.json", "model-a", "key-a")
    previous = json.loads((tmp_path / "run1.json").read_text(encoding="utf-8"))
    llm_secrets_before = sorted(
        name for kind, name in kubernetes.objects
        if kind == "secret" and "-llm-keys-" in name
    )
    kubernetes.operations.clear()

    configure_llm_run(module, monkeypatch, kubernetes, tmp_path / "keep.json",
                      llm_choice="keep", previous_values=previous)
    kept = json.loads((tmp_path / "keep.json").read_text(encoding="utf-8"))

    for component in ("registry", "orchestration"):
        assert kept[component]["llm"] == previous[component]["llm"]
        assert kept[component]["llmRevision"] == previous[component]["llmRevision"]
        assert not kept[component].get("modelsConfigMap")
    assert kept["orchestration"]["a2atLlm"] == previous["orchestration"]["a2atLlm"]
    llm_secrets_after = sorted(
        name for kind, name in kubernetes.objects
        if kind == "secret" and "-llm-keys-" in name
    )
    assert llm_secrets_after == llm_secrets_before
    assert kubernetes.operations == []


def test_clear_uses_placeholder_plan_and_creates_no_llm_secret(tmp_path, monkeypatch):
    module = wizard()
    kubernetes = FakeKubernetes()
    configure_llm_run(module, monkeypatch, kubernetes, tmp_path / "clear.json",
                      llm_choice="clear")
    values = json.loads((tmp_path / "clear.json").read_text(encoding="utf-8"))
    placeholder = module.llm_contract.placeholder_plan_components(["registry", "orchestration"])

    for component in ("registry", "orchestration"):
        assert values[component]["llm"] == placeholder[component].values["llm"]
        assert values[component]["llmRevision"] == ""
        assert not values[component].get("modelsConfigMap")
    assert values["orchestration"]["a2atLlm"] == CANONICAL_EMPTY_A2AT
    assert values["registry"]["llm"]["chat"]["model"] == "your-chat-model"
    assert values["registry"]["llm"]["chat"]["existingSecret"] == ""
    assert not any("-llm-keys-" in name for kind, name in kubernetes.objects if kind == "secret")
    assert all(op[0] == "create" and op[1] == "secret" for op in kubernetes.operations)
    assert not any("LLM_CHAT_API_KEY" in secret_values(kubernetes, name)
                   for name in ("openan-rc-runtime", "openan-oc-runtime"))


def test_clear_with_previous_values_leaves_old_llm_secrets_for_retirement(
        tmp_path, monkeypatch):
    module = wizard()
    kubernetes = FakeKubernetes()
    configure_llm_run(module, monkeypatch, kubernetes, tmp_path / "run1.json", "model-a", "key-a")
    previous = json.loads((tmp_path / "run1.json").read_text(encoding="utf-8"))
    old_rc = previous["registry"]["llm"]["chat"]["existingSecret"]
    old_oc = previous["orchestration"]["llm"]["chat"]["existingSecret"]
    old_before = {
        name: copy.deepcopy(kubernetes.objects[("secret", name)])
        for name in (old_rc, old_oc)
    }
    kubernetes.operations.clear()

    configure_llm_run(module, monkeypatch, kubernetes, tmp_path / "clear.json",
                      llm_choice="clear", previous_values=previous)
    values = json.loads((tmp_path / "clear.json").read_text(encoding="utf-8"))
    assert values["registry"]["llmRevision"] == ""
    assert values["orchestration"]["llmRevision"] == ""
    for name, before in old_before.items():
        assert kubernetes.objects[("secret", name)] == before
    assert kubernetes.operations == []


def test_keep_rejects_legacy_previous_values_before_any_mutation(tmp_path, monkeypatch):
    module = wizard()
    kubernetes = FakeKubernetes()
    legacy = {
        "registry": {
            "llm": {"chat": {"existingSecret": "openan-rc-llm-keys",
                             "existingSecretKey": "registry-llm-chat-api-key"}},
            "llmRevision": "legacy-revision",
        },
        "orchestration": {
            "llm": {"chat": {"existingSecret": "openan-oc-llm-keys",
                             "existingSecretKey": "orchestration-llm-chat-api-key"}},
            "llmRevision": "legacy-revision",
        },
    }
    output = tmp_path / "keep.json"
    with pytest.raises(ValueError, match="migrate-legacy") as error:
        configure_llm_run(module, monkeypatch, kubernetes, output,
                          llm_choice="keep", previous_values=legacy)
    message = str(error.value)
    assert "now" in message and "clear" in message
    assert kubernetes.operations == []
    assert kubernetes.calls == []
    assert not output.exists()


def test_helm_render_failure_blocks_all_kubectl_and_output(tmp_path, monkeypatch):
    module = wizard()
    kubernetes = FakeKubernetes()
    output = tmp_path / "values.json"

    def fail(*args, **kwargs):
        raise module.llm_contract.HelmRenderError("helm lint failed (exit 1): bad values")

    with pytest.raises(module.llm_contract.HelmRenderError, match="helm lint failed"):
        configure_llm_run(module, monkeypatch, kubernetes, output, validate_hook=fail)
    assert kubernetes.operations == []
    assert kubernetes.calls == []
    assert not output.exists()


def test_foreign_secret_preflight_conflict_blocks_all_mutations(tmp_path, monkeypatch):
    module = wizard()
    kubernetes = FakeKubernetes()
    kubernetes.seed("secret", "openan-pg", {
        "metadata": {"labels": {"app": "operator"}, "annotations": {}},
        "data": {},
    })
    output = tmp_path / "values.json"
    with pytest.raises(module.llm_contract.OwnershipConflictError, match="Secret openan/openan-pg"):
        configure_llm_run(module, monkeypatch, kubernetes, output)
    assert kubernetes.operations == []
    assert not output.exists()


@pytest.mark.parametrize("configmap_name", [
    "registry-center-models",
    "orchestration-center-models",
    "registry-center-config",
    "orchestration-center-config",
    "openan-frontend-nginx-config",
])
def test_foreign_chart_configmap_preflight_conflict_blocks_all_mutations(
        tmp_path, monkeypatch, configmap_name):
    module = wizard()
    kubernetes = FakeKubernetes()
    kubernetes.seed("configmap", configmap_name, {
        "metadata": {"labels": {"app": "operator"}, "annotations": {}},
        "data": {},
    })
    output = tmp_path / "values.json"
    with pytest.raises(module.llm_contract.OwnershipConflictError, match="ConfigMap"):
        configure_llm_run(module, monkeypatch, kubernetes, output)
    assert kubernetes.operations == []
    assert not output.exists()


@pytest.mark.parametrize("component_choice,ignored_configmap", [
    ("registry", "orchestration-center-config"),
    ("orchestration", "registry-center-config"),
])
def test_disabled_component_chart_configmap_preflight_ignored(
        tmp_path, monkeypatch, component_choice, ignored_configmap):
    module = wizard()
    kubernetes = FakeKubernetes()
    kubernetes.seed("configmap", ignored_configmap, {
        "metadata": {"labels": {"app": "operator"}, "annotations": {}},
        "data": {},
    })
    output = tmp_path / "values.json"
    configure_llm_run(
        module, monkeypatch, kubernetes, output,
        component_choice=component_choice,
    )
    assert output.exists()


def test_portal_frontend_ignores_nginx_configmap_preflight(
        tmp_path, monkeypatch):
    module = wizard()
    kubernetes = FakeKubernetes()
    kubernetes.seed("configmap", "openan-frontend-nginx-config", {
        "metadata": {"labels": {"app": "operator"}, "annotations": {}},
        "data": {},
    })
    output = tmp_path / "values.json"
    configure_llm_run(
        module, monkeypatch, kubernetes, output,
        frontend_choice="portal",
    )
    assert output.exists()


def test_foreign_revisioned_llm_secret_collision_blocks_all_mutations(tmp_path, monkeypatch):
    module = wizard()
    kubernetes = FakeKubernetes()
    revision = "rev-0000000000000001"
    monkeypatch.setattr(module.llm_contract, "new_revision", lambda: revision)
    existing_name = module.llm_contract.secret_name("openan", "registry", revision)
    kubernetes.seed("secret", existing_name, {
        "metadata": {"labels": {"app": "operator"}, "annotations": {}},
        "data": {},
    })
    output = tmp_path / "values.json"
    with pytest.raises(module.llm_contract.OwnershipConflictError, match="not owned"):
        configure_llm_run(module, monkeypatch, kubernetes, output)
    assert kubernetes.operations == []
    assert not output.exists()


def test_active_owned_revisioned_llm_secret_collision_blocks_all_mutations(
        tmp_path, monkeypatch):
    module = wizard()
    kubernetes = FakeKubernetes()
    revision = "rev-0000000000000001"
    monkeypatch.setattr(module.llm_contract, "new_revision", lambda: revision)
    existing_name = module.llm_contract.secret_name("openan", "registry", revision)
    seed_owned_secret(module, kubernetes, existing_name)
    output = tmp_path / "values.json"
    with pytest.raises(module.llm_contract.OwnershipConflictError, match="already exists"):
        configure_llm_run(module, monkeypatch, kubernetes, output)
    assert kubernetes.operations == []
    assert not output.exists()


def test_keep_rejects_keep_without_previous_values(tmp_path, monkeypatch):
    module = wizard()
    kubernetes = FakeKubernetes()
    output = tmp_path / "keep.json"
    with pytest.raises(ValueError, match="requires previous values"):
        configure_llm_run(module, monkeypatch, kubernetes, output, llm_choice="keep")
    assert kubernetes.operations == []
    assert not output.exists()


@pytest.mark.parametrize("llm_choice", ["now", "clear"])
def test_configure_and_clear_ignore_unreadable_handoff(
        tmp_path, monkeypatch, llm_choice):
    module = wizard()
    kubernetes = FakeKubernetes()
    handoff = tmp_path / "missing-handoff.json"
    output = tmp_path / llm_choice / "values.json"
    output.parent.mkdir()
    configure_llm_run(
        module, monkeypatch, kubernetes, output,
        llm_choice=llm_choice, llm_handoff=handoff,
    )
    assert output.exists()
    assert not handoff.exists()


def test_keep_ignores_unreadable_handoff_when_previous_values_are_canonical(
        tmp_path, monkeypatch):
    module = wizard()
    kubernetes = FakeKubernetes()
    configure_llm_run(module, monkeypatch, kubernetes, tmp_path / "run1.json",
                      "model-a", "key-a")
    previous = json.loads((tmp_path / "run1.json").read_text(encoding="utf-8"))
    handoff = tmp_path / "stale-missing-handoff.json"
    configure_llm_run(
        module, monkeypatch, kubernetes, tmp_path / "keep.json",
        llm_choice="keep", previous_values=previous, llm_handoff=handoff,
    )
    assert (tmp_path / "keep.json").exists()
    assert not handoff.exists()


def test_keep_rejects_inline_api_key_in_previous_values(tmp_path, monkeypatch):
    module = wizard()
    kubernetes = FakeKubernetes()
    previous = previous_llm_values()
    previous["registry"]["llm"]["chat"]["apiKey"] = "INLINE_REGISTRY_SECRET"
    previous["orchestration"]["a2atLlm"]["apiKey"] = "INLINE_A2AT_SECRET"
    output = tmp_path / "keep.json"
    with pytest.raises(ValueError, match="unsupported fields") as error:
        configure_llm_run(module, monkeypatch, kubernetes, output,
                          llm_choice="keep", previous_values=previous)
    message = str(error.value)
    assert "inline apiKey" in message
    assert "INLINE_REGISTRY_SECRET" not in message
    assert "INLINE_A2AT_SECRET" not in message
    assert kubernetes.operations == []
    assert kubernetes.calls == []
    assert not output.exists()


@pytest.mark.parametrize(
    "build_previous,match",
    [
        pytest.param(_previous_wrong_secret_type, "must be a string", id="secret-type"),
        pytest.param(_previous_wrong_a2at_type, "must be a string", id="a2at-type"),
        pytest.param(_previous_wrong_revision_type, "must be a string", id="revision-type"),
        pytest.param(_previous_invalid_revision, "llmRevision", id="revision-format"),
        pytest.param(_previous_empty_revision_with_ref, "empty llmRevision", id="empty-with-ref"),
    ],
)
def test_keep_rejects_wrong_previous_field_types_and_revision(
        tmp_path, monkeypatch, build_previous, match):
    module = wizard()
    kubernetes = FakeKubernetes()
    output = tmp_path / "keep.json"
    with pytest.raises(ValueError, match=match):
        configure_llm_run(module, monkeypatch, kubernetes, output,
                          llm_choice="keep", previous_values=build_previous())
    assert kubernetes.operations == []
    assert kubernetes.calls == []
    assert not output.exists()


def test_keep_preflight_missing_llm_secret_ref_fails_zero_mutation(tmp_path, monkeypatch):
    module = wizard()
    kubernetes = FakeKubernetes()
    previous = previous_llm_values(
        registry_ref="openan-rc-llm-keys-rev-0000000000000001"
    )
    output = tmp_path / "keep.json"
    with pytest.raises(ValueError, match="missing"):
        configure_llm_run(module, monkeypatch, kubernetes, output,
                          llm_choice="keep", previous_values=previous)
    assert kubernetes.operations == []
    assert not output.exists()


def test_keep_preflight_deprecated_llm_secret_ref_fails_zero_mutation(tmp_path, monkeypatch):
    module = wizard()
    kubernetes = FakeKubernetes()
    name = "openan-rc-llm-keys-rev-0000000000000001"
    seed_owned_secret(module, kubernetes, name, deprecated=True)
    previous = previous_llm_values(registry_ref=name)
    output = tmp_path / "keep.json"
    with pytest.raises(module.llm_contract.OwnershipConflictError, match="deprecated"):
        configure_llm_run(module, monkeypatch, kubernetes, output,
                          llm_choice="keep", previous_values=previous)
    assert kubernetes.operations == []
    assert not output.exists()


def test_keep_preflight_foreign_llm_secret_ref_fails_zero_mutation(tmp_path, monkeypatch):
    module = wizard()
    kubernetes = FakeKubernetes()
    name = "openan-rc-llm-keys-rev-0000000000000001"
    kubernetes.seed("secret", name, {
        "metadata": {"labels": {"app": "operator"}, "annotations": {}},
        "data": {},
    })
    previous = previous_llm_values(registry_ref=name)
    output = tmp_path / "keep.json"
    with pytest.raises(module.llm_contract.OwnershipConflictError, match="not owned"):
        configure_llm_run(module, monkeypatch, kubernetes, output,
                          llm_choice="keep", previous_values=previous)
    assert kubernetes.operations == []
    assert not output.exists()


@pytest.mark.parametrize("seed_mode,match,error_type", [
    ("missing", "missing", ValueError),
    ("deprecated", "deprecated", "ownership"),
    ("foreign", "not owned", "ownership"),
])
def test_keep_preflights_a2at_secret_ref(tmp_path, monkeypatch, seed_mode, match, error_type):
    module = wizard()
    kubernetes = FakeKubernetes()
    name = "openan-oc-llm-keys-rev-0000000000000002"
    if seed_mode == "deprecated":
        seed_owned_secret(module, kubernetes, name, deprecated=True)
    elif seed_mode == "foreign":
        kubernetes.seed("secret", name, {
            "metadata": {"labels": {"app": "operator"}, "annotations": {}},
            "data": {},
        })
    previous = previous_llm_values(a2at_ref=name)
    output = tmp_path / "keep.json"
    expected = (module.llm_contract.OwnershipConflictError
                if error_type == "ownership" else ValueError)
    with pytest.raises(expected, match=match):
        configure_llm_run(module, monkeypatch, kubernetes, output,
                          llm_choice="keep", previous_values=previous)
    assert kubernetes.operations == []
    assert not output.exists()


def test_sanitize_previous_values_rejects_inline_api_key():
    module = wizard()
    raw = previous_llm_values(
        registry_ref="openan-rc-llm-keys-rev-0000000000000001",
        orchestration_ref="openan-oc-llm-keys-rev-0000000000000002",
    )
    raw["registry"]["llm"]["chat"]["apiKey"] = "INLINE_REGISTRY_SECRET"
    with pytest.raises(ValueError, match="inline apiKey") as error:
        module.sanitize_previous_values(raw)
    assert "INLINE_REGISTRY_SECRET" not in str(error.value)

    a2at_raw = previous_llm_values(
        registry_ref="openan-rc-llm-keys-rev-0000000000000001",
        orchestration_ref="openan-oc-llm-keys-rev-0000000000000002",
        a2at_ref="openan-oc-llm-keys-rev-0000000000000002",
    )
    a2at_raw["orchestration"]["a2atLlm"]["apiKey"] = "INLINE_A2AT_SECRET"
    with pytest.raises(ValueError, match="inline apiKey") as error:
        module.sanitize_previous_values(a2at_raw)
    assert "INLINE_A2AT_SECRET" not in str(error.value)

    empty_raw = previous_llm_values(
        registry_ref="openan-rc-llm-keys-rev-0000000000000001",
        orchestration_ref="openan-oc-llm-keys-rev-0000000000000002",
    )
    empty_raw["registry"]["llm"]["chat"]["apiKey"] = ""
    sanitized = module.sanitize_previous_values(empty_raw)
    assert "apiKey" not in sanitized["registry"]["llm"]["chat"]


def test_sanitize_previous_values_strips_non_llm_secrets_and_unknown_fields():
    module = wizard()
    raw = {
        "registry": {
            "llmRevision": "rev-0000000000000001",
            "llm": {
                "chat": {
                    "provider": "openai_compatible",
                    "model": "model-a",
                    "url": "https://llm.example/v1/chat/completions",
                    "existingSecret": "openan-rc-llm-keys-rev-0000000000000001",
                    "existingSecretKey": "registry-llm-chat-api-key",
                },
            },
            "image": {"tag": "v1.0.0"},
        },
        "orchestration": {
            "llmRevision": "rev-0000000000000001",
            "llm": {
                "chat": {
                    "provider": "openai_compatible",
                    "model": "model-a",
                    "url": "https://llm.example/v1/chat/completions",
                    "existingSecret": "openan-oc-llm-keys-rev-0000000000000002",
                    "existingSecretKey": "orchestration-llm-chat-api-key",
                },
            },
            "a2atLlm": {
                "provider": "openai",
                "model": "a2at-model",
                "baseUrl": "https://a2at.example/v1",
                "existingSecret": "openan-oc-llm-keys-rev-0000000000000002",
                "existingSecretKey": "orchestration-a2at-api-key",
            },
        },
        "database": {"existingSecret": "openan-pg", "password": "DB_PASSWORD_SECRET"},
        "adminPassword": "ADMIN_PASSWORD_SECRET",
        "ingress": {"tls": {"secretName": "openan-public-tls"}},
    }
    sanitized = module.sanitize_previous_values(raw)
    serialized = json.dumps(sanitized)
    for secret in ("DB_PASSWORD_SECRET", "ADMIN_PASSWORD_SECRET"):
        assert secret not in serialized
    assert set(sanitized) == {"registry", "orchestration"}
    assert sanitized["registry"]["llm"]["chat"]["existingSecret"] == (
        "openan-rc-llm-keys-rev-0000000000000001"
    )
    assert "apiKey" not in sanitized["registry"]["llm"]["chat"]
    assert "apiKey" not in sanitized["orchestration"]["a2atLlm"]
    assert "image" not in sanitized["registry"]
    assert module.sanitize_previous_values(None) is None


def test_sanitize_previous_values_cli_reads_stdin_and_writes_safe_json():
    raw = {
        "registry": {
            "llmRevision": "rev-0000000000000001",
            "llm": {
                "chat": {
                    "provider": "openai_compatible",
                    "model": "model-a",
                    "url": "https://llm.example/v1/chat/completions",
                    "existingSecret": "openan-rc-llm-keys-rev-0000000000000001",
                    "existingSecretKey": "registry-llm-chat-api-key",
                },
            },
        },
        "database": {"password": "CLI_DB_SECRET"},
    }
    result = subprocess.run(
        [sys.executable, str(ROOT / "containerized/online-install/configure.py"),
         "--sanitize-previous-values"],
        input=json.dumps(raw), capture_output=True, text=True, encoding="utf-8",
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    assert "CLI_DB_SECRET" not in result.stdout
    sanitized = json.loads(result.stdout)
    assert sanitized["registry"]["llm"]["chat"]["existingSecret"] == (
        "openan-rc-llm-keys-rev-0000000000000001"
    )


def test_sanitize_previous_values_cli_rejects_inline_api_key():
    raw = {
        "registry": {
            "llmRevision": "rev-0000000000000001",
            "llm": {
                "chat": {
                    "provider": "openai_compatible",
                    "model": "model-a",
                    "url": "https://llm.example/v1/chat/completions",
                    "existingSecret": "openan-rc-llm-keys-rev-0000000000000001",
                    "existingSecretKey": "registry-llm-chat-api-key",
                    "apiKey": "CLI_INLINE_SECRET",
                },
            },
        },
    }
    result = subprocess.run(
        [sys.executable, str(ROOT / "containerized/online-install/configure.py"),
         "--sanitize-previous-values"],
        input=json.dumps(raw), capture_output=True, text=True, encoding="utf-8",
        timeout=30,
    )
    assert result.returncode != 0
    assert "inline apiKey" in result.stderr
    assert "CLI_INLINE_SECRET" not in result.stdout + result.stderr
    assert result.stdout == ""


def test_sanitize_previous_values_shell_pipe_never_writes_raw_secrets(tmp_path):
    import os
    import shutil
    if os.name == "nt":
        git_bash = Path("C:/Program Files/Git/bin/bash.exe")
        bash = str(git_bash) if git_bash.exists() else (
            os.environ.get("BASH_BIN") or shutil.which("bash")
        )
    else:
        bash = os.environ.get("BASH_BIN") or shutil.which("bash")
    if not bash:
        pytest.skip("bash unavailable")
    probe = subprocess.run([bash, "-c", "echo ok"], capture_output=True, text=True,
                           encoding="utf-8", timeout=15)
    if probe.returncode != 0 or "ok" not in probe.stdout:
        pytest.skip("bash unusable")
    raw = {
        "registry": {
            "llmRevision": "rev-0000000000000001",
            "llm": {
                "chat": {
                    "provider": "openai_compatible",
                    "model": "model-a",
                    "url": "https://llm.example/v1/chat/completions",
                    "existingSecret": "openan-rc-llm-keys-rev-0000000000000001",
                    "existingSecretKey": "registry-llm-chat-api-key",
                },
            },
        },
        "database": {"password": "PIPE_DB_SECRET"},
    }
    raw_path = tmp_path / "helm-values.json"
    raw_path.write_text(json.dumps(raw), encoding="utf-8")
    out_path = tmp_path / "sanitized.json"
    script = (
        "set -euo pipefail\n"
        "helm() { cat \"$RAW_INPUT\"; }\n"
        "export -f helm\n"
        "helm get values openan -n openan -o json | "
        "\"$PYTHON_BIN\" \"$CONFIGURE_PY\" --sanitize-previous-values > \"$OUTPUT_PATH\"\n"
    )
    env = dict(
        os.environ,
        RAW_INPUT=raw_path.as_posix(),
        PYTHON_BIN=Path(sys.executable).as_posix(),
        CONFIGURE_PY=Path(
            ROOT / "containerized/online-install/configure.py"
        ).as_posix(),
        OUTPUT_PATH=out_path.as_posix(),
    )
    result = subprocess.run([bash, "-c", script], capture_output=True, text=True,
                            encoding="utf-8", timeout=30, env=env)
    assert result.returncode == 0, result.stderr
    text = out_path.read_text(encoding="utf-8")
    assert "PIPE_DB_SECRET" not in text
    sanitized = json.loads(text)
    assert sanitized["registry"]["llm"]["chat"]["existingSecret"] == (
        "openan-rc-llm-keys-rev-0000000000000001"
    )


def test_wizard_generated_values_pass_real_helm_lint_and_render_chart_model_configmaps(
        tmp_path, monkeypatch):
    from test_deployment_contract import CHART, HELM
    if not HELM:
        pytest.skip("Set HELM_BIN")
    module = wizard()
    kubernetes = FakeKubernetes()
    output = tmp_path / "values.json"
    choices = {
        "components": "all",
        "frontend image": "workflow-designer",
        "Database": "in-cluster",
        "Database backend": "postgresql",
        "Configure LLM now": "now",
        "Use same LLM for orchestration": "yes",
        "Registry signing material": "auto",
        "Enable HTTPS with self-signed certificates": "no",
    }
    asks = iter(["v1.0.0", "v1.0.0", "model-b", "https://llm.example/v1/chat/completions"])
    secrets = iter(["key-b", "PgSecret9!", "AdminPassw0rd!xy"])
    optional = iter(["", "", ""])
    monkeypatch.setattr(module, "_kubectl_json", kubernetes.kubectl_json)
    monkeypatch.setattr(module.llm_contract, "_kubectl_json", kubernetes.kubectl_json)
    monkeypatch.setattr(module, "choose", lambda label, options, default: choices[label])
    monkeypatch.setattr(module, "ask", lambda *args, **kwargs: next(asks))
    monkeypatch.setattr(module, "ask_optional", lambda *args, **kwargs: next(optional))
    monkeypatch.setattr(module, "secret_input", lambda *args, **kwargs: next(secrets))
    monkeypatch.setattr(module, "probe_llm", lambda *args, **kwargs: True)
    monkeypatch.setattr(module, "has_default_storageclass", lambda: True)
    real_run = subprocess.run

    def dispatch_run(command, **kwargs):
        argv = [str(part) for part in command]
        if argv and argv[0] == HELM:
            return real_run(command, **kwargs)
        if argv[:2] == ["kubectl", "create"] and "namespace" in argv:
            return subprocess.CompletedProcess(
                command, 0,
                json.dumps({"apiVersion": "v1", "kind": "Namespace",
                            "metadata": {"name": "openan"}}),
                "",
            )
        if argv[:2] == ["kubectl", "apply"]:
            return subprocess.CompletedProcess(command, 0, "", "")
        raise AssertionError(f"Unexpected subprocess call: {command}")

    monkeypatch.setattr(module.subprocess, "run", dispatch_run)
    module.configure("openan", "openan", output, tag="tested", helm_bin=HELM)
    values = json.loads(output.read_text(encoding="utf-8"))
    rc_secret = values["registry"]["llm"]["chat"]["existingSecret"]
    oc_secret = values["orchestration"]["llm"]["chat"]["existingSecret"]
    assert LLM_SECRET_RE["registry"].fullmatch(rc_secret)
    assert LLM_SECRET_RE["orchestration"].fullmatch(oc_secret)
    assert not any(kind == "configmap" for kind, _ in kubernetes.objects)

    lint = real_run(
        [HELM, "lint", str(CHART), "--namespace", "openan", "-f", str(output)],
        capture_output=True, text=True, encoding="utf-8", timeout=60,
    )
    assert lint.returncode == 0, lint.stdout + lint.stderr
    rendered = real_run(
        [HELM, "template", "openan", str(CHART), "--namespace", "openan", "-f", str(output)],
        capture_output=True, text=True, encoding="utf-8", timeout=60,
    )
    assert rendered.returncode == 0, rendered.stderr
    docs = {doc["metadata"]["name"]: doc for doc in yaml.safe_load_all(rendered.stdout)
            if isinstance(doc, dict)}
    assert '"model-b"' in docs["registry-center-models"]["data"]["models.yaml"]
    assert '"model-b"' in docs["orchestration-center-models"]["data"]["models.yaml"]
    for component, env_name, secret_name, key_name in (
        ("registry-center", "LLM_CHAT_API_KEY", rc_secret, "registry-llm-chat-api-key"),
        ("orchestration-center", "LLM_CHAT_API_KEY", oc_secret, "orchestration-llm-chat-api-key"),
    ):
        container = docs[component]["spec"]["template"]["spec"]["containers"][0]
        ref = next(e for e in container["env"] if e["name"] == env_name)["valueFrom"]["secretKeyRef"]
        assert ref == {"name": secret_name, "key": key_name}
        annotations = docs[component]["spec"]["template"]["metadata"]["annotations"]
        assert annotations["checksum/llm"]


def test_chart_dedicated_llm_and_a2at_secret_refs_work_with_external_models():
    from test_deployment_contract import render
    docs = render({
        "registry.modelsConfigMap": "rc-models",
        "registry.llm.chat.existingSecret": "rc-llm-keys",
        "registry.llm.chat.existingSecretKey": "registry-llm-chat-api-key",
        "orchestration.modelsConfigMap": "oc-models",
        "orchestration.llm.embed.existingSecret": "oc-llm-keys",
        "orchestration.llm.embed.existingSecretKey": "orchestration-llm-embed-api-key",
        "orchestration.a2atLlm.model": "a2at-model",
        "orchestration.a2atLlm.baseUrl": "https://a2at.example/v1",
        "orchestration.a2atLlm.existingSecret": "oc-llm-keys",
        "orchestration.a2atLlm.existingSecretKey": "orchestration-a2at-api-key",
    })

    registry_env = docs["registry-center"]["spec"]["template"]["spec"]["containers"][0]["env"]
    chat_ref = next(e for e in registry_env if e["name"] == "LLM_CHAT_API_KEY")["valueFrom"]["secretKeyRef"]
    assert chat_ref == {"name": "rc-llm-keys", "key": "registry-llm-chat-api-key"}

    orchestration_env = docs["orchestration-center"]["spec"]["template"]["spec"]["containers"][0]["env"]
    embed_ref = next(e for e in orchestration_env
                     if e["name"] == "LLM_EMBED_API_KEY")["valueFrom"]["secretKeyRef"]
    a2at_ref = next(e for e in orchestration_env
                    if e["name"] == "A2AT_LLM_API_KEY")["valueFrom"]["secretKeyRef"]
    assert embed_ref == {"name": "oc-llm-keys", "key": "orchestration-llm-embed-api-key"}
    assert a2at_ref == {"name": "oc-llm-keys", "key": "orchestration-a2at-api-key"}


def test_llm_revision_rolls_both_deployments():
    from test_deployment_contract import render
    first = render({"registry.llmRevision": "revision-1", "orchestration.llmRevision": "revision-1"})
    second = render({"registry.llmRevision": "revision-2", "orchestration.llmRevision": "revision-2"})
    for component in ("registry-center", "orchestration-center"):
        first_checksum = first[component]["spec"]["template"]["metadata"]["annotations"]["checksum/llm"]
        second_checksum = second[component]["spec"]["template"]["metadata"]["annotations"]["checksum/llm"]
        assert first_checksum != second_checksum


def test_chart_rejects_a2at_existing_secret_without_key():
    from test_deployment_contract import render
    error = render({"orchestration.a2atLlm.existingSecret": "oc-llm-keys",
                    "orchestration.a2atLlm.existingSecretKey": ""}, success=False)
    assert "orchestration.a2atLlm.existingSecretKey is required" in error


def test_online_install_script_passes_previous_values_and_retires_llm_secrets():
    text = (ROOT / "containerized/online-install/install.sh").read_text(encoding="utf-8")
    interactive = text.split("Interactive mode", 1)[1]
    assert "helm status \"$RELEASE\"" in interactive
    assert "helm get values \"$RELEASE\" -n \"$NAMESPACE\" -o json" in interactive
    assert "chmod 600" in interactive
    assert "--previous-values" in interactive
    assert "--sanitize-previous-values" in interactive
    assert "trap cleanup_previous_values EXIT" in interactive
    assert "llm_contract.py\" retire" in interactive
    assert "--installer online" in interactive


def test_online_llm_docs_match_rerun_migration_and_cleanup_contract():
    online = ROOT / "containerized/online-install"
    docs = {
        "QUICKSTART.md": (online / "QUICKSTART.md").read_text(encoding="utf-8"),
        "QUICKSTART.zh.md": (online / "QUICKSTART.zh.md").read_text(encoding="utf-8"),
    }
    required = (
        "now", "keep", "clear",
        "<release>-rc-llm-keys-rev-<16 hex>",
        "<release>-oc-llm-keys-rev-<16 hex>",
        "registry-center-models", "orchestration-center-models",
        "LLM_HANDOFF_FILE", "--llm-handoff", "--values", "--reuse-values",
        "migrate-legacy", "--dry-run", "--handoff",
        "containerized/common/llm_contract.py",
        "scripts/lib/llm_contract.py",
        "KUBECTL_BIN", "--helm-bin", "0600", "chmod 600",
        "--installer online", "--installer offline",
        "cleanup", "cleanup-legacy", "helm rollback", "deprecated",
        "orchestration-a2at-api-key",
        "app.kubernetes.io/managed-by: openan-installer",
        "openan.kubernetes.io/installer: online",
        "embed", "rerank", "A2AT",
    )
    forbidden = (
        "delete secret openan-llm-keys",
        "delete openan-llm-keys",
        "delete the secret first",
        "secrets are reused, not rotated",
        "wizard replaces the wizard-labelled model configmaps",
        "objects carry the `openan-online-installer` label",
        "openan-rc-llm-keys`",
        "openan-oc-llm-keys`",
        "not applied",
    )
    for name, text in docs.items():
        for token in required:
            assert token in text, f"{name} missing {token!r}"
        lowered = text.lower()
        for phrase in forbidden:
            assert phrase not in lowered, f"{name} contains stale {phrase!r}"
        assert "openan-online-installer" in text
        assert "legacy" in lowered or "旧安装器" in text

    chart = (online / "openan-chart/README.md").read_text(encoding="utf-8")
    for token in (
        "<release>-rc-llm-keys-rev-<16 hex>",
        "<release>-oc-llm-keys-rev-<16 hex>",
        "registry-center-models", "orchestration-center-models",
        "chat", "embed", "rerank", "llmRevision", "checksum/llm",
        "existingSecretKey", "orchestration-a2at-api-key",
        "deprecated", "helm rollback", "cleanup", "cleanup-legacy",
        "--installer online|offline", "--dry-run",
    ):
        assert token in chart, token
    chart_lower = chart.lower()
    for phrase in (
        "delete secret openan-llm-keys",
        "delete the secret first",
        "runtimeSecret` as `A2AT_LLM_API_KEY`",
    ):
        assert phrase not in chart_lower


@pytest.mark.parametrize(
    "use_flag", [False, True], ids=["env", "flag"]
)
def test_online_values_mode_ignores_unreadable_handoff(
        tmp_path, use_flag):
    import os
    import shutil
    candidates = []
    if os.environ.get("BASH_BIN"):
        candidates.append(os.environ["BASH_BIN"])
    if os.name == "nt":
        git_bash = Path("C:/Program Files/Git/bin/bash.exe")
        if git_bash.is_file():
            candidates.append(str(git_bash))
    which_bash = shutil.which("bash")
    if which_bash:
        candidates.append(which_bash)
    bash = None
    for candidate in candidates:
        try:
            probe = subprocess.run(
                [candidate, "-c", "echo ok"],
                capture_output=True, text=True, encoding="utf-8",
                timeout=15,
            )
        except (OSError, subprocess.SubprocessError):
            continue
        if probe.returncode == 0 and "ok" in probe.stdout:
            bash = candidate
            break
    if not bash:
        pytest.skip("usable bash unavailable")

    def shell_path(path):
        if os.name != "nt":
            return str(path)
        converted = subprocess.run(
            [bash, "-c", 'cygpath -u "$1"', "_", str(path)],
            capture_output=True, text=True, encoding="utf-8", timeout=15,
        )
        assert converted.returncode == 0, converted.stderr
        return converted.stdout.strip() or str(path).replace("\\", "/")

    values = tmp_path / "values.yaml"
    values.write_text("namespace: openan\n", encoding="utf-8")
    handoff = tmp_path / "missing-handoff.json"
    script = """
kubectl() { echo "KUBECTL:$*" >&2; return 0; }
helm() { echo "HELM:$*" >&2; return 0; }
python3() { echo "Unexpected wizard execution" >&2; return 99; }
export -f kubectl helm python3
bash "$@"
"""
    args = [
        shell_path(ROOT / "containerized/online-install/install.sh"),
        "--skip-build", "--skip-infra",
        "--values", shell_path(values),
        "--release", "custom", "--namespace", "team-a",
    ]
    if use_flag:
        args.extend(["--llm-handoff", shell_path(handoff)])
    env = dict(os.environ, LLM_HANDOFF_FILE=shell_path(handoff))
    result = subprocess.run(
        [bash, "-c", script, "test", *args],
        capture_output=True, text=True, encoding="utf-8",
        timeout=60, env=env,
    )
    assert result.returncode == 0, result.stderr
    assert "HELM:upgrade --install custom" in result.stderr
    assert "Unexpected wizard" not in result.stderr
