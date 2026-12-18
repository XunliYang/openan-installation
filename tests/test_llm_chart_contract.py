# Copyright (c) 2026 Huawei Technologies Co., Ltd.
# All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Online/offline Helm chart LLM contract parity tests."""
import json
import os
from pathlib import Path
import shutil
import subprocess

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
HELM = os.environ.get("HELM_BIN") or shutil.which("helm")
CHARTS = {
    "online": ROOT / "containerized/online-install/openan-chart",
    "offline": ROOT / "containerized/offline-install/chart",
}

BASE_VALUES = {
    "online": {
        "namespace": "openan",
        "database": {"existingSecret": "postgres-secret"},
        "registry": {
            "image": {"tag": "contract"},
            "runtimeSecret": "rc-runtime",
            "credentialSecret": "rc-credentials",
            "signing": {"mode": "off"},
        },
        "orchestration": {
            "image": {"tag": "contract"},
            "runtimeSecret": "oc-runtime",
        },
        "frontend": {
            "type": "workflow-designer",
            "image": {"tag": "contract"},
        },
    },
    "offline": {
        "namespace": "openan",
        "database": {"existingSecret": "openan-db-credentials"},
        "registry": {"image": {"tag": "contract"}},
        "orchestration": {"image": {"tag": "contract"}},
        "frontend": {"image": {"tag": "contract"}},
    },
}


def _merge(base, override):
    result = dict(base)
    for key, value in (override or {}).items():
        if isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = _merge(result[key], value)
        else:
            result[key] = value
    return result


def _run_helm(chart, overrides, tmp_path):
    if not HELM:
        pytest.skip("Set HELM_BIN to run real Helm render validation")
    values = _merge(BASE_VALUES[chart], overrides)
    values_path = tmp_path / f"{chart}-values.json"
    values_path.write_text(json.dumps(values), encoding="utf-8")
    return subprocess.run(
        [
            HELM,
            "template",
            "contract",
            str(CHARTS[chart]),
            "--namespace",
            "openan",
            "--kube-version",
            "1.33.0",
            "-f",
            str(values_path),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
    )


def _load_docs(stdout):
    docs = {}
    for doc in yaml.safe_load_all(stdout):
        if isinstance(doc, dict):
            docs[f"{doc['kind']}/{doc['metadata']['name']}"] = doc
    return docs


def render(chart, overrides=None, tmp_path=None):
    assert tmp_path is not None
    result = _run_helm(chart, overrides, tmp_path)
    assert result.returncode == 0, result.stdout + result.stderr
    return _load_docs(result.stdout)


@pytest.mark.parametrize("chart", ["online", "offline"])
def test_optional_registry_models_default_empty_and_only_chat_renders(chart, tmp_path):
    values = yaml.safe_load(
        (CHARTS[chart] / "values.yaml").read_text(encoding="utf-8")
    )
    registry_llm = values["registry"]["llm"]
    assert registry_llm["chat"]["model"] == "your-chat-model"
    assert registry_llm["chat"]["url"]
    for capability in ("embed", "rerank"):
        assert registry_llm[capability]["model"] == ""
        assert registry_llm[capability]["url"] == ""

    docs = render(chart, None, tmp_path)
    rc_models = yaml.safe_load(
        docs["ConfigMap/registry-center-models"]["data"]["models.yaml"]
    )["models"]
    oc_models = yaml.safe_load(
        docs["ConfigMap/orchestration-center-models"]["data"]["models.yaml"]
    )["models"]
    assert set(rc_models) == {"chat"}
    assert set(oc_models) == {"chat"}

    explicit_chat = {
        "registry": {
            "llm": {
                "chat": {
                    "model": "chat-only",
                    "url": "https://llm.example/v1/chat",
                },
                "embed": {"model": "", "url": ""},
                "rerank": {"model": "", "url": ""},
            }
        },
        "orchestration": {
            "llm": {
                "chat": {
                    "model": "chat-only",
                    "url": "https://llm.example/v1/chat",
                },
                "embed": {"model": "", "url": ""},
                "rerank": {"model": "", "url": ""},
            }
        },
    }
    explicit = render(chart, explicit_chat, tmp_path)
    rc_explicit = yaml.safe_load(
        explicit["ConfigMap/registry-center-models"]["data"]["models.yaml"]
    )["models"]
    oc_explicit = yaml.safe_load(
        explicit["ConfigMap/orchestration-center-models"]["data"]["models.yaml"]
    )["models"]
    assert set(rc_explicit) == {"chat"}
    assert set(oc_explicit) == {"chat"}
    assert rc_explicit["chat"]["model"] == "chat-only"
    assert oc_explicit["chat"]["model"] == "chat-only"


@pytest.mark.parametrize("chart", ["online", "offline"])
def test_models_configmap_override_hides_default_and_wires_volumes(chart, tmp_path):
    docs = render(
        chart,
        {
            "registry": {"modelsConfigMap": "external-rc-models"},
            "orchestration": {"modelsConfigMap": "external-oc-models"},
        },
        tmp_path,
    )
    assert "ConfigMap/registry-center-models" not in docs
    assert "ConfigMap/orchestration-center-models" not in docs
    for component, expected in (
        ("registry-center", "external-rc-models"),
        ("orchestration-center", "external-oc-models"),
    ):
        spec = docs[f"Deployment/{component}"]["spec"]["template"]["spec"]
        container = spec["containers"][0]
        mount = next(
            m
            for m in container["volumeMounts"]
            if m["mountPath"].endswith("/etc/config/models.yaml")
        )
        volume = next(v for v in spec["volumes"] if v["name"] == mount["name"])
        assert volume["configMap"]["name"] == expected


@pytest.mark.parametrize("chart", ["online", "offline"])
def test_llm_revision_checksum_accepts_numeric_string(chart, tmp_path):
    baseline = render(chart, None, tmp_path)
    revised = render(
        chart,
        {
            "registry": {"llmRevision": "123456"},
            "orchestration": {"llmRevision": "123456"},
        },
        tmp_path,
    )
    for component in ("registry-center", "orchestration-center"):
        before = baseline[f"Deployment/{component}"]["spec"]["template"]["metadata"][
            "annotations"
        ]
        after = revised[f"Deployment/{component}"]["spec"]["template"]["metadata"][
            "annotations"
        ]
        assert "checksum/llm" in before
        assert "checksum/llm" in after
        assert before["checksum/llm"] != after["checksum/llm"]

    numeric = render(
        chart,
        {
            "registry": {"llmRevision": 123456},
            "orchestration": {"llmRevision": 123456},
        },
        tmp_path,
    )
    for component in ("registry-center", "orchestration-center"):
        annotations = numeric[f"Deployment/{component}"]["spec"]["template"]["metadata"][
            "annotations"
        ]
        assert annotations["checksum/llm"]


def test_offline_legacy_llm_env_vars_are_removed(tmp_path):
    docs = render(
        "offline",
        {
            "registry": {
                "llm": {
                    "chat": {"model": "rc-chat", "url": "https://llm.example/v1/chat"},
                    "embed": {"model": "rc-embed", "url": "https://llm.example/v1/embed"},
                    "rerank": {"model": "rc-rerank", "url": "https://llm.example/v1/rerank"},
                }
            },
            "orchestration": {
                "llm": {
                    "chat": {"model": "oc-chat", "url": "https://llm.example/v1/chat"},
                    "embed": {"model": "oc-embed", "url": "https://llm.example/v1/embed"},
                    "rerank": {"model": "oc-rerank", "url": "https://llm.example/v1/rerank"},
                }
            },
        },
        tmp_path,
    )
    legacy = {
        "LLM_CHAT_MODEL",
        "LLM_CHAT_URL",
        "LLM_EMBED_MODEL",
        "LLM_EMBED_URL",
        "LLM_RERANK_MODEL",
        "LLM_RERANK_URL",
    }
    for configmap in ("registry-center-config", "orchestration-center-config"):
        data = docs[f"ConfigMap/{configmap}"]["data"]
        assert not (legacy & set(data))


@pytest.mark.parametrize("chart", ["online", "offline"])
def test_a2at_configmap_and_secret_env_are_wired(chart, tmp_path):
    docs = render(
        chart,
        {
            "orchestration": {
                "a2atLlm": {
                    "provider": "openai",
                    "model": "a2at-model",
                    "baseUrl": "https://a2at.example/v1",
                    "existingSecret": "oc-llm-keys",
                    "existingSecretKey": "orchestration-a2at-api-key",
                }
            }
        },
        tmp_path,
    )
    config = docs["ConfigMap/orchestration-center-config"]["data"]
    assert config["A2AT_LLM_PROVIDER"] == "openai"
    assert config["A2AT_LLM_MODEL"] == "a2at-model"
    assert config["A2AT_LLM_BASE_URL"] == "https://a2at.example/v1"
    env = {
        e["name"]: e
        for e in docs["Deployment/orchestration-center"]["spec"]["template"]["spec"][
            "containers"
        ][0]["env"]
    }
    assert env["A2AT_LLM_API_KEY"]["valueFrom"]["secretKeyRef"] == {
        "name": "oc-llm-keys",
        "key": "orchestration-a2at-api-key",
    }
    default = render(chart, None, tmp_path)
    default_config = default["ConfigMap/orchestration-center-config"]["data"]
    for key in ("A2AT_LLM_PROVIDER", "A2AT_LLM_MODEL", "A2AT_LLM_BASE_URL"):
        assert key not in default_config
    default_env = {
        e["name"]
        for e in default["Deployment/orchestration-center"]["spec"]["template"]["spec"][
            "containers"
        ][0]["env"]
    }
    assert "A2AT_LLM_API_KEY" not in default_env


@pytest.mark.parametrize("chart", ["online", "offline"])
def test_external_models_configmap_injects_secret_env_without_inline_model(
    chart, tmp_path
):
    docs = render(
        chart,
        {
            "orchestration": {
                "modelsConfigMap": "external-oc-models",
                "llm": {
                    "embed": {
                        "model": "",
                        "url": "",
                        "existingSecret": "oc-llm-keys",
                        "existingSecretKey": "orchestration-llm-embed-api-key",
                    }
                },
            }
        },
        tmp_path,
    )
    env = {
        e["name"]: e
        for e in docs["Deployment/orchestration-center"]["spec"]["template"]["spec"][
            "containers"
        ][0]["env"]
    }
    assert env["LLM_EMBED_API_KEY"]["valueFrom"]["secretKeyRef"] == {
        "name": "oc-llm-keys",
        "key": "orchestration-llm-embed-api-key",
    }


@pytest.mark.parametrize("chart", ["online", "offline"])
def test_models_yaml_quotes_special_characters(chart, tmp_path):
    model = "m:1 #x"
    url = "https://llm.example/v1?q=a=1&b=2#frag"
    docs = render(
        chart,
        {
            "registry": {
                "llm": {
                    "chat": {
                        "provider": "openai",
                        "model": model,
                        "url": url,
                    }
                }
            },
            "orchestration": {
                "llm": {
                    "chat": {
                        "provider": "openai",
                        "model": model,
                        "url": url,
                    }
                }
            },
        },
        tmp_path,
    )
    for component in ("registry-center", "orchestration-center"):
        raw = docs[f"ConfigMap/{component}-models"]["data"]["models.yaml"]
        models = yaml.safe_load(raw)["models"]
        chat = models["chat"]
        assert chat["provider"] == "openai"
        assert chat["model"] == model
        assert chat["url"] == url
        assert 'provider: "openai"' in raw
        assert f'model: "{model}"' in raw
        assert f'url: "{url}"' in raw


@pytest.mark.parametrize("chart", ["online", "offline"])
def test_a2at_existing_secret_requires_existing_secret_key(chart, tmp_path):
    result = _run_helm(
        chart,
        {
            "orchestration": {
                "a2atLlm": {
                    "existingSecret": "oc-llm-keys",
                    "existingSecretKey": "",
                }
            }
        },
        tmp_path,
    )
    assert result.returncode != 0
    assert (
        "orchestration.a2atLlm.existingSecretKey is required when existingSecret is set"
        in result.stdout + result.stderr
    )


@pytest.mark.parametrize("chart", ["online", "offline"])
@pytest.mark.parametrize("component", ["registry", "orchestration"])
@pytest.mark.parametrize("capability", ["chat", "embed", "rerank"])
@pytest.mark.parametrize(
    "key_override",
    [pytest.param("empty", id="empty"), pytest.param(None, id="missing")],
)
def test_capability_existing_secret_requires_existing_secret_key(
    chart, component, capability, key_override, tmp_path
):
    result = _run_helm(
        chart,
        {
            component: {
                "llm": {
                    capability: {
                        "existingSecret": f"{component}-llm-keys",
                        "existingSecretKey": (
                            "" if key_override == "empty" else key_override
                        ),
                    }
                }
            }
        },
        tmp_path,
    )
    assert result.returncode != 0
    assert (
        f"{component}.llm.{capability}.existingSecretKey is required when existingSecret is set"
        in result.stdout + result.stderr
    )


@pytest.mark.parametrize("chart", ["online", "offline"])
@pytest.mark.parametrize("component", ["registry", "orchestration"])
def test_disabled_component_skips_capability_secret_key_validation(
    chart, component, tmp_path
):
    overrides = {
        component: {
            "enabled": False,
            "llm": {
                "chat": {
                    "existingSecret": f"{component}-llm-keys",
                    "existingSecretKey": "",
                }
            },
        }
    }
    if component == "orchestration":
        overrides["frontend"] = {"enabled": False}
    result = _run_helm(chart, overrides, tmp_path)
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize("chart", ["online", "offline"])
def test_registry_configmap_sets_llm_config_file(chart, tmp_path):
    docs = render(chart, None, tmp_path)
    assert (
        docs["ConfigMap/registry-center-config"]["data"]["LLM_CONFIG_FILE"]
        == "/opt/registry-center/etc/config/models.yaml"
    )
