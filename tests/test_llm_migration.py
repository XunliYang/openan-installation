# Copyright (c) 2026 Huawei Technologies Co., Ltd.
# All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""One-time legacy migration, handoff and keep-mode consumption tests."""
import base64
import copy
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
CONTRACT_PATH = ROOT / "containerized/common/llm_contract.py"
HELM = os.environ.get("HELM_BIN") or shutil.which("helm")
REVISION_RE = re.compile(r"^rev-[0-9a-f]{16}$")


def contract():
    spec = importlib.util.spec_from_file_location("llm_contract_migration", CONTRACT_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def offline_helper():
    path = ROOT / "containerized/offline-install/scripts/lib/llm_install.py"
    spec = importlib.util.spec_from_file_location("offline_llm_install_migration", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.set_contract(contract())
    return module


def online_wizard():
    path = ROOT / "containerized/online-install/configure.py"
    spec = importlib.util.spec_from_file_location("online_configure_migration", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def b64(value):
    return base64.b64encode(value.encode("utf-8")).decode("ascii")


def decode(data, key):
    return base64.b64decode(data[key]).decode("utf-8")


class FakeKube:
    """Stateful kubectl fake supporting list/get/create/patch/delete."""

    def __init__(self):
        self.objects = {}
        self.operations = []
        self.fail_create_at = None
        self.create_count = 0
        self.fail_patch_at = None
        self.patch_count = 0

    def seed(self, kind, namespace, name, document):
        normalized_kind = kind.lower()
        doc = copy.deepcopy(document)
        metadata = doc.setdefault("metadata", {})
        metadata.setdefault("name", name)
        metadata.setdefault("namespace", namespace)
        metadata.setdefault("resourceVersion", "1")
        doc.setdefault("apiVersion", "v1")
        doc.setdefault("kind", "Secret" if normalized_kind == "secret" else "ConfigMap")
        self.objects[(normalized_kind, namespace, name)] = doc
        return doc

    @staticmethod
    def _completed(args, code=0, stdout="", stderr=""):
        return subprocess.CompletedProcess(["kubectl", *args], code, stdout, stderr)

    @staticmethod
    def _option(args, flag):
        if flag in args:
            index = args.index(flag)
            if index + 1 < len(args):
                return args[index + 1]
        return None

    @staticmethod
    def _merge(target, patch):
        for key, value in patch.items():
            if value is None:
                target.pop(key, None)
            elif isinstance(value, dict) and isinstance(target.get(key), dict):
                FakeKube._merge(target[key], value)
            else:
                target[key] = copy.deepcopy(value)

    def _get(self, args):
        kind = args[1].lower()
        namespace = self._option(args, "-n")
        selector = self._option(args, "-l")
        output = self._option(args, "-o")
        if selector:
            key, expected = selector.split("=", 1)
            items = []
            for (item_kind, item_ns, _), doc in sorted(self.objects.items()):
                if item_kind != kind or item_ns != namespace:
                    continue
                labels = doc.get("metadata", {}).get("labels") or {}
                if labels.get(key) == expected:
                    items.append(copy.deepcopy(doc))
            return self._completed(args, 0, json.dumps({"items": items}), "")
        name = args[2]
        doc = self.objects.get((kind, namespace, name))
        if doc is None:
            if "--ignore-not-found" in args:
                return self._completed(args, 0, "", "")
            return self._completed(args, 1, "", f"{kind} {name} not found")
        if output == "name":
            return self._completed(args, 0, f"{kind}/{name}\n", "")
        if output and output.startswith("jsonpath="):
            path = output[len("jsonpath="):].strip("{}").lstrip(".")
            value = doc
            for part in path.split("."):
                if isinstance(value, dict):
                    value = value.get(part)
                else:
                    value = None
                    break
            return self._completed(args, 0, "" if value is None else str(value), "")
        return self._completed(args, 0, json.dumps(doc), "")

    def _create(self, args, stdin):
        self.create_count += 1
        if self.fail_create_at is not None and self.create_count == self.fail_create_at:
            return self._completed(args, 1, "secret=leaked-stdout", "secret=leaked-stderr")
        doc = json.loads(stdin)
        metadata = doc.get("metadata", {})
        kind = str(doc.get("kind", "")).lower()
        key = (kind, metadata.get("namespace"), metadata.get("name"))
        if key in self.objects:
            return self._completed(args, 1, "", f"{kind} {key[2]} already exists")
        self.objects[key] = copy.deepcopy(doc)
        self.operations.append(("create", kind, key[1], key[2]))
        return self._completed(args, 0, json.dumps(doc), "")

    def _patch(self, args):
        self.patch_count += 1
        if self.fail_patch_at is not None and self.patch_count == self.fail_patch_at:
            return self._completed(args, 1, "secret=leaked-patch-stdout", "RBAC denied")
        kind = args[1].lower()
        name = args[2]
        namespace = self._option(args, "-n")
        payload = json.loads(self._option(args, "-p"))
        key = (kind, namespace, name)
        doc = self.objects.get(key)
        if doc is None:
            return self._completed(args, 1, "", f"{kind} {name} not found")
        self._merge(doc, payload)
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
        if args[0] == "get":
            return self._get(args)
        if args[0] == "create":
            return self._create(args, stdin)
        if args[0] == "patch":
            return self._patch(args)
        if args[0] == "delete":
            return self._delete(args)
        return self._completed(args, 1, "", f"unsupported kubectl command: {args[0]}")


OFFLINE_VALUES = {
    "registry": {
        "llm": {
            "chat": {
                "model": "legacy-rc-model",
                "url": "https://legacy.example/v1/chat/completions",
            }
        }
    },
    "orchestration": {
        "llm": {
            "chat": {
                "model": "legacy-oc-model",
                "url": "https://legacy.example/v1/chat/completions",
            }
        }
    },
}

ONLINE_VALUES = {
    "registry": {"modelsConfigMap": "openan-rc-models"},
    "orchestration": {
        "modelsConfigMap": "openan-oc-models",
        "a2atLlm": {
            "provider": "openai",
            "model": "legacy-a2at-model",
            "baseUrl": "https://legacy.example/v1",
        },
    },
}

ONLINE_RC_MODELS = """\
models:
  chat:
    provider: openai_compatible
    model: "legacy-rc-chat"
    url: "https://legacy.example/v1/chat/completions"
    api_key_env: LLM_CHAT_API_KEY
  embed:
    provider: openai_compatible
    model: "legacy-rc-embed"
    url: "https://legacy.example/v1/embeddings"
    api_key_env: LLM_EMBED_API_KEY
"""

ONLINE_OC_MODELS = """\
models:
  chat:
    provider: openai_compatible
    model: "legacy-oc-chat"
    url: "https://legacy.example/v1/chat/completions"
    api_key_env: LLM_CHAT_API_KEY
"""


def install_fake_kube(monkeypatch, c, kube):
    monkeypatch.setattr(c, "_kubectl_json", kube.run)
    return kube


def seed_secret(kube, namespace, name, data, labels, annotations=None):
    return kube.seed(
        "secret",
        namespace,
        name,
        {
            "metadata": {"labels": labels, "annotations": annotations or {}},
            "data": {key: b64(value) for key, value in data.items()},
        },
    )


def seed_configmap(kube, namespace, name, data, labels, annotations=None):
    return kube.seed(
        "configmap",
        namespace,
        name,
        {
            "metadata": {"labels": labels, "annotations": annotations or {}},
            "data": data,
        },
    )


def seed_offline_legacy(kube, namespace="openan"):
    seed_secret(
        kube, namespace, "openan-llm-keys",
        {"registry-chat": "legacy-rc-key", "orch-chat": "legacy-oc-key"},
        {"openan-offline-installer": "true"},
    )
    seed_secret(
        kube, namespace, "openan-db-credentials",
        {"password": "legacy-db-password"},
        {"openan-offline-installer": "true"},
    )
    seed_secret(
        kube, namespace, "openan-admin",
        {"admin-password": "legacy-admin-password"},
        {"openan-offline-installer": "true"},
    )
    seed_secret(
        kube, namespace, "operator-secret",
        {"value": "operator-owned"},
        {"app": "operator"},
    )
    seed_configmap(
        kube, namespace, "registry-center-models",
        {"models.yaml": "models: {}\n"},
        {"app.kubernetes.io/managed-by": "Helm"},
        {"meta.helm.sh/release-name": "openan", "meta.helm.sh/release-namespace": namespace},
    )
    seed_configmap(
        kube, namespace, "operator-configmap",
        {"value": "operator-owned"},
        {"app": "operator"},
    )


def seed_online_legacy(kube, namespace="openan"):
    seed_secret(
        kube, namespace, "openan-rc-runtime",
        {
            "INTEGRATION_TOKEN_HMAC_KEY": "legacy-hmac",
            "LLM_CHAT_API_KEY": "legacy-rc-chat-key",
            "LLM_EMBED_API_KEY": "legacy-rc-embed-key",
        },
        {"openan-online-installer": "true"},
    )
    seed_secret(
        kube, namespace, "openan-oc-runtime",
        {
            "OC_ADMIN_INITIAL_PASSWORD": "legacy-admin-password",
            "LLM_CHAT_API_KEY": "legacy-oc-chat-key",
            "A2AT_LLM_API_KEY": "legacy-a2at-key",
        },
        {"openan-online-installer": "true"},
    )
    seed_secret(
        kube, namespace, "openan-pg",
        {"postgres-password": "legacy-db-password"},
        {"openan-online-installer": "true"},
    )
    seed_configmap(
        kube, namespace, "openan-rc-models",
        {"models.yaml": ONLINE_RC_MODELS},
        {"openan-online-installer": "true"},
    )
    seed_configmap(
        kube, namespace, "openan-oc-models",
        {"models.yaml": ONLINE_OC_MODELS},
        {"openan-online-installer": "true"},
    )
    seed_secret(
        kube, namespace, "operator-secret",
        {"value": "operator-owned"},
        {"app": "operator"},
    )


def patch_values(monkeypatch, c, values):
    monkeypatch.setattr(c, "_current_release_values", lambda ns, rel: copy.deepcopy(values))


def assert_unified(metadata, installer, *, deprecated=False):
    assert metadata["labels"] == {"app.kubernetes.io/managed-by": "openan-installer"}
    annotations = metadata["annotations"]
    assert annotations["openan.kubernetes.io/installer"] == installer
    if deprecated:
        assert annotations["openan.kubernetes.io/lifecycle"] == "deprecated"
    else:
        assert "openan.kubernetes.io/lifecycle" not in annotations
    for legacy in ("openan-online-installer", "openan-offline-installer"):
        assert legacy not in metadata.get("labels", {})


def test_migrate_legacy_dry_run_lists_plan_without_mutation(tmp_path, monkeypatch, capsys):
    c = contract()
    kube = install_fake_kube(monkeypatch, c, FakeKube())
    seed_offline_legacy(kube)
    patch_values(monkeypatch, c, OFFLINE_VALUES)
    before = copy.deepcopy(kube.objects)
    handoff = tmp_path / "handoff.json"

    assert c.main([
        "migrate-legacy",
        "--namespace", "openan",
        "--release", "openan",
        "--installer", "offline",
        "--handoff", str(handoff),
        "--dry-run",
    ]) == 0
    output = capsys.readouterr()
    plan = json.loads(output.out)
    assert plan["namespace"] == "openan"
    assert plan["release"] == "openan"
    assert plan["installer"] == "offline"
    assert "openan-llm-keys" in plan["legacy_secrets"]
    actions = {(item["kind"], item["name"]): item["action"] for item in plan["items"]}
    assert actions[("secret", "openan-llm-keys")] == "deprecate"
    assert actions[("secret", "openan-db-credentials")] == "adopt"
    assert actions[("secret", "openan-admin")] == "adopt"
    assert ("secret", "operator-secret") not in actions
    assert ("configmap", "operator-configmap") not in actions
    assert ("configmap", "registry-center-models") not in actions
    assert kube.operations == []
    assert kube.objects == before
    assert not handoff.exists()
    assert "legacy-rc-key" not in output.out
    assert "legacy-db-password" not in output.out


def test_migrate_offline_creates_canonical_secrets_adopts_ownership_and_handoff(
        tmp_path, monkeypatch, capsys):
    c = contract()
    kube = install_fake_kube(monkeypatch, c, FakeKube())
    seed_offline_legacy(kube)
    patch_values(monkeypatch, c, OFFLINE_VALUES)
    unowned_before = copy.deepcopy(kube.objects[("secret", "openan", "operator-secret")])
    helm_cm_before = copy.deepcopy(kube.objects[("configmap", "openan", "registry-center-models")])
    handoff = tmp_path / "handoff.json"

    result = c.migrate_legacy_apply(
        "openan", "openan", "offline", handoff
    )
    output = capsys.readouterr()
    assert "legacy-rc-key" not in output.out + output.err
    assert "legacy-oc-key" not in output.out + output.err
    assert "legacy-db-password" not in output.out + output.err

    components = result["components"]
    assert set(components) == {"registry", "orchestration"}
    rc = components["registry"]
    oc = components["orchestration"]
    assert REVISION_RE.fullmatch(rc["llmRevision"])
    assert REVISION_RE.fullmatch(oc["llmRevision"])
    assert rc["secret"] == f"openan-rc-llm-keys-{rc['llmRevision']}"
    assert oc["secret"] == f"openan-oc-llm-keys-{oc['llmRevision']}"
    assert rc["values"]["llm"]["chat"]["model"] == "legacy-rc-model"
    assert oc["values"]["llm"]["chat"]["model"] == "legacy-oc-model"

    rc_secret = kube.objects[("secret", "openan", rc["secret"])]
    oc_secret = kube.objects[("secret", "openan", oc["secret"])]
    assert decode(rc_secret["data"], "registry-llm-chat-api-key") == "legacy-rc-key"
    assert decode(oc_secret["data"], "orchestration-llm-chat-api-key") == "legacy-oc-key"
    assert_unified(rc_secret["metadata"], "offline")
    assert_unified(oc_secret["metadata"], "offline")
    assert rc["values"]["llm"]["chat"]["existingSecret"] == rc["secret"]
    assert oc["values"]["llm"]["chat"]["existingSecret"] == oc["secret"]
    assert rc["values"]["llm"]["embed"]["existingSecret"] == ""
    assert rc["values"]["llm"]["rerank"]["existingSecret"] == ""

    old_llm = kube.objects[("secret", "openan", "openan-llm-keys")]
    assert_unified(old_llm["metadata"], "offline", deprecated=True)
    assert decode(old_llm["data"], "registry-chat") == "legacy-rc-key"
    assert decode(old_llm["data"], "orch-chat") == "legacy-oc-key"

    for name, key, value in (
        ("openan-db-credentials", "password", "legacy-db-password"),
        ("openan-admin", "admin-password", "legacy-admin-password"),
    ):
        doc = kube.objects[("secret", "openan", name)]
        assert_unified(doc["metadata"], "offline")
        assert decode(doc["data"], key) == value

    assert kube.objects[("secret", "openan", "operator-secret")] == unowned_before
    assert kube.objects[("configmap", "openan", "registry-center-models")] == helm_cm_before

    handoff_data = json.loads(handoff.read_text(encoding="utf-8"))
    assert handoff_data["namespace"] == "openan"
    assert handoff_data["release"] == "openan"
    assert handoff_data["installer"] == "offline"
    assert set(handoff_data["components"]) == {"registry", "orchestration"}
    assert handoff_data["components"]["registry"]["secret"] == rc["secret"]
    assert handoff_data["components"]["registry"]["values"] == rc["values"]
    assert handoff_data["components"]["orchestration"]["secret"] == oc["secret"]
    text = json.dumps(handoff_data)
    for secret in (
        "legacy-rc-key", "legacy-oc-key", "legacy-db-password",
        "legacy-admin-password", "apiKey", "api_key",
    ):
        assert secret not in text
    adopted = {(item["kind"], item["name"]): item["action"]
               for item in handoff_data["adopted_resources"]}
    assert adopted[("secret", "openan-llm-keys")] == "deprecate"
    assert adopted[("secret", "openan-db-credentials")] == "adopt"
    assert handoff_data["actions"]
    if os.name != "nt":
        assert oct(handoff.stat().st_mode & 0o777) == "0o600"


def test_migrate_online_creates_revisioned_secrets_deprecates_models_and_keeps_runtime_data(
        tmp_path, monkeypatch, capsys):
    c = contract()
    kube = install_fake_kube(monkeypatch, c, FakeKube())
    seed_online_legacy(kube)
    patch_values(monkeypatch, c, ONLINE_VALUES)
    unowned_before = copy.deepcopy(kube.objects[("secret", "openan", "operator-secret")])
    runtime_rc_before = copy.deepcopy(kube.objects[("secret", "openan", "openan-rc-runtime")]["data"])
    runtime_oc_before = copy.deepcopy(kube.objects[("secret", "openan", "openan-oc-runtime")]["data"])
    handoff = tmp_path / "handoff.json"

    result = c.migrate_legacy_apply("openan", "openan", "online", handoff)
    output = capsys.readouterr()
    for value in (
        "legacy-rc-chat-key", "legacy-rc-embed-key", "legacy-oc-chat-key",
        "legacy-a2at-key", "legacy-hmac", "legacy-db-password",
    ):
        assert value not in output.out + output.err

    components = result["components"]
    assert set(components) == {"registry", "orchestration"}
    rc = components["registry"]
    oc = components["orchestration"]
    rc_secret = kube.objects[("secret", "openan", rc["secret"])]
    oc_secret = kube.objects[("secret", "openan", oc["secret"])]
    assert decode(rc_secret["data"], "registry-llm-chat-api-key") == "legacy-rc-chat-key"
    assert decode(rc_secret["data"], "registry-llm-embed-api-key") == "legacy-rc-embed-key"
    assert decode(oc_secret["data"], "orchestration-llm-chat-api-key") == "legacy-oc-chat-key"
    assert decode(oc_secret["data"], "orchestration-a2at-api-key") == "legacy-a2at-key"
    assert rc["values"]["llm"]["chat"]["model"] == "legacy-rc-chat"
    assert rc["values"]["llm"]["embed"]["model"] == "legacy-rc-embed"
    assert oc["values"]["llm"]["chat"]["model"] == "legacy-oc-chat"
    assert oc["values"]["a2atLlm"] == {
        "provider": "openai",
        "model": "legacy-a2at-model",
        "baseUrl": "https://legacy.example/v1",
        "existingSecret": oc["secret"],
        "existingSecretKey": "orchestration-a2at-api-key",
    }
    assert_unified(rc_secret["metadata"], "online")
    assert_unified(oc_secret["metadata"], "online")

    for name in ("openan-rc-models", "openan-oc-models"):
        cm = kube.objects[("configmap", "openan", name)]
        assert_unified(cm["metadata"], "online", deprecated=True)

    rc_runtime = kube.objects[("secret", "openan", "openan-rc-runtime")]
    oc_runtime = kube.objects[("secret", "openan", "openan-oc-runtime")]
    assert_unified(rc_runtime["metadata"], "online")
    assert_unified(oc_runtime["metadata"], "online")
    assert rc_runtime["data"] == runtime_rc_before
    assert oc_runtime["data"] == runtime_oc_before
    assert decode(rc_runtime["data"], "LLM_CHAT_API_KEY") == "legacy-rc-chat-key"
    assert decode(oc_runtime["data"], "A2AT_LLM_API_KEY") == "legacy-a2at-key"

    pg = kube.objects[("secret", "openan", "openan-pg")]
    assert_unified(pg["metadata"], "online")
    assert decode(pg["data"], "postgres-password") == "legacy-db-password"
    assert kube.objects[("secret", "openan", "operator-secret")] == unowned_before

    handoff_text = handoff.read_text(encoding="utf-8")
    for value in (
        "legacy-rc-chat-key", "legacy-rc-embed-key", "legacy-oc-chat-key",
        "legacy-a2at-key", "legacy-hmac", "legacy-db-password",
    ):
        assert value not in handoff_text
    handoff_data = json.loads(handoff_text)
    assert handoff_data["components"]["orchestration"]["values"]["a2atLlm"]["model"] == "legacy-a2at-model"
    if os.name != "nt":
        assert oct(handoff.stat().st_mode & 0o777) == "0o600"


def test_migrate_online_deprecates_configured_models_configmap(tmp_path, monkeypatch):
    c = contract()
    kube = install_fake_kube(monkeypatch, c, FakeKube())
    seed_online_legacy(kube)
    seed_configmap(
        kube, "openan", "custom-models",
        {"models.yaml": ONLINE_RC_MODELS},
        {"openan-online-installer": "true"},
    )
    values = copy.deepcopy(ONLINE_VALUES)
    values["registry"]["modelsConfigMap"] = "custom-models"
    patch_values(monkeypatch, c, values)
    handoff = tmp_path / "handoff.json"

    result = c.migrate_legacy_apply("openan", "openan", "online", handoff)
    assert "registry" in result["components"]
    cm = kube.objects[("configmap", "openan", "custom-models")]
    assert_unified(cm["metadata"], "online", deprecated=True)
    old_default = kube.objects[("configmap", "openan", "openan-rc-models")]
    assert_unified(old_default["metadata"], "online", deprecated=True)


def test_migrate_missing_model_or_url_fails_before_any_mutation(tmp_path, monkeypatch):
    c = contract()
    kube = install_fake_kube(monkeypatch, c, FakeKube())
    seed_offline_legacy(kube)
    patch_values(monkeypatch, c, {"registry": {"llm": {"chat": {
        "model": "legacy-rc-model", "url": "https://legacy.example/v1/chat"
    }}}})
    before = copy.deepcopy(kube.objects)
    handoff = tmp_path / "handoff.json"
    with pytest.raises(c.ContractError, match="configure") as error:
        c.migrate_legacy_apply("openan", "openan", "offline", handoff)
    assert "legacy-rc-key" not in str(error.value)
    assert kube.operations == []
    assert kube.objects == before
    assert not handoff.exists()


@pytest.mark.parametrize("installer", ["offline", "online"])
def test_migrate_model_without_legacy_key_fails_closed(
        tmp_path, monkeypatch, capsys, installer):
    c = contract()
    kube = install_fake_kube(monkeypatch, c, FakeKube())
    if installer == "offline":
        seed_offline_legacy(kube)
        values = copy.deepcopy(OFFLINE_VALUES)
        values["registry"]["llm"]["rerank"] = {
            "model": "legacy-rerank-model",
            "url": "https://legacy.example/v1/rerank",
        }
    else:
        seed_online_legacy(kube)
        values = copy.deepcopy(ONLINE_VALUES)
        values["registry"]["llm"] = {
            "rerank": {
                "model": "legacy-rerank-model",
                "url": "https://legacy.example/v1/rerank",
            }
        }
    patch_values(monkeypatch, c, values)
    before = copy.deepcopy(kube.objects)
    handoff = tmp_path / "handoff.json"

    assert c.main([
        "migrate-legacy",
        "--namespace", "openan",
        "--release", "openan",
        "--installer", installer,
        "--handoff", str(handoff),
        "--dry-run",
    ]) == 1
    err = capsys.readouterr().err
    assert "legacy registry rerank model/url was found" in err
    assert "legacy API key is missing" in err
    assert "configure/now" in err
    assert kube.operations == []
    assert kube.objects == before
    assert not handoff.exists()

    with pytest.raises(c.ContractError, match="legacy API key is missing"):
        c.migrate_legacy_apply("openan", "openan", installer, handoff)
    assert kube.operations == []
    assert kube.objects == before
    assert not handoff.exists()


def test_migrate_a2at_model_without_legacy_key_fails_closed(tmp_path, monkeypatch):
    c = contract()
    kube = install_fake_kube(monkeypatch, c, FakeKube())
    seed_online_legacy(kube)
    kube.objects[("secret", "openan", "openan-oc-runtime")]["data"].pop(
        "A2AT_LLM_API_KEY"
    )
    patch_values(monkeypatch, c, ONLINE_VALUES)
    handoff = tmp_path / "handoff.json"
    with pytest.raises(c.ContractError, match="a2at") as error:
        c.migrate_legacy_apply("openan", "openan", "online", handoff)
    message = str(error.value)
    assert "legacy API key is missing" in message
    assert "configure/now" in message
    assert kube.operations == []
    assert not handoff.exists()


def test_migrate_prevalidates_all_secret_targets_before_create(tmp_path, monkeypatch):
    c = contract()
    kube = install_fake_kube(monkeypatch, c, FakeKube())
    seed_offline_legacy(kube)
    patch_values(monkeypatch, c, OFFLINE_VALUES)
    revisions = iter(["rev-0000000000000001", "rev-0000000000000002"])
    monkeypatch.setattr(c, "new_revision", lambda: next(revisions))
    existing = c.secret_document(
        "openan", "openan-oc-llm-keys-rev-0000000000000002",
        {"orchestration-llm-chat-api-key": "existing"}, "offline",
    )
    kube.seed("secret", "openan", existing["metadata"]["name"], existing)
    before = copy.deepcopy(kube.objects)
    handoff = tmp_path / "handoff.json"
    with pytest.raises(c.OwnershipConflictError):
        c.migrate_legacy_apply("openan", "openan", "offline", handoff)
    assert kube.operations == []
    assert kube.objects == before
    assert not handoff.exists()


def test_migrate_create_failure_rolls_back_new_secrets_and_keeps_legacy(tmp_path, monkeypatch):
    c = contract()
    kube = install_fake_kube(monkeypatch, c, FakeKube())
    kube.fail_create_at = 2
    seed_offline_legacy(kube)
    patch_values(monkeypatch, c, OFFLINE_VALUES)
    handoff = tmp_path / "handoff.json"
    with pytest.raises(c.ContractError) as error:
        c.migrate_legacy_apply("openan", "openan", "offline", handoff)
    assert "leaked" not in str(error.value)
    created = [op for op in kube.operations if op[0] == "create"]
    deleted = [op for op in kube.operations if op[0] == "delete"]
    assert len(created) == 1 and len(deleted) == 1
    assert created[0][1:] == deleted[0][1:]
    assert ("secret", "openan", "openan-llm-keys") in kube.objects
    assert not any(
        kind == "secret" and "-llm-keys-rev-" in name
        for kind, _, name in kube.objects
    )
    assert not handoff.exists()


def test_migrate_rollback_delete_failure_is_reported_and_sanitized(
        tmp_path, monkeypatch):
    c = contract()
    kube = install_fake_kube(monkeypatch, c, FakeKube())
    kube.fail_create_at = 2
    seed_offline_legacy(kube)
    patch_values(monkeypatch, c, OFFLINE_VALUES)
    handoff = tmp_path / "handoff.json"

    def fail_delete(*args, **kwargs):
        raise c.ContractError("delete failed token=ROLLBACK_DELETE_SECRET")

    monkeypatch.setattr(c, "delete_owned_resource", fail_delete)
    with pytest.raises(c.ContractError) as error:
        c.migrate_legacy_apply("openan", "openan", "offline", handoff)
    message = str(error.value)
    assert "rollback failed" in message
    assert "delete secret" in message
    assert "ROLLBACK_DELETE_SECRET" not in message
    assert "[redacted]" in message
    assert not handoff.exists()


def test_migrate_rollback_metadata_failure_is_reported_and_sanitized(
        tmp_path, monkeypatch):
    c = contract()
    kube = install_fake_kube(monkeypatch, c, FakeKube())
    kube.fail_patch_at = 2
    seed_offline_legacy(kube)
    patch_values(monkeypatch, c, OFFLINE_VALUES)
    handoff = tmp_path / "handoff.json"

    def fail_restore(*args, **kwargs):
        raise c.ContractError("metadata restore failed password=META_RESTORE_SECRET")

    monkeypatch.setattr(c, "_restore_legacy_metadata", fail_restore)
    with pytest.raises(c.ContractError) as error:
        c.migrate_legacy_apply("openan", "openan", "offline", handoff)
    message = str(error.value)
    assert "rollback failed" in message
    assert "restore metadata" in message
    assert "META_RESTORE_SECRET" not in message
    assert "[redacted]" in message
    assert not handoff.exists()


def test_migrate_no_legacy_keys_writes_empty_components_and_adopts(tmp_path, monkeypatch):
    c = contract()
    kube = install_fake_kube(monkeypatch, c, FakeKube())
    seed_secret(
        kube, "openan", "openan-db-credentials",
        {"password": "legacy-db-password"},
        {"openan-offline-installer": "true"},
    )
    patch_values(monkeypatch, c, {})
    handoff = tmp_path / "handoff.json"
    result = c.migrate_legacy_apply("openan", "openan", "offline", handoff)
    assert result["components"] == {}
    data = json.loads(handoff.read_text(encoding="utf-8"))
    assert data["components"] == {}
    assert data["adopted_resources"] == [
        {"kind": "secret", "name": "openan-db-credentials", "action": "adopt"}
    ]
    assert not any(op[0] == "create" for op in kube.operations)
    assert_unified(
        kube.objects[("secret", "openan", "openan-db-credentials")]["metadata"],
        "offline",
    )


def test_migrate_idempotent_second_run_preserves_existing_handoff_and_secrets(
        tmp_path, monkeypatch):
    c = contract()
    kube = install_fake_kube(monkeypatch, c, FakeKube())
    seed_offline_legacy(kube)
    patch_values(monkeypatch, c, OFFLINE_VALUES)
    handoff = tmp_path / "handoff.json"
    first = c.migrate_legacy_apply("openan", "openan", "offline", handoff)
    before_objects = copy.deepcopy(kube.objects)
    before_handoff = handoff.read_text(encoding="utf-8")
    kube.operations.clear()

    second = c.migrate_legacy_apply("openan", "openan", "offline", handoff)
    assert second["components"] == {}
    assert not any(op[0] == "create" for op in kube.operations)
    assert kube.objects == before_objects
    assert handoff.read_text(encoding="utf-8") == before_handoff
    assert ("secret", "openan", first["components"]["registry"]["secret"]) in kube.objects


HANDOFF_COMPONENT_VALUES = {
    "registry": {
        "llmRevision": "rev-0123456789abcdef",
        "llm": {
            "chat": {
                "provider": "openai_compatible",
                "model": "m",
                "url": "https://x/v1",
                "existingSecret": "openan-rc-llm-keys-rev-0123456789abcdef",
                "existingSecretKey": "registry-llm-chat-api-key",
            },
            "embed": {
                "provider": "openai_compatible", "model": "", "url": "",
                "existingSecret": "", "existingSecretKey": "",
            },
            "rerank": {
                "provider": "openai_compatible", "model": "", "url": "",
                "existingSecret": "", "existingSecretKey": "",
            },
        },
    },
    "orchestration": {
        "llmRevision": "rev-0123456789abcdef",
        "llm": {
            "chat": {
                "provider": "openai_compatible", "model": "", "url": "",
                "existingSecret": "", "existingSecretKey": "",
            },
            "embed": {
                "provider": "openai_compatible", "model": "", "url": "",
                "existingSecret": "", "existingSecretKey": "",
            },
            "rerank": {
                "provider": "openai_compatible", "model": "", "url": "",
                "existingSecret": "", "existingSecretKey": "",
            },
        },
        "a2atLlm": {
            "provider": "", "model": "", "baseUrl": "",
            "existingSecret": "", "existingSecretKey": "",
        },
    },
}


def handoff_document(installer="online"):
    components = {}
    for component, values in HANDOFF_COMPONENT_VALUES.items():
        refs = [
            cfg.get("existingSecret")
            for cfg in values["llm"].values()
            if cfg.get("existingSecret")
        ]
        if component == "orchestration" and values.get("a2atLlm", {}).get("existingSecret"):
            refs.append(values["a2atLlm"]["existingSecret"])
        secret = refs[0] if refs else ""
        components[component] = {
            "llmRevision": values["llmRevision"],
            "secret": secret,
            "values": copy.deepcopy(values),
        }
    return {
        "namespace": "openan",
        "release": "openan",
        "installer": installer,
        "components": components,
        "adopted_resources": [],
        "actions": [],
    }


def write_handoff_file(c, path, data, mode=0o600):
    path.write_text(
        json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    if os.name != "nt":
        os.chmod(path, mode)


@pytest.mark.parametrize("mutate,match", [
    (lambda d: d["components"]["registry"]["values"]["llm"]["chat"].__setitem__(
        "apiKey", "INLINE_SECRET"), "unsupported|unknown|field"),
    (lambda d: d.__setitem__("secretData", {"x": "y"}), "unsupported|unknown|field"),
    (lambda d: d["components"]["registry"].__setitem__("llmRevision", "legacy-revision"),
     "llmRevision"),
    (lambda d: d["components"]["registry"].__setitem__("llmRevision", 7), "string"),
    (lambda d: d["components"]["registry"]["values"]["llm"]["chat"].__setitem__(
        "existingSecret", 7), "string"),
    (lambda d: d["components"].__setitem__("gateway", {}), "unknown component"),
    (lambda d: d.__setitem__("installer", "offline"), "installer"),
])
def test_handoff_validation_rejects_wrong_fields_types_and_legacy_fields(
        tmp_path, mutate, match):
    c = contract()
    data = handoff_document()
    mutate(data)
    path = tmp_path / "handoff.json"
    write_handoff_file(c, path, data)
    with pytest.raises((c.ContractError, ValueError), match=match) as error:
        c.load_handoff(path, installer="online", release="openan", namespace="openan")
    assert "INLINE_SECRET" not in str(error.value)


def test_handoff_validation_rejects_insecure_posix_permissions(tmp_path):
    if os.name == "nt":
        pytest.skip("Windows filesystem permissions are ACL based")
    c = contract()
    path = tmp_path / "handoff.json"
    write_handoff_file(c, path, handoff_document(), mode=0o644)
    with pytest.raises(c.ContractError, match="0600|permission|accessible"):
        c.load_handoff(path, installer="online", release="openan", namespace="openan")


def test_offline_keep_with_handoff_preserves_refs_without_new_secrets(tmp_path, monkeypatch):
    c = contract()
    h = offline_helper()
    hc = h.get_contract()
    kube = install_fake_kube(monkeypatch, hc, FakeKube())
    seed_offline_legacy(kube)
    patch_values(monkeypatch, c, OFFLINE_VALUES)
    monkeypatch.setattr(c, "_kubectl_json", kube.run)
    handoff = tmp_path / "handoff.json"
    result = c.migrate_legacy_apply("openan", "openan", "offline", handoff)

    base = """\
namespace: openan
database:
  type: postgresql
  existingSecret: openan-db-credentials
registry:
  enabled: true
orchestration:
  enabled: true
frontend:
  enabled: false
  type: portal
"""
    values_text, state = h.prepare_values(
        base, "keep", None, llm_handoff=str(handoff), env={}
    )
    values = json.loads(values_text)
    assert values["registry"]["llmRevision"] == result["components"]["registry"]["llmRevision"]
    assert values["registry"]["llm"]["chat"] == result["components"]["registry"]["values"]["llm"]["chat"]
    assert values["orchestration"]["llmRevision"] == result["components"]["orchestration"]["llmRevision"]
    assert state["component_secrets"] == {}
    assert sorted(state["kept_secret_refs"]) == sorted([
        result["components"]["registry"]["secret"],
        result["components"]["orchestration"]["secret"],
    ])

    base_path = tmp_path / "base.yaml"
    base_path.write_text(base, encoding="utf-8")
    output = tmp_path / "values.json"
    state_path = tmp_path / "state.json"
    monkeypatch.setattr(hc, "validate_helm_render", lambda *a, **k: "")
    generated = h.generate_values(
        str(base_path), str(output), str(state_path), "openan",
        str(ROOT / "containerized/offline-install/chart"),
        mode="keep", existing_release=True, llm_handoff=str(handoff), env={},
    )
    assert generated["component_secrets"] == {}
    assert json.loads(output.read_text(encoding="utf-8"))["registry"]["llmRevision"] == \
        result["components"]["registry"]["llmRevision"]
    kube.operations.clear()
    h.create_llm_secrets(str(state_path), "openan", env={})
    assert kube.operations == []


def test_offline_install_accepts_handoff_and_rejects_legacy_labels():
    install = (ROOT / "containerized/offline-install/scripts/install.sh").read_text(encoding="utf-8")
    common = (ROOT / "containerized/offline-install/scripts/lib/common.sh").read_text(encoding="utf-8")
    example = (ROOT / "containerized/offline-install/config.env.example").read_text(encoding="utf-8")
    helper = (ROOT / "containerized/offline-install/scripts/lib/llm_install.py").read_text(encoding="utf-8")
    assert "LLM_HANDOFF_FILE" in install
    assert "--llm-handoff" in install
    assert "LLM_HANDOFF_FILE" in common
    assert "LLM_HANDOFF_FILE" in example
    assert "llm_handoff" in helper
    assert "migrate-legacy" in helper
    assert "Clearing persisted LLM_HANDOFF_FILE" in install
    assert 'LLM_HANDOFF_FILE=""' in install


def _online_configure_run(module, monkeypatch, kube, output, *, llm_choice,
                          previous_values=None, llm_handoff=None):
    choices = {
        "components": "all",
        "frontend image": "workflow-designer",
        "Database": "in-cluster",
        "Database backend": "postgresql",
        "Configure LLM now": llm_choice,
        "Use same LLM for orchestration": "yes",
        "Registry signing material": "auto",
        "Enable HTTPS with self-signed certificates": "no",
    }
    if llm_choice == "now":
        asks = iter(["v1.0.0", "v1.0.0", "model-a", "https://llm.example/v1/chat/completions"])
        secrets = iter(["key-a", "PgSecret9!", "AdminPassw0rd!xy"])
        optional = iter(["", "", ""])
    else:
        asks = iter(["v1.0.0", "v1.0.0"])
        secrets = iter(["PgSecret9!", "AdminPassw0rd!xy"])
        optional = iter([])
    monkeypatch.setattr(module, "_kubectl_json", kube.run)
    monkeypatch.setattr(module.llm_contract, "_kubectl_json", kube.run)
    monkeypatch.setattr(module, "choose", lambda label, options, default: choices[label])
    monkeypatch.setattr(module, "ask", lambda *a, **k: next(asks))
    monkeypatch.setattr(module, "ask_optional", lambda *a, **k: next(optional))
    monkeypatch.setattr(module, "secret_input", lambda *a, **k: next(secrets))
    monkeypatch.setattr(module, "probe_llm", lambda *a, **k: True)
    monkeypatch.setattr(module, "has_default_storageclass", lambda: True)
    monkeypatch.setattr(module.llm_contract, "validate_helm_render", lambda *a, **k: "")

    def fake_run(command, **kwargs):
        argv = [str(part) for part in command]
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

    monkeypatch.setattr(module.subprocess, "run", fake_run)
    module.configure(
        "openan", "openan", output, tag="tested",
        previous_values=previous_values, llm_handoff=llm_handoff,
    )


def test_online_keep_with_handoff_preserves_refs_without_new_secret(tmp_path, monkeypatch):
    c = contract()
    module = online_wizard()
    kube = install_fake_kube(monkeypatch, c, FakeKube())
    seed_online_legacy(kube)
    patch_values(monkeypatch, c, ONLINE_VALUES)
    handoff = tmp_path / "handoff.json"
    result = c.migrate_legacy_apply("openan", "openan", "online", handoff)
    kube.operations.clear()

    output = tmp_path / "values.json"
    _online_configure_run(
        module, monkeypatch, kube, output,
        llm_choice="keep", previous_values=None, llm_handoff=str(handoff),
    )
    values = json.loads(output.read_text(encoding="utf-8"))
    assert values["registry"]["llmRevision"] == result["components"]["registry"]["llmRevision"]
    assert values["registry"]["llm"]["chat"] == result["components"]["registry"]["values"]["llm"]["chat"]
    assert values["orchestration"]["llmRevision"] == result["components"]["orchestration"]["llmRevision"]
    assert values["orchestration"]["a2atLlm"] == \
        result["components"]["orchestration"]["values"]["a2atLlm"]
    assert not any(
        op[0] == "create" and "-llm-keys-rev-" in op[3]
        for op in kube.operations
    )


def test_online_install_accepts_handoff_environment_and_flag():
    text = (ROOT / "containerized/online-install/install.sh").read_text(encoding="utf-8")
    assert "LLM_HANDOFF_FILE" in text
    assert "--llm-handoff" in text
    assert "--handoff" in text or "exists" in text


def test_cli_migrate_legacy_apply_uses_fake_kubectl_and_helm(tmp_path, monkeypatch, capsys):
    c = contract()
    kube = install_fake_kube(monkeypatch, c, FakeKube())
    seed_offline_legacy(kube)
    handoff = tmp_path / "handoff.json"

    real_run = c.subprocess.run

    def fake_run(command, **kwargs):
        argv = [str(part) for part in command]
        if argv and argv[0] == "/fake/helm":
            assert argv[1:3] == ["get", "values"]
            return subprocess.CompletedProcess(command, 0, json.dumps(OFFLINE_VALUES), "")
        if argv and "kubectl" in argv[0]:
            return kube.run(argv[1:], input=kwargs.get("input"))
        return real_run(command, **kwargs)

    monkeypatch.setattr(c.subprocess, "run", fake_run)
    monkeypatch.setattr(c, "_current_release_values", lambda ns, rel, helm_bin="helm": (
        json.loads(fake_run([helm_bin, "get", "values", rel, "-n", ns, "-o", "json"]).stdout)
    ))
    assert c.main([
        "migrate-legacy",
        "--namespace", "openan",
        "--release", "openan",
        "--installer", "offline",
        "--handoff", str(handoff),
        "--helm-bin", "/fake/helm",
    ]) == 0
    assert handoff.exists()
    data = json.loads(handoff.read_text(encoding="utf-8"))
    assert set(data["components"]) == {"registry", "orchestration"}
    assert "legacy-rc-key" not in capsys.readouterr().out


def test_migrated_offline_handoff_values_pass_real_helm_render(tmp_path, monkeypatch):
    if not HELM:
        pytest.skip("Set HELM_BIN to run real Helm render validation")
    c = contract()
    h = offline_helper()
    kube = install_fake_kube(monkeypatch, c, FakeKube())
    seed_offline_legacy(kube)
    patch_values(monkeypatch, c, OFFLINE_VALUES)
    handoff = tmp_path / "handoff.json"
    c.migrate_legacy_apply("openan", "openan", "offline", handoff)

    base = """\
namespace: openan
database:
  type: postgresql
  existingSecret: openan-db-credentials
  bundled: true
registry:
  enabled: true
  image:
    repository: 127.0.0.1:30500/project-openan/registry-center
    tag: v1.0.0
orchestration:
  enabled: true
  image:
    repository: 127.0.0.1:30500/project-openan/orchestration-center
    tag: v1.0.0
  admin:
    existingSecret: openan-admin
frontend:
  enabled: false
  type: portal
"""
    values_text, state = h.prepare_values(
        base, "keep", None, llm_handoff=str(handoff), env={}
    )
    values_path = tmp_path / "migrated-values.json"
    values_path.write_text(values_text, encoding="utf-8")
    chart = ROOT / "containerized/offline-install/chart"
    lint = subprocess.run(
        [HELM, "lint", str(chart), "--namespace", "openan",
         "--kube-version", "1.33.0", "-f", str(values_path)],
        capture_output=True, text=True, encoding="utf-8", timeout=60,
    )
    assert lint.returncode == 0, lint.stdout + lint.stderr
    rendered = subprocess.run(
        [HELM, "template", "openan", str(chart), "--namespace", "openan",
         "--kube-version", "1.33.0", "-f", str(values_path)],
        capture_output=True, text=True, encoding="utf-8", timeout=60,
    )
    assert rendered.returncode == 0, rendered.stderr
    docs = {
        (doc["kind"], doc["metadata"]["name"]): doc
        for doc in yaml.safe_load_all(rendered.stdout) if isinstance(doc, dict)
    }
    rc_models = yaml.safe_load(
        docs[("ConfigMap", "registry-center-models")]["data"]["models.yaml"]
    )["models"]
    assert rc_models["chat"]["model"] == "legacy-rc-model"
    oc_models = yaml.safe_load(
        docs[("ConfigMap", "orchestration-center-models")]["data"]["models.yaml"]
    )["models"]
    assert oc_models["chat"]["model"] == "legacy-oc-model"


def test_migrated_online_handoff_values_pass_real_helm_lint(tmp_path, monkeypatch):
    if not HELM:
        pytest.skip("Set HELM_BIN to run real Helm render validation")
    c = contract()
    module = online_wizard()
    kube = install_fake_kube(monkeypatch, c, FakeKube())
    seed_online_legacy(kube)
    patch_values(monkeypatch, c, ONLINE_VALUES)
    handoff = tmp_path / "handoff.json"
    c.migrate_legacy_apply("openan", "openan", "online", handoff)

    # Build a complete values document from the canonical handoff fragments;
    # configure keep validation itself is covered by the unit test above.
    doc = handoff_document("online")
    doc["components"] = json.loads(handoff.read_text(encoding="utf-8"))["components"]
    values = {
        "namespace": "openan",
        "database": {"bundled": True, "type": "postgresql",
                     "existingSecret": "openan-pg"},
        "registry": {
            "runtimeSecret": "openan-rc-runtime",
            "credentialSecret": "openan-rc-credentials",
            "modelsConfigMap": "",
            "image": {"tag": "v1.0.0"},
            "signing": {"mode": "auto"},
            "tls": {"enabled": False},
        },
        "orchestration": {
            "runtimeSecret": "openan-oc-runtime",
            "modelsConfigMap": "",
            "image": {"tag": "v1.0.0"},
            "tls": {"enabled": False},
        },
        "frontend": {"enabled": False, "image": {"tag": "v1.0.0"}},
        "ingress": {"host": ""},
    }
    for component in ("registry", "orchestration"):
        values[component].update(doc["components"][component]["values"])
    values_text = c.serialize_values(values)
    values_path = tmp_path / "online-migrated-values.json"
    values_path.write_text(values_text, encoding="utf-8")
    chart = ROOT / "containerized/online-install/openan-chart"
    lint = subprocess.run(
        [HELM, "lint", str(chart), "--namespace", "openan", "-f", str(values_path)],
        capture_output=True, text=True, encoding="utf-8", timeout=60,
    )
    assert lint.returncode == 0, lint.stdout + lint.stderr
    rendered = subprocess.run(
        [HELM, "template", "openan", str(chart), "--namespace", "openan",
         "-f", str(values_path)],
        capture_output=True, text=True, encoding="utf-8", timeout=60,
    )
    assert rendered.returncode == 0, rendered.stderr
    docs = {
        (item["kind"], item["metadata"]["name"]): item
        for item in yaml.safe_load_all(rendered.stdout) if isinstance(item, dict)
    }
    rc_models = yaml.safe_load(
        docs[("ConfigMap", "registry-center-models")]["data"]["models.yaml"]
    )["models"]
    assert rc_models["chat"]["model"] == "legacy-rc-chat"
    assert rc_models["embed"]["model"] == "legacy-rc-embed"
    oc_env = docs[("Deployment", "orchestration-center")]["spec"]["template"]["spec"]["containers"][0]["env"]
    a2at = next(item for item in oc_env if item["name"] == "A2AT_LLM_API_KEY")
    assert a2at["valueFrom"]["secretKeyRef"]["key"] == "orchestration-a2at-api-key"

def test_migrate_metadata_patch_failure_rolls_back_patches_and_secrets(tmp_path, monkeypatch):
    c = contract()
    kube = FakeKube()
    kube.fail_patch_at = 2
    install_fake_kube(monkeypatch, c, kube)
    seed_offline_legacy(kube)
    patch_values(monkeypatch, c, OFFLINE_VALUES)
    handoff = tmp_path / "handoff.json"
    with pytest.raises(c.ContractError) as error:
        c.migrate_legacy_apply("openan", "openan", "offline", handoff)
    assert "leaked" not in str(error.value)
    assert not handoff.exists()
    assert not any(
        kind == "secret" and "-llm-keys-rev-" in name
        for kind, _, name in kube.objects
    )
    admin = kube.objects[("secret", "openan", "openan-admin")]
    assert admin["metadata"]["labels"] == {"openan-offline-installer": "true"}
    assert "openan.kubernetes.io/installer" not in admin["metadata"].get("annotations", {})
    db = kube.objects[("secret", "openan", "openan-db-credentials")]
    assert db["metadata"]["labels"] == {"openan-offline-installer": "true"}
    legacy_llm = kube.objects[("secret", "openan", "openan-llm-keys")]
    assert legacy_llm["metadata"]["labels"] == {"openan-offline-installer": "true"}
    assert "openan.kubernetes.io/lifecycle" not in legacy_llm["metadata"].get("annotations", {})


def test_migrate_handoff_write_failure_rolls_back_cluster_mutations(tmp_path, monkeypatch):
    c = contract()
    kube = install_fake_kube(monkeypatch, c, FakeKube())
    seed_offline_legacy(kube)
    patch_values(monkeypatch, c, OFFLINE_VALUES)
    before = {
        name: copy.deepcopy(kube.objects[("secret", "openan", name)])
        for name in ("openan-llm-keys", "openan-db-credentials", "openan-admin")
    }
    handoff = tmp_path / "handoff.json"

    def fail_write(*args, **kwargs):
        raise c.ContractError("synthetic handoff write failure")

    monkeypatch.setattr(c, "write_handoff", fail_write)
    with pytest.raises(c.ContractError, match="synthetic handoff write failure"):
        c.migrate_legacy_apply("openan", "openan", "offline", handoff)
    assert not handoff.exists()
    assert not any(
        kind == "secret" and "-llm-keys-rev-" in name
        for kind, _, name in kube.objects
    )
    for name, original in before.items():
        restored = kube.objects[("secret", "openan", name)]
        assert restored["metadata"].get("labels", {}) == original["metadata"].get("labels", {})
        assert restored["metadata"].get("annotations", {}) == original["metadata"].get("annotations", {})
        assert restored["data"] == original["data"]


def test_migrate_unwritable_handoff_path_fails_before_cluster_mutation(tmp_path, monkeypatch):
    c = contract()
    kube = install_fake_kube(monkeypatch, c, FakeKube())
    seed_offline_legacy(kube)
    patch_values(monkeypatch, c, OFFLINE_VALUES)
    blocked = tmp_path / "not-a-directory"
    blocked.write_text("file", encoding="utf-8")
    handoff = blocked / "handoff.json"
    before = copy.deepcopy(kube.objects)
    with pytest.raises(c.ContractError, match="handoff|directory|writable"):
        c.migrate_legacy_apply("openan", "openan", "offline", handoff)
    assert kube.operations == []
    assert kube.objects == before
    assert not handoff.exists()


def test_migrate_second_run_preserves_empty_components_audit_handoff(tmp_path, monkeypatch):
    c = contract()
    kube = install_fake_kube(monkeypatch, c, FakeKube())
    seed_secret(
        kube, "openan", "openan-db-credentials",
        {"password": "legacy-db-password"},
        {"openan-offline-installer": "true"},
    )
    patch_values(monkeypatch, c, {})
    handoff = tmp_path / "handoff.json"
    first = c.migrate_legacy_apply("openan", "openan", "offline", handoff)
    assert first["components"] == {}
    first_text = handoff.read_text(encoding="utf-8")
    data = json.loads(first_text)
    assert data["components"] == {}
    assert data["adopted_resources"]
    assert data["actions"]
    kube.operations.clear()
    second = c.migrate_legacy_apply("openan", "openan", "offline", handoff)
    assert second["components"] == {}
    assert kube.operations == []
    assert handoff.read_text(encoding="utf-8") == first_text


@pytest.mark.parametrize("content", [
    "{not-json",
    json.dumps({"namespace": "openan", "release": "openan", "installer": "offline"}),
])
def test_migrate_invalid_existing_handoff_fails_not_replaced(
        tmp_path, monkeypatch, content):
    c = contract()
    kube = install_fake_kube(monkeypatch, c, FakeKube())
    seed_offline_legacy(kube)
    patch_values(monkeypatch, c, OFFLINE_VALUES)
    handoff = tmp_path / "handoff.json"
    handoff.write_text(content, encoding="utf-8")
    if os.name != "nt":
        os.chmod(handoff, 0o600)
    before_objects = copy.deepcopy(kube.objects)
    with pytest.raises(c.ContractError):
        c.migrate_legacy_apply("openan", "openan", "offline", handoff)
    assert kube.operations == []
    assert kube.objects == before_objects
    assert handoff.read_text(encoding="utf-8") == content


def test_dry_run_missing_model_fails_and_planned_creates_are_listed(
        tmp_path, monkeypatch, capsys):
    c = contract()
    kube = install_fake_kube(monkeypatch, c, FakeKube())
    seed_offline_legacy(kube)
    patch_values(monkeypatch, c, {})
    handoff = tmp_path / "handoff.json"
    with pytest.raises(c.ContractError, match="configure"):
        c.migrate_legacy_plan("openan", "openan", "offline")
    assert kube.operations == []
    assert c.main([
        "migrate-legacy", "--namespace", "openan", "--release", "openan",
        "--installer", "offline", "--handoff", str(handoff), "--dry-run",
    ]) == 1
    assert "configure" in capsys.readouterr().err
    assert kube.operations == []
    assert not handoff.exists()

    patch_values(monkeypatch, c, OFFLINE_VALUES)
    plan = c.migrate_legacy_plan("openan", "openan", "offline")
    create_items = {
        item["name"]: item for item in plan["items"]
        if item.get("action") == "create"
    }
    assert set(plan["components"]) == {"registry", "orchestration"}
    for component in ("registry", "orchestration"):
        secret = plan["components"][component]["secret"]
        assert create_items[secret] == {
            "kind": "secret", "name": secret,
            "action": "create", "component": component,
        }


def test_current_release_values_fail_closed_and_notfound_empty(monkeypatch):
    c = contract()

    def fake_result(code, stdout="", stderr=""):
        monkeypatch.setattr(
            c.subprocess, "run",
            lambda command, **kwargs: subprocess.CompletedProcess(
                command, code, stdout, stderr
            ),
        )

    fake_result(0, "", "")
    assert c._current_release_values("openan", "openan") == {}
    fake_result(1, "", "Error: release: not found")
    assert c._current_release_values("openan", "openan") == {}
    fake_result(1, "", "Error from server (Forbidden): secrets is forbidden")
    with pytest.raises(c.ContractError, match="helm get values failed"):
        c._current_release_values("openan", "openan")
    fake_result(0, "not-json", "")
    with pytest.raises(c.ContractError, match="not valid JSON"):
        c._current_release_values("openan", "openan")
    fake_result(0, "[]", "")
    with pytest.raises(c.ContractError, match="JSON object"):
        c._current_release_values("openan", "openan")

    def timeout_run(command, **kwargs):
        raise subprocess.TimeoutExpired(command, kwargs["timeout"])

    monkeypatch.setattr(c.subprocess, "run", timeout_run)
    with pytest.raises(c.ContractError, match="timed out"):
        c._current_release_values("openan", "openan")

    def oserror_run(command, **kwargs):
        raise FileNotFoundError("helm missing")

    monkeypatch.setattr(c.subprocess, "run", oserror_run)
    with pytest.raises(c.ContractError, match="failed to start"):
        c._current_release_values("openan", "openan")


def test_kubectl_optional_get_fail_closed_and_notfound_none(monkeypatch):
    c = contract()

    def set_result(code, stdout="", stderr=""):
        monkeypatch.setattr(
            c, "_kubectl_json",
            lambda args, stdin=None: subprocess.CompletedProcess(
                ["kubectl", *args], code, stdout, stderr
            ),
        )

    set_result(0, "", "")
    assert c._kubectl_get_optional_json("secret", "openan", "x") is None
    set_result(1, "", 'Error from server (NotFound): secrets "x" not found')
    assert c._kubectl_get_optional_json("secret", "openan", "x") is None
    set_result(1, "", "Error from server (Forbidden): secrets is forbidden")
    with pytest.raises(c.ContractError, match="kubectl get secret/x failed"):
        c._kubectl_get_optional_json("secret", "openan", "x")
    set_result(0, "{bad", "")
    with pytest.raises(c.ContractError, match="invalid JSON"):
        c._kubectl_get_optional_json("secret", "openan", "x")


@pytest.mark.parametrize("mutate,match", [
    (lambda d: d["components"]["registry"]["values"]["llm"]["chat"].__setitem__(
        "existingSecret", ""), "existingSecret is required"),
    (lambda d: d["components"]["registry"]["values"]["llm"]["chat"].__setitem__(
        "existingSecretKey", ""), "existingSecretKey is required"),
    (lambda d: d["components"]["registry"]["values"]["llm"]["chat"].__setitem__(
        "existingSecretKey", "wrong-key"), "existingSecretKey must be"),
    (lambda d: d["components"]["registry"]["values"]["llm"]["chat"].__setitem__(
        "model", ""), "model is required"),
    (lambda d: d["components"]["registry"]["values"]["llm"]["chat"].__setitem__(
        "provider", ""), "provider is required"),
    (lambda d: d["components"]["orchestration"]["values"]["a2atLlm"].update({
        "provider": "openai", "model": "a2at", "baseUrl": "https://a2at",
        "existingSecret": "openan-oc-llm-keys-rev-0123456789abcdef",
        "existingSecretKey": "",
    }), "existingSecretKey is required"),
    (lambda d: d["components"]["orchestration"]["values"]["a2atLlm"].update({
        "provider": "openai", "model": "a2at", "baseUrl": "https://a2at",
        "existingSecret": "openan-oc-llm-keys-rev-0123456789abcdef",
        "existingSecretKey": "wrong-key",
    }), "existingSecretKey must be"),
    (lambda d: d.__setitem__("adopted_resources", [
        {"kind": "deployment", "name": "x", "action": "adopt"}]),
     "kind must be"),
    (lambda d: d.__setitem__("adopted_resources", [
        {"kind": "secret", "action": "adopt"}]), "require kind and name"),
    (lambda d: d.__setitem__("adopted_resources", [
        {"kind": "secret", "name": " ", "action": "adopt"}]), "name must be nonempty"),
])
def test_handoff_validation_enforces_canonical_fields_and_resources(
        tmp_path, mutate, match):
    c = contract()
    data = handoff_document()
    mutate(data)
    path = tmp_path / "handoff.json"
    write_handoff_file(c, path, data)
    with pytest.raises(c.ContractError, match=match):
        c.load_handoff(path, installer="online", release="openan", namespace="openan")


def test_write_handoff_validates_payload_shape_and_rejects_invalid_target(tmp_path):
    c = contract()
    invalid = handoff_document()
    invalid["adopted_resources"] = [
        {"kind": "deployment", "name": "x", "action": "adopt"}
    ]
    path = tmp_path / "handoff.json"
    with pytest.raises(c.ContractError, match="kind must be"):
        c.write_handoff(path, invalid)
    assert not path.exists()
    assert not any(p.name.startswith(".openan-handoff-") for p in tmp_path.iterdir())

    c.write_handoff(path, handoff_document())
    assert json.loads(path.read_text(encoding="utf-8"))["installer"] == "online"
    assert not any(p.name.startswith(".openan-handoff-") for p in tmp_path.iterdir())
    if os.name != "nt":
        assert oct(path.stat().st_mode & 0o777) == "0o600"
        os.chmod(path, 0o644)
        with pytest.raises(c.ContractError, match="exactly 0600"):
            c.write_handoff(path, handoff_document())


def test_handoff_rejects_symlink_and_non_regular_files(tmp_path):
    c = contract()
    target = tmp_path / "real.json"
    c.write_handoff(target, handoff_document())
    link = tmp_path / "link.json"
    try:
        os.symlink(target, link)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks unavailable")
    with pytest.raises(c.ContractError, match="symbolic link"):
        c.load_handoff(link, installer="online", release="openan", namespace="openan")
    with pytest.raises(c.ContractError, match="symbolic link"):
        c.write_handoff(link, handoff_document())
    directory = tmp_path / "handoff-dir"
    directory.mkdir()
    with pytest.raises(c.ContractError, match="regular file"):
        c.load_handoff(directory, installer="online", release="openan", namespace="openan")


def test_online_keep_preflight_rejects_missing_secret_key(tmp_path, monkeypatch):
    c = contract()
    module = online_wizard()
    kube = install_fake_kube(monkeypatch, c, FakeKube())
    handoff = handoff_document("online")
    secret = handoff["components"]["registry"]["secret"]
    kube.seed(
        "secret", "openan", secret,
        c.secret_document("openan", secret, {"other-key": "value"}, "online"),
    )
    handoff_path = tmp_path / "handoff.json"
    c.write_handoff(handoff_path, handoff)
    output = tmp_path / "values.json"
    with pytest.raises(ValueError, match="missing key"):
        _online_configure_run(
            module, monkeypatch, kube, output,
            llm_choice="keep", llm_handoff=str(handoff_path),
        )
    assert kube.operations == []
    assert not output.exists()


def test_offline_keep_preflight_rejects_missing_secret_key(tmp_path, monkeypatch):
    c = contract()
    h = offline_helper()
    hc = h.get_contract()
    kube = install_fake_kube(monkeypatch, hc, FakeKube())
    handoff = handoff_document("offline")
    secret = handoff["components"]["registry"]["secret"]
    kube.seed(
        "secret", "openan", secret,
        {
            "metadata": {
                "labels": {"app.kubernetes.io/managed-by": "openan-installer"},
                "annotations": {"openan.kubernetes.io/installer": "offline"},
            },
            "data": {"other-key": b64("value")},
        },
    )
    handoff_path = tmp_path / "handoff.json"
    c.write_handoff(handoff_path, handoff)
    base = """\
namespace: openan
database:
  type: postgresql
  existingSecret: openan-db-credentials
registry:
  enabled: true
orchestration:
  enabled: true
frontend:
  enabled: false
  type: portal
"""
    base_path = tmp_path / "base.yaml"
    base_path.write_text(base, encoding="utf-8")
    output = tmp_path / "values.json"
    state = tmp_path / "state.json"
    monkeypatch.setattr(hc, "validate_helm_render", lambda *a, **k: "")
    with pytest.raises(ValueError, match="missing key"):
        h.generate_values(
            str(base_path), str(output), str(state), "openan",
            str(ROOT / "containerized/offline-install/chart"),
            mode="keep", existing_release=True,
            llm_handoff=str(handoff_path), env={},
        )
    assert kube.operations == []
    assert not output.exists()
    assert not state.exists()


def test_offline_migrates_models_from_chart_configmaps_and_deprecates_legacy(
        tmp_path, monkeypatch):
    c = contract()
    kube = install_fake_kube(monkeypatch, c, FakeKube())
    seed_secret(
        kube, "openan", "openan-llm-keys",
        {"registry-chat": "legacy-rc-key", "orch-chat": "legacy-oc-key"},
        {"openan-offline-installer": "true"},
    )
    rc_models = """\
models:
  chat: # trailing comment
    provider: "openai_compatible"
    model: "legacy-rc-model" # trailing comment
    url: "https://legacy.example/v1/chat/completions?x=1#frag" # trailing
"""
    oc_models = """\
models:
  chat:
    provider: openai_compatible
    model: legacy-oc-model # trailing comment
    url: https://legacy.example/v1/chat/completions # trailing comment
"""
    seed_configmap(
        kube, "openan", "registry-center-models",
        {"models.yaml": rc_models},
        {"openan-offline-installer": "true"},
    )
    seed_configmap(
        kube, "openan", "orchestration-center-models",
        {"models.yaml": oc_models},
        {"app.kubernetes.io/managed-by": "Helm"},
        {"meta.helm.sh/release-name": "openan", "meta.helm.sh/release-namespace": "openan"},
    )
    patch_values(monkeypatch, c, {})
    orch_before = copy.deepcopy(
        kube.objects[("configmap", "openan", "orchestration-center-models")]
    )
    handoff = tmp_path / "handoff.json"
    result = c.migrate_legacy_apply("openan", "openan", "offline", handoff)
    assert result["components"]["registry"]["values"]["llm"]["chat"]["model"] == "legacy-rc-model"
    assert result["components"]["registry"]["values"]["llm"]["chat"]["url"] == (
        "https://legacy.example/v1/chat/completions?x=1#frag"
    )
    assert result["components"]["orchestration"]["values"]["llm"]["chat"]["model"] == "legacy-oc-model"
    rc_cm = kube.objects[("configmap", "openan", "registry-center-models")]
    assert_unified(rc_cm["metadata"], "offline", deprecated=True)
    assert kube.objects[("configmap", "openan", "orchestration-center-models")] == orch_before


def test_migrate_ignores_invalid_unrelated_legacy_secret_keys(tmp_path, monkeypatch):
    c = contract()
    kube = install_fake_kube(monkeypatch, c, FakeKube())
    kube.seed(
        "secret", "openan", "openan-llm-keys",
        {
            "metadata": {
                "labels": {"openan-offline-installer": "true"},
                "annotations": {},
            },
            "data": {
                "registry-chat": b64("legacy-rc-key"),
                "orch-chat": b64("legacy-oc-key"),
                "unrelated-binary": base64.b64encode(b"\xff\xfe").decode("ascii"),
                "unrelated-broken-base64": "!!!not-base64!!!",
            },
        },
    )
    patch_values(monkeypatch, c, OFFLINE_VALUES)
    handoff = tmp_path / "handoff.json"
    result = c.migrate_legacy_apply("openan", "openan", "offline", handoff)
    assert set(result["components"]) == {"registry", "orchestration"}
    old = kube.objects[("secret", "openan", "openan-llm-keys")]
    assert old["data"]["unrelated-binary"] == base64.b64encode(b"\xff\xfe").decode("ascii")
    assert old["data"]["unrelated-broken-base64"] == "!!!not-base64!!!"


def test_legacy_guidance_is_actionable_and_distinguishes_helm_ownership(monkeypatch):
    c = contract()
    guidance = c.legacy_migration_guidance("offline")
    for token in (
        "migrate-legacy", "--namespace <namespace>", "--release <release>",
        "--installer offline", "--installer online|offline", "--helm-bin <helm>",
        "--dry-run", "--handoff <path>", "KUBECTL_BIN=<kubectl>",
        "containerized/common/llm_contract.py", "scripts/lib/llm_contract.py",
        "LLM_HANDOFF_FILE=<path>", "--llm-handoff <path>", "keep mode",
    ):
        assert token in guidance

    kube = install_fake_kube(monkeypatch, c, FakeKube())
    kube.seed(
        "configmap", "openan", "openan-values",
        {"metadata": {"labels": {"app": "operator"}, "annotations": {}}},
    )
    with pytest.raises(c.OwnershipConflictError) as error:
        c.preflight_chart_configmap("openan", "openan", "openan-values")
    message = str(error.value)
    assert "Helm release ownership" in message
    assert "migrate-legacy" in message
    assert "cannot change Helm ownership" in message
    assert "--handoff <path>" in message
    assert "LLM_HANDOFF_FILE=<path>" in message

    module = online_wizard()
    online_message = str(module._legacy_llm_error("registry"))
    for token in (
        "--namespace <namespace>", "--release <release>",
        "--installer online", "--installer online|offline", "--helm-bin <helm>",
        "--dry-run", "--handoff <path>", "--llm-handoff <path>",
        "LLM_HANDOFF_FILE=<path>", "keep mode",
    ):
        assert token in online_message
    offline_text = (
        ROOT / "containerized/offline-install/scripts/lib/llm_install.py"
    ).read_text(encoding="utf-8")
    for token in (
        "--namespace <namespace>", "--release <release>", "--installer offline",
        "--installer online|offline", "--helm-bin <helm>", "--dry-run",
        "--handoff <path>", "KUBECTL_BIN=<kubectl>",
        "LLM_HANDOFF_FILE=<path>", "--llm-handoff <path>", "keep mode",
        "scripts/lib/llm_contract.py", "containerized/common/llm_contract.py",
    ):
        assert token in offline_text

def test_shared_child_env_strips_llm_secret_env_vars(monkeypatch):
    c = contract()
    monkeypatch.setenv("REGISTRY_CHAT_APIKEY", "registry-secret")
    monkeypatch.setenv("LLM_CHAT_API_KEY", "llm-secret")
    monkeypatch.setenv("A2AT_LLM_API_KEY", "a2at-secret")
    monkeypatch.setenv("OPENAN_VISIBLE_ENV", "keep-me")
    captured = []

    def fake_run(command, **kwargs):
        captured.append(kwargs.get("env"))
        if command[:2] == ["helm", "get"]:
            return subprocess.CompletedProcess(command, 0, "{}", "")
        return subprocess.CompletedProcess(command, 0, "{}", "")

    monkeypatch.setattr(c.subprocess, "run", fake_run)
    c._kubectl_json(["get", "secret", "x"])
    c._run_helm(["helm", "lint"], "lint")
    c._current_release_values("openan", "openan")
    assert len(captured) == 3
    for child_env in captured:
        assert child_env is not None
        assert child_env.get("OPENAN_VISIBLE_ENV") == "keep-me"
        for secret_var in (
            "REGISTRY_CHAT_APIKEY", "LLM_CHAT_API_KEY", "A2AT_LLM_API_KEY",
        ):
            assert secret_var not in child_env


def test_sanitized_child_env_strips_secret_patterns_without_overmatching(
        monkeypatch):
    c = contract()
    secret_env = {
        "OC_ADMIN_PASSWORD": "admin-secret",
        "DB_PASSWORD": "db-secret",
        "SERVICE_PASSWORD": "svc-secret",
        "GITHUB_TOKEN": "token-secret",
        "CLIENT_SECRET": "client-secret",
        "MY_API_KEY": "key-secret",
        "SOMETHING_APIKEY": "apikey-secret",
    }
    harmless_env = {
        "OPENAN_VISIBLE_ENV": "keep-me",
        "PASSWORD_POLICY": "strict",
        "TOKEN_COUNT": "3",
        "SECRET_NAME": "not-a-secret",
        "API_KEY_ROTATION": "enabled",
        "APIKEY_LENGTH": "32",
    }
    for name, value in {**secret_env, **harmless_env}.items():
        monkeypatch.setenv(name, value)
    for name in secret_env:
        assert c.is_secret_env_name(name)
    for name in harmless_env:
        assert not c.is_secret_env_name(name)
    child = c._sanitized_child_env()
    for name in secret_env:
        assert name not in child
    for name, value in harmless_env.items():
        assert child.get(name) == value


def test_offline_keep_prefers_canonical_previous_values_over_stale_handoff(tmp_path):
    c = contract()
    h = offline_helper()
    previous_doc = handoff_document("online")
    previous_values = {
        component: copy.deepcopy(entry["values"])
        for component, entry in previous_doc["components"].items()
    }
    base = """\
namespace: openan
database:
  type: postgresql
  existingSecret: openan-db-credentials
registry:
  enabled: true
orchestration:
  enabled: true
frontend:
  enabled: false
  type: portal
"""
    values_text, state = h.prepare_values(
        base, "keep", previous_values,
        llm_handoff=str(tmp_path / "stale-missing-handoff.json"), env={},
    )
    values = json.loads(values_text)
    assert values["registry"]["llmRevision"] == previous_values["registry"]["llmRevision"]
    assert values["registry"]["llm"]["chat"]["existingSecret"] == (
        previous_values["registry"]["llm"]["chat"]["existingSecret"]
    )
    assert state["handoff_ignored"] is True
    assert state["component_secrets"] == {}


def test_online_keep_prefers_canonical_previous_values_over_stale_handoff(tmp_path, monkeypatch):
    c = contract()
    module = online_wizard()
    kube = install_fake_kube(monkeypatch, c, FakeKube())
    stale_handoff_doc = handoff_document("online")
    previous_values = {
        component: copy.deepcopy(entry["values"])
        for component, entry in stale_handoff_doc["components"].items()
    }
    new_revision = "rev-bbbbbbbbbbbbbbbb"
    new_secret = f"openan-rc-llm-keys-{new_revision}"
    previous_values["registry"]["llmRevision"] = new_revision
    for capability in previous_values["registry"]["llm"].values():
        if capability["existingSecret"]:
            capability["existingSecret"] = new_secret
    kube.seed(
        "secret", "openan", new_secret,
        c.secret_document(
            "openan", new_secret, {"registry-llm-chat-api-key": "value"}, "online"
        ),
    )
    stale_handoff = tmp_path / "stale-handoff.json"
    c.write_handoff(stale_handoff, stale_handoff_doc)
    output = tmp_path / "values.json"
    _online_configure_run(
        module, monkeypatch, kube, output,
        llm_choice="keep", previous_values=previous_values,
        llm_handoff=str(stale_handoff),
    )
    values = json.loads(output.read_text(encoding="utf-8"))
    assert values["registry"]["llmRevision"] == new_revision
    assert values["registry"]["llm"]["chat"]["existingSecret"] == new_secret
    assert not any(
        op[0] == "create" and "-llm-keys-rev-" in op[3]
        for op in kube.operations
    )


def test_online_preflight_chart_secret_conflict_blocks_mutations(tmp_path, monkeypatch):
    c = contract()
    module = online_wizard()
    kube = install_fake_kube(monkeypatch, c, FakeKube())
    kube.seed("secret", "openan", "registry-center-secret", {
        "metadata": {"labels": {"app": "operator"}, "annotations": {}},
        "data": {},
    })
    output = tmp_path / "values.json"
    with pytest.raises(module.llm_contract.OwnershipConflictError, match="registry-center-secret"):
        _online_configure_run(
            module, monkeypatch, kube, output, llm_choice="clear"
        )
    assert kube.operations == []
    assert not output.exists()


def test_offline_preflight_chart_secret_conflict_blocks_mutations(tmp_path, monkeypatch):
    c = contract()
    h = offline_helper()
    hc = h.get_contract()
    kube = install_fake_kube(monkeypatch, hc, FakeKube())
    kube.seed("secret", "openan", "registry-center-signing", {
        "metadata": {"labels": {"app": "operator"}, "annotations": {}},
        "data": {},
    })
    base = """\
namespace: openan
database:
  type: postgresql
  existingSecret: openan-db-credentials
registry:
  enabled: true
orchestration:
  enabled: true
frontend:
  enabled: false
  type: portal
"""
    base_path = tmp_path / "base.yaml"
    base_path.write_text(base, encoding="utf-8")
    output = tmp_path / "values.json"
    state = tmp_path / "state.json"
    monkeypatch.setattr(hc, "validate_helm_render", lambda *a, **k: "")
    with pytest.raises(hc.OwnershipConflictError, match="registry-center-signing"):
        h.generate_values(
            str(base_path), str(output), str(state), "openan",
            str(ROOT / "containerized/offline-install/chart"),
            mode="clear", existing_release=False, env={},
        )
    assert kube.operations == []
    assert not output.exists()
    assert not state.exists()


def test_offline_chart_managed_secrets_include_chart_rendered_names():
    h = offline_helper()
    base = """\
namespace: openan
https:
  enabled: true
registry:
  enabled: true
  signing:
    mode: auto
  tls:
    mode: auto
orchestration:
  enabled: true
  admin:
    initialPassword: secret
  tls:
    mode: auto
frontend:
  enabled: false
"""
    _, state = h.prepare_values(base, "clear", None, env={})
    assert set(h.chart_managed_secrets(state)) == {
        "registry-center-secret", "registry-center-signing",
        "registry-center-tls", "orchestration-center-secret",
        "orchestration-center-admin", "orchestration-center-tls",
    }


def test_offline_uninstall_removes_deprecated_legacy_resources_via_cleanup():
    text = (
        ROOT / "containerized/offline-install/scripts/uninstall.sh"
    ).read_text(encoding="utf-8")
    assert "cleanup" in text
    assert "--installer offline" in text
    assert "openan.kubernetes.io/lifecycle" in text
    assert "deprecated" in text
    assert "delete configmap" in text
    assert "openan-llm-keys" not in text
    online_text = (
        ROOT / "containerized/online-install/uninstall.sh"
    ).read_text(encoding="utf-8")
    assert "cleanup" in online_text
    assert "--installer online" in online_text
    assert "remove_deprecated_installer_resources" in online_text

LEGACY_OFFLINE_DEFAULT_MODELS = """\
models:
  chat:
    provider: openai_compatible
    model: your-chat-model
    url: https://your-llm-provider.com/v1/chat/completions
    api_key_env: LLM_CHAT_API_KEY
  embed:
    provider: openai_compatible
    model: your-embed-model
    url: https://your-llm-provider.com/v1/embeddings
    api_key_env: LLM_EMBED_API_KEY
  rerank:
    provider: openai_compatible
    model: your-rerank-model
    url: https://your-llm-provider.com/v1/rerank
    api_key_env: LLM_RERANK_API_KEY
"""


def _legacy_offline_models(chat=None, embed=None, rerank=None):
    def block(name, default_model, default_url, override, env_name):
        model, url = override if override else (default_model, default_url)
        return (
            f"  {name}:\n"
            "    provider: openai_compatible\n"
            f"    model: {model}\n"
            f"    url: {url}\n"
            f"    api_key_env: {env_name}\n"
        )
    return (
        "models:\n"
        + block("chat", "your-chat-model",
                "https://your-llm-provider.com/v1/chat/completions",
                chat, "LLM_CHAT_API_KEY")
        + block("embed", "your-embed-model",
                "https://your-llm-provider.com/v1/embeddings",
                embed, "LLM_EMBED_API_KEY")
        + block("rerank", "your-rerank-model",
                "https://your-llm-provider.com/v1/rerank",
                rerank, "LLM_RERANK_API_KEY")
    )


def test_legacy_placeholder_detection_covers_all_chart_defaults():
    c = contract()
    for capability, defaults in c.PLACEHOLDER_LEGACY_CAPABILITIES.items():
        assert c._is_placeholder_model(
            defaults["model"], defaults["url"]
        ), capability
    assert c._is_placeholder_model(
        "any-model", "https://your-llm-provider.com/v1/anything"
    )
    assert not c._is_placeholder_model(
        "text-embedding-3-large", "https://api.example/v1/embeddings"
    )


def test_old_offline_default_models_placeholders_do_not_block_no_llm_migration(
        tmp_path, monkeypatch):
    c = contract()
    kube = install_fake_kube(monkeypatch, c, FakeKube())
    seed_configmap(
        kube, "openan", "registry-center-models",
        {"models.yaml": LEGACY_OFFLINE_DEFAULT_MODELS},
        {"app.kubernetes.io/managed-by": "Helm"},
        {"meta.helm.sh/release-name": "openan",
         "meta.helm.sh/release-namespace": "openan"},
    )
    patch_values(monkeypatch, c, {})
    before_cm = copy.deepcopy(
        kube.objects[("configmap", "openan", "registry-center-models")]
    )
    handoff = tmp_path / "handoff.json"
    result = c.migrate_legacy_apply("openan", "openan", "offline", handoff)
    assert result["components"] == {}
    data = json.loads(handoff.read_text(encoding="utf-8"))
    assert data["components"] == {}
    assert kube.objects[("configmap", "openan", "registry-center-models")] == before_cm
    assert not any(op[0] == "create" for op in kube.operations)


def test_old_offline_only_chat_migrates_with_default_embed_rerank_placeholders(
        tmp_path, monkeypatch):
    c = contract()
    kube = install_fake_kube(monkeypatch, c, FakeKube())
    seed_configmap(
        kube, "openan", "registry-center-models",
        {"models.yaml": _legacy_offline_models(
            chat=("legacy-rc-model", "https://legacy.example/v1/chat/completions")
        )},
        {"app.kubernetes.io/managed-by": "Helm"},
        {"meta.helm.sh/release-name": "openan",
         "meta.helm.sh/release-namespace": "openan"},
    )
    seed_secret(
        kube, "openan", "openan-llm-keys",
        {"registry-chat": "legacy-rc-key"},
        {"openan-offline-installer": "true"},
    )
    patch_values(monkeypatch, c, {})
    handoff = tmp_path / "handoff.json"
    result = c.migrate_legacy_apply("openan", "openan", "offline", handoff)
    assert set(result["components"]) == {"registry"}
    assert result["components"]["registry"]["values"]["llm"]["chat"]["model"] == "legacy-rc-model"
    assert result["components"]["registry"]["values"]["llm"]["chat"]["url"] == (
        "https://legacy.example/v1/chat/completions"
    )
    assert result["components"]["registry"]["values"]["llm"]["embed"]["model"] == ""
    assert result["components"]["registry"]["values"]["llm"]["rerank"]["model"] == ""


@pytest.mark.parametrize("capability", ["embed", "rerank"])
def test_old_offline_real_embed_or_rerank_without_key_still_fails(
        tmp_path, monkeypatch, capability):
    c = contract()
    kube = install_fake_kube(monkeypatch, c, FakeKube())
    override = (
        ("text-embedding-3-large", "https://api.example/v1/embeddings")
        if capability == "embed"
        else ("bge-reranker-v2", "https://api.example/v1/rerank")
    )
    kwargs = {capability: override}
    seed_configmap(
        kube, "openan", "registry-center-models",
        {"models.yaml": _legacy_offline_models(**kwargs)},
        {"app.kubernetes.io/managed-by": "Helm"},
        {"meta.helm.sh/release-name": "openan",
         "meta.helm.sh/release-namespace": "openan"},
    )
    patch_values(monkeypatch, c, {})
    handoff = tmp_path / "handoff.json"
    before = copy.deepcopy(kube.objects)
    with pytest.raises(c.ContractError, match=f"legacy registry {capability}"):
        c.migrate_legacy_apply("openan", "openan", "offline", handoff)
    assert kube.operations == []
    assert kube.objects == before
    assert not handoff.exists()
