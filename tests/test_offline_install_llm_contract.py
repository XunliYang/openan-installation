# Copyright (c) 2026 Huawei Technologies Co., Ltd.
# All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Offline installer full LLM capability and shared contract integration tests."""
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
OFFLINE = ROOT / "containerized/offline-install"
INSTALL = OFFLINE / "scripts/install.sh"
COMMON = OFFLINE / "scripts/lib/common.sh"
CHECK_ENV = OFFLINE / "scripts/check-env.sh"
BUILD = OFFLINE / "build/build-offline.sh"
CONFIG_EXAMPLE = OFFLINE / "config.env.example"
CONTRACT_PATH = ROOT / "containerized/common/llm_contract.py"
CHART = OFFLINE / "chart"
HELM = os.environ.get("HELM_BIN") or shutil.which("helm")

NEW_LLM_KEYS = (
    "REGISTRY_EMBED_MODEL", "REGISTRY_EMBED_URL", "REGISTRY_EMBED_APIKEY",
    "REGISTRY_RERANK_MODEL", "REGISTRY_RERANK_URL", "REGISTRY_RERANK_APIKEY",
    "ORCH_EMBED_MODEL", "ORCH_EMBED_URL", "ORCH_EMBED_APIKEY",
    "ORCH_RERANK_MODEL", "ORCH_RERANK_URL", "ORCH_RERANK_APIKEY",
    "ORCH_A2AT_MODEL", "ORCH_A2AT_BASE_URL", "ORCH_A2AT_APIKEY",
    "LLM_MODE",
)
ALL_LLM_KEYS = (
    "REGISTRY_CHAT_MODEL", "REGISTRY_CHAT_URL", "REGISTRY_CHAT_APIKEY",
    "ORCH_CHAT_MODEL", "ORCH_CHAT_URL", "ORCH_CHAT_APIKEY",
) + NEW_LLM_KEYS

BASE_VALUES_YAML = """\
namespace: openan
database:
  type: postgresql
  existingSecret: openan-db-credentials
  storage:
    size: 20Gi
    createStorageClass: true
    storageClassName: openan-local
    createPV: true
    useHostPath: true
    hostPath: "/data/openan-postgres"
    nodeName: node1
  backends:
    postgresql:
      image: "127.0.0.1:30500/library/postgres:15-alpine"
https:
  enabled: true
  verifyClient: false
registry:
  enabled: true
  replicas: 2
  signatureValidationEnabled: false
  image:
    repository: 127.0.0.1:30500/project-openan/registry-center
    tag: v1.0.0
    pullPolicy: IfNotPresent
  tls:
    mode: secret
    existingSecret: "openan-rc-tls"
  ingressClientSecret: "openan-ingress-client"
orchestration:
  enabled: true
  replicas: 1
  image:
    repository: 127.0.0.1:30500/project-openan/orchestration-center
    tag: v1.0.0
    pullPolicy: IfNotPresent
  admin:
    existingSecret: openan-admin
  tls:
    mode: secret
    existingSecret: "openan-oc-tls"
  ingressClientSecret: "openan-ingress-client"
  clientVerifyServer: true
  registryClientSecret: "openan-registry-client"
  persistence:
    storageClassName: openan-oc-runtime
    createPV: true
    useHostPath: true
    hostPath: "/data/openan-orchestration-runtime"
    nodeName: node1
frontend:
  enabled: true
  type: portal
  replicas: 2
  image:
    repository: 127.0.0.1:30500/project-openan/openan-portal
    tag: v1.0.0
    pullPolicy: IfNotPresent
  backendTlsSecret: "openan-ingress-client"
ingress:
  enabled: true
  className: nginx
  host: ""
  backendVerifyServer: true
"""

FULL_ENV = {
    "REGISTRY_CHAT_MODEL": "rc-chat",
    "REGISTRY_CHAT_URL": "https://llm.example/v1/chat/completions?x=1&y=2#frag",
    "REGISTRY_CHAT_APIKEY": "rc-chat-secret",
    "REGISTRY_EMBED_MODEL": "rc-embed",
    "REGISTRY_EMBED_URL": "https://llm.example/v1/embeddings",
    "REGISTRY_EMBED_APIKEY": "rc-embed-secret",
    "REGISTRY_RERANK_MODEL": "rc-rerank",
    "REGISTRY_RERANK_URL": "https://llm.example/v1/rerank",
    "REGISTRY_RERANK_APIKEY": "rc-rerank-secret",
    "ORCH_CHAT_MODEL": "oc-chat:1 #special",
    "ORCH_CHAT_URL": "https://llm.example/v1/chat/completions",
    "ORCH_CHAT_APIKEY": "oc-chat-secret",
    "ORCH_EMBED_MODEL": "oc-embed",
    "ORCH_EMBED_URL": "https://llm.example/v1/embeddings",
    "ORCH_EMBED_APIKEY": "oc-embed-secret",
    "ORCH_RERANK_MODEL": "oc-rerank",
    "ORCH_RERANK_URL": "https://llm.example/v1/rerank",
    "ORCH_RERANK_APIKEY": "oc-rerank-secret",
    "ORCH_A2AT_MODEL": "a2at-model",
    "ORCH_A2AT_BASE_URL": "https://a2at.example/v1",
    "ORCH_A2AT_APIKEY": "a2at-secret",
}


def contract_module():
    import importlib.util
    spec = importlib.util.spec_from_file_location("offline_contract_test", CONTRACT_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def helper_module():
    import importlib.util
    path = OFFLINE / "scripts/lib/llm_install.py"
    spec = importlib.util.spec_from_file_location("offline_llm_install_test", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.set_contract(contract_module())
    return module


def bash_binary():
    bash = os.environ.get("BASH_BIN") or shutil.which("bash")
    if os.name == "nt":
        git_bash = Path("C:/Program Files/Git/bin/bash.exe")
        if git_bash.exists():
            bash = str(git_bash)
    if not bash:
        return None
    probe = subprocess.run([bash, "-c", "echo ok"], capture_output=True, text=True,
                           encoding="utf-8", timeout=15)
    if probe.returncode != 0 or "ok" not in probe.stdout:
        return None
    return bash


def bash_path(bash, path):
    result = subprocess.run(
        [bash, "-c", 'cygpath -u "$1"', "_", str(path)],
        capture_output=True, text=True, encoding="utf-8", timeout=15,
    )
    value = result.stdout.strip()
    return value if result.returncode == 0 and value else str(path).replace("\\", "/")


def test_offline_bundle_copies_shared_module():
    text = BUILD.read_text(encoding="utf-8")
    assert "containerized/common/llm_contract.py" in text
    assert "$BUNDLE/scripts/lib/llm_contract.py" in text
    assert 'mkdir -p "$BUNDLE/scripts/lib"' in text
    check = CHECK_ENV.read_text(encoding="utf-8")
    assert "scripts/lib/llm_contract.py" in check
    assert "missing from the bundle" in check
    install = INSTALL.read_text(encoding="utf-8")
    assert "lib/llm_contract.py" in install
    assert "containerized/common/llm_contract.py" in install


def test_offline_config_exposes_full_llm_capabilities_and_mode():
    example = CONFIG_EXAMPLE.read_text(encoding="utf-8")
    install = INSTALL.read_text(encoding="utf-8")
    common = COMMON.read_text(encoding="utf-8")
    for key in ALL_LLM_KEYS:
        assert key in example, key
        assert key in install, key
        assert key in common, key
    for mode in ("configure", "keep", "clear"):
        assert mode in example
    assert "validate_llm_mode" in common
    assert "validate_config_permissions" in install
    assert "chmod 600" in common


def test_offline_install_exports_bundled_kubectl_bin_before_shared_calls():
    text = INSTALL.read_text(encoding="utf-8")
    assert 'export KUBECTL_BIN="$KUBECTL"' in text
    export_index = text.index('export KUBECTL_BIN="$KUBECTL"')
    resolution_index = text.index("KUBECTL=\"$(resolve_tool kubectl)\"")
    helper_index = text.index('python3 "$LLM_INSTALL"')
    retire_index = text.index('python3 "$LLM_CONTRACT" retire')
    assert resolution_index < export_index < helper_index < retire_index
    assert helper_module().get_contract().KUBECTL_BIN_ENV == "KUBECTL_BIN"


def test_check_env_validates_api_key_config_permissions_before_loading():
    check = CHECK_ENV.read_text(encoding="utf-8")
    install = INSTALL.read_text(encoding="utf-8")
    validate_call = 'validate_config_permissions "$CONFIG_FILE" || exit 2'
    assert validate_call in check
    assert check.index(validate_call) < check.index('load_config "$CONFIG_FILE"')
    assert validate_call in install
    assert install.index(validate_call) < install.index('load_config "$CONFIG_FILE"')
    common = COMMON.read_text(encoding="utf-8")
    assert "config_file_has_api_keys" in common
    assert "chmod 600" in common


def test_config_secret_detection_handles_syntax_variants_and_passwords(tmp_path):
    bash = bash_binary()
    if not bash:
        pytest.skip("bash unavailable")
    common_path = bash_path(bash, COMMON)
    cases = [
        ('  DB_PASSWORD="x"\n', "HAS"),
        ("export   OC_ADMIN_PASSWORD='x'\n", "HAS"),
        ("\texport\tREGISTRY_CHAT_APIKEY=secret\n", "HAS"),
        ("export  export-like-value\n", "NONE"),
        ('  export ORCH_A2AT_APIKEY=""\n', "NONE"),
        ('DB_PASSWORD=""\n', "NONE"),
        ("  # OC_ADMIN_PASSWORD=\"x\"\n", "NONE"),
        ('export REGISTRY_EMBED_APIKEY="x"\n', "HAS"),
        ('  REGISTRY_CHAT_APIKEY="x"\n', "HAS"),
        ("export\tORCH_RERANK_APIKEY = 'x'\n", "HAS"),
        ('readonly DB_PASSWORD="x"\n', "HAS"),
        ("declare -r REGISTRY_CHAT_APIKEY='secret'\n", "HAS"),
        ("typeset -x ORCH_A2AT_APIKEY=secret\n", "HAS"),
        ("OTHER=1 DB_PASSWORD='x'\n", "HAS"),
        ('OTHER=1 DB_PASSWORD=""\n', "NONE"),
        ("declare -a DB_PASSWORD\n", "NONE"),
    ]
    script = (
        "set -euo pipefail\n"
        ". \"$COMMON_SH\"\n"
        "if config_file_has_api_keys \"$CFG\"; then echo HAS; else echo NONE; fi\n"
    )
    for index, (content, expected) in enumerate(cases):
        cfg = tmp_path / f"config-{index}.env"
        cfg.write_text(content, encoding="utf-8")
        env = dict(os.environ, COMMON_SH=common_path, CFG=bash_path(bash, cfg))
        result = subprocess.run([bash, "-c", script], capture_output=True, text=True,
                                encoding="utf-8", timeout=30, env=env)
        assert result.returncode == 0, result.stderr
        assert result.stdout.strip() == expected, (content, result.stdout, result.stderr)
    # Password-bearing configs must be refused with 0644 and never print values.
    cfg = tmp_path / "config-secret.env"
    cfg.write_text('  export  DB_PASSWORD="super-db-secret"\n', encoding="utf-8")
    os.chmod(cfg, 0o644)
    script = (
        "set -euo pipefail\n"
        ". \"$COMMON_SH\"\n"
        "validate_config_permissions \"$CFG\"\n"
    )
    env = dict(os.environ, COMMON_SH=common_path, CFG=bash_path(bash, cfg))
    result = subprocess.run([bash, "-c", script], capture_output=True, text=True,
                            encoding="utf-8", timeout=30, env=env)
    assert result.returncode != 0
    assert "chmod 600" in result.stderr
    assert "super-db-secret" not in result.stderr
    assert "super-db-secret" not in result.stdout


def test_save_config_escapes_secret_values_and_llm_mode(tmp_path):
    bash = bash_binary()
    if not bash:
        pytest.skip("bash unavailable")
    output_path = tmp_path / "config.env"
    script = (
        "set -euo pipefail\n"
        ". \"$COMMON_SH\"\n"
        "DB_PASSWORD='p\"a$s`b\\c'\n"
        "OC_ADMIN_PASSWORD='q$r`\"s\\t'\n"
        "REGISTRY_CHAT_APIKEY='k\"1$2`3\\4'\n"
        "ORCH_A2AT_APIKEY='z$`\\\\\"x'\n"
        "LLM_MODE='configure'\n"
        "save_config \"$OUT\" >/dev/null\n"
        ". \"$OUT\"\n"
        "printf '%s\\n' \"$DB_PASSWORD\" \"$OC_ADMIN_PASSWORD\" "
        "\"$REGISTRY_CHAT_APIKEY\" \"$ORCH_A2AT_APIKEY\" \"$LLM_MODE\"\n"
    )
    env = dict(os.environ, COMMON_SH=bash_path(bash, COMMON),
               OUT=bash_path(bash, output_path))
    result = subprocess.run([bash, "-c", script], capture_output=True, text=True,
                            encoding="utf-8", timeout=30, env=env)
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == [
        'p"a$s`b\\c',
        'q$r`"s\\t',
        'k"1$2`3\\4',
        'z$`\\\\"x',
        "configure",
    ]
    text = output_path.read_text(encoding="utf-8")
    assert "REGISTRY_CHAT_APIKEY=" in text
    assert "LLM_MODE=\"configure\"" in text


def test_check_env_validates_llm_mode_and_probes_new_endpoints():
    check = CHECK_ENV.read_text(encoding="utf-8")
    assert 'section "LLM configuration"' in check
    assert "LLM_MODE must be configure, keep, or clear" in check
    for var in ("REGISTRY_EMBED_URL", "REGISTRY_RERANK_URL",
                "ORCH_CHAT_URL", "ORCH_EMBED_URL", "ORCH_RERANK_URL",
                "ORCH_A2AT_BASE_URL"):
        assert var in check


def test_check_env_reports_invalid_llm_mode_with_soft(tmp_path):
    bash = bash_binary()
    if not bash:
        pytest.skip("bash unavailable")
    config = tmp_path / "config.env"
    config.write_text('LLM_MODE="bogus"\n', encoding="utf-8")
    os.chmod(config, 0o644)
    result = subprocess.run(
        [bash, str(CHECK_ENV), "--config", bash_path(bash, config), "--soft"],
        capture_output=True, text=True, encoding="utf-8", timeout=60,
    )
    assert result.returncode == 0
    assert "LLM_MODE must be configure, keep, or clear" in (result.stdout + result.stderr)
    assert "(got: bogus)" in (result.stdout + result.stderr)


def test_check_env_refuses_too_open_api_key_config(tmp_path):
    bash = os.environ.get("BASH_BIN") or shutil.which("bash")
    if os.name == "nt":
        git_bash = Path("C:/Program Files/Git/bin/bash.exe")
        if git_bash.exists():
            bash = str(git_bash)
    if not bash:
        pytest.skip("bash unavailable")
    probe = subprocess.run([bash, "-c", "echo ok"], capture_output=True, text=True,
                           encoding="utf-8", timeout=15)
    if probe.returncode != 0 or "ok" not in probe.stdout:
        pytest.skip("bash unusable")

    def run_check(config):
        result = subprocess.run(
            [bash, str(CHECK_ENV), "--config", str(config), "--soft"],
            capture_output=True, text=True, encoding="utf-8", timeout=60,
        )
        return result

    config = tmp_path / "config.env"
    config.write_text('REGISTRY_CHAT_APIKEY="secret-value"\n', encoding="utf-8")
    os.chmod(config, 0o644)
    result = run_check(config)
    assert result.returncode != 0
    assert "chmod 600" in result.stderr
    assert "secret-value" not in result.stderr
    assert "secret-value" not in result.stdout
    if os.name == "nt":
        return
    os.chmod(config, 0o600)
    result = run_check(config)
    assert result.returncode == 0, result.stderr
    assert "chmod 600" not in result.stderr


def test_offline_install_uses_shared_contract_and_retire():
    text = INSTALL.read_text(encoding="utf-8")
    for name in (
        "plan_components", "placeholder_plan_components", "serialize_values",
        "validate_helm_render", "preflight_chart_configmap",
        "preflight_secret_absent_or_owned", "create_owned_secret", "retire",
        "--installer offline",
    ):
        assert name in text, name
    assert "helm get values openan" in text
    assert "--previous-stdin" in text
    assert "llm_contract.py" in text
    retire_index = text.index('python3 "$LLM_CONTRACT" retire')
    retire_block = text[retire_index:retire_index + 260]
    assert "--values \"$VALUES\" --installer offline" in retire_block


def test_offline_install_scopes_secret_env_to_helper_invocations():
    text = INSTALL.read_text(encoding="utf-8")
    for line in text.splitlines():
        if line.lstrip().startswith("export "):
            assert "APIKEY" not in line, line
            assert "PASSWORD" not in line, line
    assert "run_llm_helper()" in text
    assert 'REGISTRY_CHAT_APIKEY="${REGISTRY_CHAT_APIKEY:-}"' in text
    assert 'ORCH_A2AT_APIKEY="${ORCH_A2AT_APIKEY:-}"' in text
    assert '| run_llm_helper "${GATE_ARGS[@]}"' in text
    assert 'run_llm_helper create-secrets' in text
    assert 'python3 "$LLM_INSTALL" "${GATE_ARGS[@]}"' not in text
    assert 'python3 "$LLM_INSTALL" create-secrets' not in text
    assert "unexport_llm_secret_env" in text
    common = COMMON.read_text(encoding="utf-8")
    assert "unexport_llm_secret_env()" in common
    assert "declare -g +x REGISTRY_CHAT_APIKEY" in common


def test_uninstall_uses_unified_ownership_and_revisioned_cleanup():
    text = (OFFLINE / "scripts/uninstall.sh").read_text(encoding="utf-8")
    assert "openan-offline-installer" not in text
    assert "openan-llm-keys" not in text
    assert "app.kubernetes.io/managed-by=openan-installer" in text
    assert "openan.kubernetes.io/installer" in text
    assert '"offline"' in text
    assert "cleanup" in text
    assert "--installer offline" in text
    assert "openan-(rc|oc)-llm-keys-rev-[0-9a-f]{16}" in text
    assert 'export KUBECTL_BIN="$KUBECTL"' in text


def test_offline_install_removes_legacy_llm_env_and_old_secret_paths():
    text = INSTALL.read_text(encoding="utf-8")
    assert "LLM_CHAT_MODEL" not in text
    assert "LLM_EMBED_MODEL" not in text
    assert "LLM_RERANK_MODEL" not in text
    assert "openan-llm-keys" not in text
    assert "openan-offline-installer" not in text
    assert "existingSecret: \"${REGISTRY_CHAT_MODEL}\"" not in text
    assert "existingSecret: \"${ORCH_CHAT_MODEL}\"" not in text
    # Legacy model/url echo blocks must not survive.
    assert 'echo "      model: \\"${REGISTRY_CHAT_MODEL}\\""' not in text
    assert 'echo "      url: \\"${ORCH_CHAT_URL}\\""' not in text


def test_offline_new_secret_helpers_write_unified_ownership():
    text = INSTALL.read_text(encoding="utf-8")
    assert "create_secret_from_pairs()" in text
    assert "create_secret_from_files()" in text
    assert '"app.kubernetes.io/managed-by": "openan-installer"' in text
    assert '"openan.kubernetes.io/installer": "offline"' in text
    assert '--from-file' not in text
    assert 'create secret generic "$name"' not in text
    assert 'create secret tls' not in text


def test_offline_interactive_llm_prompts_and_modes():
    text = INSTALL.read_text(encoding="utf-8")
    assert "LLM configuration (Configure / Keep / Clear)" in text
    assert "prompt_llm_optional" in text
    for label in (
        "Registry Center embed", "Registry Center rerank",
        "Orchestration Center embed", "Orchestration Center rerank",
        "Orchestration Center A2AT",
    ):
        assert label in text
    assert "empty = skip" in text
    assert "LLM_MODE=keep" in text or "Keeping the existing release" in text


def test_resolve_mode_omission_compatibility():
    h = helper_module()
    assert h.resolve_mode("", False, {}) == "clear"
    assert h.resolve_mode("", False, {"REGISTRY_CHAT_MODEL": "m"}) == "configure"
    assert h.resolve_mode("", True, {}) == "keep"
    assert h.resolve_mode("", True, {"ORCH_A2AT_MODEL": "a2at"}) == "configure"
    assert h.resolve_mode("clear", False, {}) == "clear"
    assert h.resolve_mode("keep", True, {}) == "keep"
    with pytest.raises(ValueError, match="existing Helm release"):
        h.resolve_mode("keep", False, {})
    with pytest.raises(ValueError, match="configure\\|keep\\|clear"):
        h.resolve_mode("bogus", False, {})


def test_prepare_values_configure_full_capabilities_and_revisioned_secrets():
    h = helper_module()
    text, state = h.prepare_values(BASE_VALUES_YAML, "configure", None, env=FULL_ENV)
    values = json.loads(text)
    assert "rc-chat-secret" not in text
    assert "a2at-secret" not in text
    rc = values["registry"]
    oc = values["orchestration"]
    assert re.fullmatch(r"rev-[0-9a-f]{16}", rc["llmRevision"])
    assert re.fullmatch(r"rev-[0-9a-f]{16}", oc["llmRevision"])
    assert rc["llm"]["chat"]["model"] == "rc-chat"
    assert rc["llm"]["chat"]["url"].endswith("#frag")
    assert rc["llm"]["embed"]["model"] == "rc-embed"
    assert rc["llm"]["rerank"]["model"] == "rc-rerank"
    assert rc["llm"]["chat"]["existingSecret"].startswith("openan-rc-llm-keys-rev-")
    assert oc["llm"]["chat"]["model"] == "oc-chat:1 #special"
    assert oc["llm"]["embed"]["existingSecret"].startswith("openan-oc-llm-keys-rev-")
    assert oc["a2atLlm"] == {
        "provider": "openai",
        "model": "a2at-model",
        "baseUrl": "https://a2at.example/v1",
        "existingSecret": oc["llm"]["chat"]["existingSecret"],
        "existingSecretKey": "orchestration-a2at-api-key",
    }
    assert not values["registry"].get("modelsConfigMap")
    assert not values["orchestration"].get("modelsConfigMap")
    assert set(state["component_secrets"]) == {"registry", "orchestration"}
    assert state["component_secrets"]["registry"]["name"].startswith("openan-rc-llm-keys-rev-")
    assert state["component_secrets"]["orchestration"]["keys"] == {
        "orchestration-llm-chat-api-key": "ORCH_CHAT_APIKEY",
        "orchestration-llm-embed-api-key": "ORCH_EMBED_APIKEY",
        "orchestration-llm-rerank-api-key": "ORCH_RERANK_APIKEY",
        "orchestration-a2at-api-key": "ORCH_A2AT_APIKEY",
    }
    # Non-LLM values survive intact.
    assert values["database"]["existingSecret"] == "openan-db-credentials"
    assert values["registry"]["tls"]["existingSecret"] == "openan-rc-tls"


def test_prepare_values_creates_component_secret_only_when_configured():
    h = helper_module()
    env = {
        "REGISTRY_CHAT_MODEL": "rc-chat",
        "REGISTRY_CHAT_URL": "https://llm.example/v1/chat",
        "REGISTRY_CHAT_APIKEY": "rc-secret",
    }
    text, state = h.prepare_values(BASE_VALUES_YAML, "configure", None, env=env)
    values = json.loads(text)
    assert set(state["component_secrets"]) == {"registry"}
    assert values["registry"]["llm"]["embed"]["model"] == ""
    assert values["orchestration"]["llm"]["chat"]["model"] == ""
    assert values["orchestration"]["a2atLlm"]["existingSecret"] == ""
    assert "openan-oc-llm-keys" not in text


def test_prepare_values_clear_uses_placeholder_without_secret_refs():
    h = helper_module()
    text, state = h.prepare_values(BASE_VALUES_YAML, "clear", None, env=FULL_ENV)
    values = json.loads(text)
    assert state["component_secrets"] == {}
    for component in ("registry", "orchestration"):
        assert values[component]["llmRevision"] == ""
        assert values[component]["llm"]["chat"]["model"] == "your-chat-model"
        assert values[component]["llm"]["chat"]["existingSecret"] == ""
        assert values[component]["llm"]["embed"]["existingSecret"] == ""
        assert values[component]["llm"]["rerank"]["existingSecret"] == ""
    assert values["orchestration"]["a2atLlm"]["existingSecret"] == ""
    assert "-llm-keys-" not in text


def previous_llm_values(revision="rev-0000000000000001", registry_ref="", orchestration_ref=""):
    def llm(secret, component):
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
        "registry": {"llm": llm(registry_ref, "registry"), "llmRevision": revision},
        "orchestration": {
            "llm": llm(orchestration_ref, "orchestration"),
            "llmRevision": revision,
            "a2atLlm": {
                "provider": "openai",
                "model": "a2at-model",
                "baseUrl": "https://a2at.example/v1",
                "existingSecret": orchestration_ref,
                "existingSecretKey": "orchestration-a2at-api-key",
            },
        },
        "database": {"password": "DB_SECRET_SHOULD_NOT_LEAK"},
    }


def test_prepare_values_keep_preserves_canonical_llm_and_rejects_inline_secrets():
    h = helper_module()
    previous = previous_llm_values(
        registry_ref="openan-rc-llm-keys-rev-0000000000000001",
        orchestration_ref="openan-oc-llm-keys-rev-0000000000000002",
    )
    text, state = h.prepare_values(BASE_VALUES_YAML, "keep", previous, env={})
    assert "DB_SECRET_SHOULD_NOT_LEAK" not in text
    values = json.loads(text)
    assert values["registry"]["llm"] == previous["registry"]["llm"]
    assert values["registry"]["llmRevision"] == "rev-0000000000000001"
    assert values["orchestration"]["a2atLlm"] == previous["orchestration"]["a2atLlm"]
    assert state["component_secrets"] == {}
    assert state["kept_secret_refs"] == [
        "openan-oc-llm-keys-rev-0000000000000002",
        "openan-rc-llm-keys-rev-0000000000000001",
    ]

    inline = copy.deepcopy(previous)
    inline["registry"]["llm"]["chat"]["apiKey"] = "INLINE_SECRET_VALUE"
    with pytest.raises(ValueError, match="unsupported fields") as excinfo:
        h.prepare_values(BASE_VALUES_YAML, "keep", inline, env={})
    assert "inline apiKey" in str(excinfo.value)
    assert "INLINE_SECRET_VALUE" not in str(excinfo.value)

    legacy = {
        "registry": {"llm": {"chat": {"model": "m", "url": "https://llm"}}},
        "orchestration": {},
    }
    with pytest.raises(ValueError, match="migrate-legacy"):
        h.prepare_values(BASE_VALUES_YAML, "keep", legacy, env={})


def test_offline_keep_strips_empty_inline_api_key_and_rejects_nonempty():
    h = helper_module()
    previous = previous_llm_values(
        registry_ref="openan-rc-llm-keys-rev-0000000000000001",
        orchestration_ref="openan-oc-llm-keys-rev-0000000000000002",
    )
    previous["registry"]["llm"]["chat"]["apiKey"] = ""
    previous["orchestration"]["a2atLlm"]["apiKey"] = "   "
    text, _ = h.prepare_values(BASE_VALUES_YAML, "keep", previous, env={})
    values = json.loads(text)
    assert "apiKey" not in values["registry"]["llm"]["chat"]
    assert "apiKey" not in values["orchestration"]["a2atLlm"]

    previous["orchestration"]["a2atLlm"]["apiKey"] = "INLINE_A2AT"
    with pytest.raises(ValueError, match="inline apiKey") as excinfo:
        h.prepare_values(BASE_VALUES_YAML, "keep", previous, env={})
    assert "INLINE_A2AT" not in str(excinfo.value)


@pytest.mark.parametrize(
    "mutate,match",
    [
        (lambda v: v["registry"]["llm"]["chat"].__setitem__("existingSecret", 7), "must be a string"),
        (lambda v: v["registry"].__setitem__("llmRevision", 7), "must be a string"),
        (lambda v: v["registry"].__setitem__("llmRevision", "legacy-rev"), "llmRevision"),
        (lambda v: v["registry"].__setitem__("llmRevision", ""), "empty llmRevision"),
        (lambda v: v["orchestration"]["a2atLlm"].__setitem__("apiKey", "INLINE"), "unsupported fields"),
    ],
)
def test_keep_rejects_invalid_previous_llm_values(mutate, match):
    h = helper_module()
    previous = previous_llm_values(registry_ref="openan-rc-llm-keys-rev-0000000000000001")
    mutate(previous)
    with pytest.raises(ValueError, match=match) as excinfo:
        h.sanitize_previous_values(previous)
    assert "INLINE" not in str(excinfo.value)


def test_keep_rejects_legacy_previous_values_with_migrate_guidance():
    h = helper_module()
    legacy = {
        "registry": {
            "llm": {"chat": {"model": "m", "url": "https://llm"}},
            "llmRevision": "legacy-revision",
        },
        "orchestration": {
            "llm": {"chat": {"model": "m", "url": "https://llm"}},
            "llmRevision": "legacy-revision",
        },
    }
    with pytest.raises(ValueError, match="migrate-legacy") as excinfo:
        h.sanitize_previous_values(legacy)
    message = str(excinfo.value)
    assert "configure" in message and "clear" in message


def test_sanitize_previous_values_cli_strips_non_llm_secrets():
    previous = previous_llm_values(
        registry_ref="openan-rc-llm-keys-rev-0000000000000001",
        orchestration_ref="openan-oc-llm-keys-rev-0000000000000002",
    )
    result = subprocess.run(
        [sys.executable, str(OFFLINE / "scripts/lib/llm_install.py"),
         "sanitize-previous-values"],
        input=json.dumps(previous), capture_output=True, text=True,
        encoding="utf-8", timeout=30,
    )
    assert result.returncode == 0, result.stderr
    assert "DB_SECRET_SHOULD_NOT_LEAK" not in result.stdout
    safe = json.loads(result.stdout)
    assert set(safe) == {"registry", "orchestration"}
    assert "apiKey" not in result.stdout


class FakeKube:
    def __init__(self):
        self.objects = {}
        self.operations = []
        self.fail_create = None

    def seed(self, kind, namespace, name, document):
        doc = copy.deepcopy(document)
        metadata = doc.setdefault("metadata", {})
        metadata.setdefault("name", name)
        metadata.setdefault("namespace", namespace)
        doc.setdefault("apiVersion", "v1")
        doc.setdefault("kind", "Secret" if kind == "secret" else "ConfigMap")
        self.objects[(kind.lower(), namespace, name)] = doc
        return doc

    def _result(self, args, code=0, stdout="", stderr=""):
        return subprocess.CompletedProcess(["kubectl", *args], code, stdout, stderr)

    def run(self, args, stdin=None):
        args = [str(arg) for arg in args]
        if args[0] == "get":
            kind = args[1]
            name = args[2]
            namespace = args[args.index("-n") + 1] if "-n" in args else "default"
            doc = self.objects.get((kind, namespace, name))
            if doc is None:
                if "--ignore-not-found" in args:
                    return self._result(args, 0, "", "")
                return self._result(args, 1, "", "not found")
            return self._result(args, 0, json.dumps(doc), "")
        if args[:2] == ["create", "-f"]:
            if self.fail_create:
                return self._result(args, 1, "secret=leaked", self.fail_create)
            doc = json.loads(stdin)
            metadata = doc["metadata"]
            key = (doc["kind"].lower(), metadata["namespace"], metadata["name"])
            if key in self.objects:
                return self._result(args, 1, "", "already exists")
            self.objects[key] = copy.deepcopy(doc)
            self.operations.append(("create", key[0], key[1], key[2]))
            return self._result(args, 0, json.dumps(doc), "")
        if args[0] in ("patch", "replace", "delete"):
            self.operations.append((args[0], args[1], args[2]))
            return self._result(args, 0, "", "")
        return self._result(args, 1, "", f"unsupported: {args}")


def use_fake_kube(monkeypatch, h):
    contract = h.get_contract()
    kube = FakeKube()
    monkeypatch.setattr(contract, "_kubectl_json", kube.run)
    return contract, kube


def seed_secret(contract, kube, namespace, name, installer="offline", labels=None, deprecated=False):
    metadata = contract.owner_metadata(installer) if installer else {"labels": labels or {}, "annotations": {}}
    if deprecated:
        metadata["annotations"][contract.LIFECYCLE_ANNOTATION] = contract.DEPRECATED
    return kube.seed("secret", namespace, name, {"metadata": metadata, "data": {}})


def test_preflight_configure_rejects_existing_new_revision_secret(monkeypatch):
    h = helper_module()
    contract, kube = use_fake_kube(monkeypatch, h)
    state = {
        "installer": "offline",
        "component_secrets": {
            "registry": {"name": "openan-rc-llm-keys-rev-0000000000000001", "keys": {}}
        },
        "kept_secret_refs": [],
    }
    kube.seed("secret", "openan", "openan-rc-llm-keys-rev-0000000000000001", {
        "metadata": {"labels": {"app": "operator"}, "annotations": {}},
        "data": {},
    })
    with pytest.raises(contract.OwnershipConflictError, match="already exists"):
        h.preflight_resources("openan", "openan", state, ordinary_secrets=())
    assert kube.operations == []


def test_preflight_ordinary_secret_requires_unified_offline_owner(monkeypatch):
    h = helper_module()
    contract, kube = use_fake_kube(monkeypatch, h)
    state = {"installer": "offline", "component_secrets": {}, "kept_secret_refs": []}
    # Missing ordinary secrets are allowed.
    h.preflight_resources("openan", "openan", state, ordinary_secrets=("openan-db-credentials",))
    # Unified current offline owner is reused.
    seed_secret(contract, kube, "openan", "openan-admin", installer="offline")
    h.preflight_resources("openan", "openan", state, ordinary_secrets=("openan-admin",))
    # Old/legacy label is a conflict with migrate guidance.
    kube.seed("secret", "openan", "openan-db-credentials", {
        "metadata": {"labels": {"openan-offline-installer": "true"}, "annotations": {}},
        "data": {},
    })
    with pytest.raises(contract.OwnershipConflictError, match="migrate-legacy"):
        h.preflight_resources("openan", "openan", state, ordinary_secrets=("openan-db-credentials",))
    # Foreign ownership label is also a conflict.
    kube.seed("secret", "openan", "openan-public-tls", {
        "metadata": {"labels": {"app": "foreign"}, "annotations": {}},
        "data": {},
    })
    with pytest.raises(contract.OwnershipConflictError, match="migrate-legacy"):
        h.preflight_resources("openan", "openan", state, ordinary_secrets=("openan-public-tls",))
    assert kube.operations == []


def test_preflight_chart_configmap_and_keep_refs(monkeypatch):
    h = helper_module()
    contract, kube = use_fake_kube(monkeypatch, h)
    state = {
        "installer": "offline",
        "component_secrets": {},
        "kept_secret_refs": ["openan-rc-llm-keys-rev-0000000000000001"],
    }
    with pytest.raises(ValueError, match="missing Secret"):
        h.preflight_resources("openan", "openan", state)
    seed_secret(contract, kube, "openan", "openan-rc-llm-keys-rev-0000000000000001")
    h.preflight_resources("openan", "openan", state)

    seed_secret(contract, kube, "openan", "openan-rc-llm-keys-rev-0000000000000002", deprecated=True)
    state["kept_secret_refs"] = ["openan-rc-llm-keys-rev-0000000000000002"]
    with pytest.raises(contract.OwnershipConflictError, match="deprecated"):
        h.preflight_resources("openan", "openan", state)

    state["kept_secret_refs"] = []
    kube.seed("configmap", "openan", "registry-center-models", {
        "metadata": {"labels": {"app": "operator"}, "annotations": {}},
        "data": {},
    })
    with pytest.raises(contract.OwnershipConflictError, match="migrate-legacy"):
        h.preflight_resources("openan", "openan", state)
    assert kube.operations == []


def test_create_secrets_creates_only_configured_revisioned_secrets_via_stdin(monkeypatch, tmp_path):
    h = helper_module()
    contract, kube = use_fake_kube(monkeypatch, h)
    state = {
        "mode": "configure",
        "installer": "offline",
        "release": "openan",
        "namespace": "openan",
        "component_secrets": {
            "registry": {
                "name": "openan-rc-llm-keys-rev-0000000000000001",
                "keys": {"registry-llm-chat-api-key": "REGISTRY_CHAT_APIKEY"},
            },
            "orchestration": {
                "name": "openan-oc-llm-keys-rev-0000000000000002",
                "keys": {
                    "orchestration-llm-chat-api-key": "ORCH_CHAT_APIKEY",
                    "orchestration-a2at-api-key": "ORCH_A2AT_APIKEY",
                },
            },
        },
        "kept_secret_refs": [],
    }
    state_path = tmp_path / "state.json"
    state_path.write_text(json.dumps(state), encoding="utf-8")
    h.create_llm_secrets(str(state_path), "openan", env={
        "REGISTRY_CHAT_APIKEY": "rc-secret",
        "ORCH_CHAT_APIKEY": "oc-secret",
        "ORCH_A2AT_APIKEY": "a2at-secret",
    })
    assert sorted(kube.operations) == sorted([
        ("create", "secret", "openan", "openan-rc-llm-keys-rev-0000000000000001"),
        ("create", "secret", "openan", "openan-oc-llm-keys-rev-0000000000000002"),
    ])
    assert all(op[0] == "create" for op in kube.operations)
    rc = kube.objects[("secret", "openan", "openan-rc-llm-keys-rev-0000000000000001")]
    assert rc["metadata"]["labels"] == {"app.kubernetes.io/managed-by": "openan-installer"}
    assert rc["metadata"]["annotations"] == {"openan.kubernetes.io/installer": "offline"}
    assert base64.b64decode(rc["data"]["registry-llm-chat-api-key"]) == b"rc-secret"
    oc = kube.objects[("secret", "openan", "openan-oc-llm-keys-rev-0000000000000002")]
    assert base64.b64decode(oc["data"]["orchestration-a2at-api-key"]) == b"a2at-secret"
    assert "rc-secret" not in state_path.read_text(encoding="utf-8")


def test_create_secrets_prevalidates_all_components_before_any_create(monkeypatch, tmp_path):
    h = helper_module()
    contract, kube = use_fake_kube(monkeypatch, h)
    state = {
        "mode": "configure", "installer": "offline", "namespace": "openan",
        "component_secrets": {
            "registry": {
                "name": "openan-rc-llm-keys-rev-0000000000000001",
                "keys": {"registry-llm-chat-api-key": "REGISTRY_CHAT_APIKEY"},
            },
            "orchestration": {
                "name": "openan-oc-llm-keys-rev-0000000000000002",
                "keys": {"orchestration-llm-chat-api-key": "ORCH_CHAT_APIKEY"},
            },
        },
        "kept_secret_refs": [],
    }
    state_path = tmp_path / "state.json"
    state_path.write_text(json.dumps(state), encoding="utf-8")
    with pytest.raises(ValueError, match="missing API key for orchestration"):
        h.create_llm_secrets(str(state_path), "openan", env={
            "REGISTRY_CHAT_APIKEY": "rc-secret",
        })
    assert kube.operations == []
    assert kube.objects == {}


def test_create_secrets_refuses_existing_secret_without_replace(monkeypatch, tmp_path):
    h = helper_module()
    contract, kube = use_fake_kube(monkeypatch, h)
    name = "openan-rc-llm-keys-rev-0000000000000001"
    kube.seed("secret", "openan", name, {"metadata": {"labels": {"app": "operator"}}, "data": {}})
    state = {
        "mode": "configure", "installer": "offline", "namespace": "openan",
        "component_secrets": {
            "registry": {"name": name, "keys": {"registry-llm-chat-api-key": "REGISTRY_CHAT_APIKEY"}}
        },
        "kept_secret_refs": [],
    }
    state_path = tmp_path / "state.json"
    state_path.write_text(json.dumps(state), encoding="utf-8")
    with pytest.raises(contract.OwnershipConflictError, match="refusing to overwrite"):
        h.create_llm_secrets(str(state_path), "openan", env={"REGISTRY_CHAT_APIKEY": "secret"})
    assert kube.operations == []


def test_frontend_nginx_configmap_preflight_only_for_workflow_designer(monkeypatch):
    h = helper_module()
    contract, kube = use_fake_kube(monkeypatch, h)
    _, portal_state = h.prepare_values(BASE_VALUES_YAML, "clear", None, env={})
    _, wd_state = h.prepare_values(
        BASE_VALUES_YAML.replace("  type: portal", "  type: workflow-designer"),
        "clear", None, env={},
    )
    assert portal_state["frontend_type"] == "portal"
    assert wd_state["frontend_type"] == "workflow-designer"
    assert "openan-frontend-nginx-config" not in h.chart_managed_configmaps(portal_state)
    assert "openan-frontend-nginx-config" in h.chart_managed_configmaps(wd_state)
    kube.seed("configmap", "openan", "openan-frontend-nginx-config", {
        "metadata": {"labels": {"app": "operator"}, "annotations": {}},
        "data": {},
    })
    h.preflight_resources("openan", "openan", portal_state)
    with pytest.raises(contract.OwnershipConflictError, match="migrate-legacy"):
        h.preflight_resources("openan", "openan", wd_state)
    assert kube.operations == []


def test_frontend_nginx_configmap_skipped_when_frontend_disabled(monkeypatch):
    h = helper_module()
    contract, kube = use_fake_kube(monkeypatch, h)
    base = BASE_VALUES_YAML.replace("frontend:\n  enabled: true",
                                    "frontend:\n  enabled: false")
    base = base.replace("  type: portal", "  type: workflow-designer")
    _, state = h.prepare_values(base, "clear", None, env={})
    assert state["frontend_enabled"] is False
    assert "openan-frontend-nginx-config" not in h.chart_managed_configmaps(state)
    kube.seed("configmap", "openan", "openan-frontend-nginx-config", {
        "metadata": {"labels": {"app": "operator"}, "annotations": {}},
        "data": {},
    })
    h.preflight_resources("openan", "openan", state)


def test_generate_values_runs_helm_gate_before_preflight_and_writes_via_serializer(
        monkeypatch, tmp_path):
    h = helper_module()
    contract, kube = use_fake_kube(monkeypatch, h)
    order = []
    monkeypatch.setattr(
        contract, "validate_helm_render",
        lambda *args, **kwargs: order.append("validate") or "",
    )
    original_preflight = h.preflight_resources
    monkeypatch.setattr(
        h, "preflight_resources",
        lambda *args, **kwargs: order.append("preflight") or original_preflight(*args, **kwargs),
    )
    base = tmp_path / "base.yaml"
    base.write_text(BASE_VALUES_YAML, encoding="utf-8")
    output = tmp_path / "values.yaml"
    state_path = tmp_path / "state.json"
    result = h.generate_values(
        str(base), str(output), str(state_path), "openan", str(CHART),
        mode="configure", existing_release=False, env=FULL_ENV,
    )
    assert order == ["validate", "preflight"]
    values = json.loads(output.read_text(encoding="utf-8"))
    assert result["mode"] == "configure"
    assert values["registry"]["llm"]["chat"]["existingSecret"]
    assert kube.operations == []  # generation/preflight never mutates


def test_generate_values_failure_writes_nothing_and_makes_no_mutations(monkeypatch, tmp_path):
    h = helper_module()
    contract, kube = use_fake_kube(monkeypatch, h)
    monkeypatch.setattr(
        contract, "validate_helm_render",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            contract.HelmRenderError("helm lint failed")
        ),
    )
    base = tmp_path / "base.yaml"
    base.write_text(BASE_VALUES_YAML, encoding="utf-8")
    output = tmp_path / "values.yaml"
    state_path = tmp_path / "state.json"
    with pytest.raises(contract.HelmRenderError, match="helm lint failed"):
        h.generate_values(
            str(base), str(output), str(state_path), "openan", str(CHART),
            mode="configure", env=FULL_ENV,
        )
    assert not output.exists() and not state_path.exists()
    assert kube.operations == []

    # Ownership preflight failure also writes nothing and mutates nothing.
    monkeypatch.setattr(contract, "validate_helm_render", lambda *args, **kwargs: "")
    kube.seed("secret", "openan", "openan-db-credentials", {
        "metadata": {"labels": {"openan-offline-installer": "true"}, "annotations": {}},
        "data": {},
    })
    with pytest.raises(contract.OwnershipConflictError, match="migrate-legacy"):
        h.generate_values(
            str(base), str(output), str(state_path), "openan", str(CHART),
            mode="configure", env=FULL_ENV,
            ordinary_secrets=("openan-db-credentials",),
        )
    assert not output.exists() and not state_path.exists()
    assert kube.operations == []


def _real_helm_template(chart, values_text, tmp_path):
    values_path = tmp_path / "values.json"
    values_path.write_text(values_text, encoding="utf-8")
    lint = subprocess.run(
        [HELM, "lint", str(chart), "--namespace", "openan", "--kube-version", "1.33.0",
         "-f", str(values_path)],
        capture_output=True, text=True, encoding="utf-8", timeout=60,
    )
    assert lint.returncode == 0, lint.stdout + lint.stderr
    rendered = subprocess.run(
        [HELM, "template", "openan", str(chart), "--namespace", "openan",
         "--kube-version", "1.33.0", "-f", str(values_path)],
        capture_output=True, text=True, encoding="utf-8", timeout=60,
    )
    assert rendered.returncode == 0, rendered.stderr
    return rendered.stdout


def test_representative_offline_values_pass_real_helm_render_and_show_full_capabilities(tmp_path):
    if not HELM:
        pytest.skip("Set HELM_BIN to run real Helm render validation")
    h = helper_module()
    values_text, state = h.prepare_values(BASE_VALUES_YAML, "configure", None, env=FULL_ENV)
    rendered = _real_helm_template(CHART, values_text, tmp_path)
    docs = {
        (doc["kind"], doc["metadata"]["name"]): doc
        for doc in yaml.safe_load_all(rendered) if isinstance(doc, dict)
    }
    rc_models = yaml.safe_load(
        docs[("ConfigMap", "registry-center-models")]["data"]["models.yaml"]
    )["models"]
    oc_models = yaml.safe_load(
        docs[("ConfigMap", "orchestration-center-models")]["data"]["models.yaml"]
    )["models"]
    assert set(rc_models) == {"chat", "embed", "rerank"}
    assert set(oc_models) == {"chat", "embed", "rerank"}
    assert rc_models["chat"]["model"] == "rc-chat"
    assert oc_models["embed"]["model"] == "oc-embed"
    oc_config = docs[("ConfigMap", "orchestration-center-config")]["data"]
    assert oc_config["A2AT_LLM_MODEL"] == "a2at-model"
    assert oc_config["A2AT_LLM_BASE_URL"] == "https://a2at.example/v1"
    for kind, name in docs:
        data = docs[(kind, name)].get("data") or {}
        if "LLM_CHAT_MODEL" in data:
            raise AssertionError("legacy LLM_CHAT_MODEL rendered")
    for component in ("registry", "orchestration"):
        rev = state["component_secrets"][component]["name"]
        assert rev in rendered

    clear_text, _ = h.prepare_values(BASE_VALUES_YAML, "clear", None, env={})
    clear_rendered = _real_helm_template(CHART, clear_text, tmp_path)
    clear_docs = {
        (doc["kind"], doc["metadata"]["name"]): doc
        for doc in yaml.safe_load_all(clear_rendered) if isinstance(doc, dict)
    }
    clear_rc = yaml.safe_load(
        clear_docs[("ConfigMap", "registry-center-models")]["data"]["models.yaml"]
    )["models"]
    assert clear_rc["chat"]["model"] == "your-chat-model"
    assert "-llm-keys-" not in clear_text


def test_config_file_permission_gate_rejects_too_open_with_api_keys(tmp_path):
    bash = os.environ.get("BASH_BIN") or shutil.which("bash")
    if os.name == "nt":
        git_bash = Path("C:/Program Files/Git/bin/bash.exe")
        if git_bash.exists():
            bash = str(git_bash)
    if not bash:
        pytest.skip("bash unavailable")
    probe = subprocess.run([bash, "-c", "echo ok"], capture_output=True, text=True,
                           encoding="utf-8", timeout=15)
    if probe.returncode != 0 or "ok" not in probe.stdout:
        pytest.skip("bash unusable")
    script = (
        "set -euo pipefail\n"
        ". \"$COMMON_SH\"\n"
        "validate_config_permissions \"$CONFIG_PATH\"\n"
    )
    config = tmp_path / "config.env"
    config.write_text('REGISTRY_CHAT_APIKEY="secret-value"\n', encoding="utf-8")
    os.chmod(config, 0o644)
    env = dict(os.environ, COMMON_SH=COMMON.as_posix(), CONFIG_PATH=config.as_posix())
    # Git Bash path translation: pass Windows paths converted by bash itself via cygpath-like mount.
    env["COMMON_SH"] = subprocess.run(
        [bash, "-c", "cygpath -u \"$1\"", "_", str(COMMON)], capture_output=True, text=True,
        encoding="utf-8",
    ).stdout.strip() or COMMON.as_posix()
    env["CONFIG_PATH"] = subprocess.run(
        [bash, "-c", "cygpath -u \"$1\"", "_", str(config)], capture_output=True, text=True,
        encoding="utf-8",
    ).stdout.strip() or config.as_posix()
    result = subprocess.run([bash, "-c", script], capture_output=True, text=True,
                            encoding="utf-8", timeout=30, env=env)
    assert result.returncode != 0
    assert "chmod 600" in result.stderr
    assert "secret-value" not in result.stderr
    if os.name == "nt":
        # Git Bash on Windows reports mode 644 regardless of chmod; the
        # permission gate runs on the Linux offline target.
        return
    os.chmod(config, 0o600)
    result = subprocess.run([bash, "-c", script], capture_output=True, text=True,
                            encoding="utf-8", timeout=30, env=env)
    assert result.returncode == 0, result.stderr


def test_offline_llm_docs_match_capabilities_mode_migration_and_cleanup():
    docs = {
        "QUICKSTART.md": (OFFLINE / "QUICKSTART.md").read_text(encoding="utf-8"),
        "README.md": (OFFLINE / "README.md").read_text(encoding="utf-8"),
        "config.env.example": CONFIG_EXAMPLE.read_text(encoding="utf-8"),
    }
    common_required = (
        "LLM_MODE", "configure", "keep", "clear", "LLM_HANDOFF_FILE",
        "migrate-legacy", "--dry-run", "--handoff", "--installer offline",
        "--installer online|offline", "KUBECTL_BIN", "--helm-bin",
        "scripts/lib/llm_contract.py",
        "containerized/common/llm_contract.py",
        "cleanup", "cleanup-legacy", "helm rollback", "deprecated",
        "<release>-rc-llm-keys-rev-<16 hex>",
        "<release>-oc-llm-keys-rev-<16 hex>",
        "orchestration-a2at-api-key", "models.yaml", "0600",
        "registry-llm-<capability>-api-key",
        "orchestration-llm-<capability>-api-key",
    )
    forbidden = (
        "delete secret openan-llm-keys",
        "delete openan-llm-keys",
        "secrets are reused, not rotated",
        "llm api keys land in secrets once",
        "delete the secret first",
        "not applied",
        "openan-rc-llm-keys`",
        "openan-oc-llm-keys`",
        "llm_chat_model", "llm_chat_url", "llm_embed_model",
        "llm_embed_url", "llm_rerank_model", "llm_rerank_url",
    )
    for name, text in docs.items():
        for token in common_required:
            assert token in text, f"{name} missing {token!r}"
        lowered = text.lower()
        for phrase in forbidden:
            assert phrase not in lowered, f"{name} contains stale {phrase!r}"
        for line in text.splitlines():
            line_lower = line.lower()
            if "openan-llm-keys" in line_lower or "registry-chat" in line_lower \
                    or "orch-chat" in line_lower:
                assert any(
                    marker in line_lower
                    for marker in ("legacy", "old", "shared", "migration")
                ), f"{name} presents legacy LLM names as active: {line!r}"

    for name in ("QUICKSTART.md", "README.md"):
        text = docs[name]
        for token in (
            "REGISTRY_{CHAT,EMBED,RERANK}_{MODEL,URL,APIKEY}",
            "ORCH_A2AT_{MODEL,BASE_URL,APIKEY}",
            "LLM_MODE=configure|keep|clear",
            "chmod 600 config.env", "embed", "rerank", "A2AT",
        ):
            assert token in text, f"{name} missing {token!r}"

    example = docs["config.env.example"]
    for key in ALL_LLM_KEYS:
        assert key in example, key
    assert "existingSecret: openan-llm-keys" not in example
    for line in example.splitlines():
        if "openan-llm-keys" in line.lower():
            assert "legacy" in line.lower()
    assert "registry-chat" not in example
    assert "orch-chat" not in example


def test_installers_warn_cleanup_disables_rollback():
    paths = (
        ROOT / "containerized/online-install/install.sh",
        ROOT / "containerized/online-install/uninstall.sh",
        OFFLINE / "scripts/install.sh",
        OFFLINE / "scripts/uninstall.sh",
    )
    for path in paths:
        text = path.read_text(encoding="utf-8")
        assert "cleanup" in text.lower(), path
        runtime_logs = [
            line.strip().lower()
            for line in text.splitlines()
            if line.strip().startswith(("log_warn", "log_info"))
        ]
        assert any(
            "cleanup" in line and "rollback" in line
            for line in runtime_logs
        ), path


def test_offline_chart_readme_documents_final_llm_contract():
    text = (OFFLINE / "chart/README.md").read_text(encoding="utf-8")
    for token in (
        "registry-center-models", "orchestration-center-models",
        "registry.modelsConfigMap", "orchestration.modelsConfigMap",
        "registry.llmRevision", "orchestration.llmRevision", "checksum/llm",
        "existingSecretKey",
        "existingSecretKey is required when existingSecret is set",
        "registry-llm-<capability>-api-key",
        "orchestration-llm-<capability>-api-key",
        "orchestration-a2at-api-key", "orchestration.a2atLlm",
        "deprecated", "helm rollback", "cleanup", "cleanup-legacy",
    ):
        assert token in text, token
    for stale in (
        "your-api-key", "your-embed-model", "your-rerank-model",
        "v1/embeddings", "v1/rerank", "postgresql.enabled", "mysql.enabled",
        "apiKey=sk",
    ):
        assert stale not in text, stale


@pytest.mark.parametrize("mode", ["configure", "clear"])
def test_offline_configure_and_clear_ignore_unreadable_handoff(tmp_path, mode):
    h = helper_module()
    missing = str(tmp_path / "missing-handoff.json")
    env = dict(FULL_ENV)
    env["LLM_HANDOFF_FILE"] = missing
    text, state = h.prepare_values(
        BASE_VALUES_YAML, mode, None, env=env, llm_handoff=missing
    )
    values = json.loads(text)
    assert state["mode"] == mode
    assert "LLM_HANDOFF_FILE" not in text
    if mode == "clear":
        assert values["registry"]["llm"]["chat"]["model"] == "your-chat-model"


def test_offline_keep_canonical_previous_values_ignore_stale_handoff(tmp_path):
    h = helper_module()
    previous = previous_llm_values(
        registry_ref="openan-rc-llm-keys-rev-0000000000000001",
        orchestration_ref="openan-oc-llm-keys-rev-0000000000000002",
    )
    missing = str(tmp_path / "stale-missing-handoff.json")
    text, state = h.prepare_values(
        BASE_VALUES_YAML, "keep", previous,
        env={"LLM_HANDOFF_FILE": missing}, llm_handoff=missing,
    )
    values = json.loads(text)
    assert state["mode"] == "keep"
    assert state.get("handoff_ignored") is True
    assert values["registry"]["llmRevision"] == "rev-0000000000000001"


def test_offline_install_does_not_prevalidate_handoff_before_mode_resolution():
    text = INSTALL.read_text(encoding="utf-8")
    assert (
        'if [ -n "$LLM_HANDOFF_FILE" ] && [ ! -r "$LLM_HANDOFF_FILE" ]'
        not in text
    )


def test_offline_install_cleanup_warning_uses_resolved_kubectl_bin():
    text = INSTALL.read_text(encoding="utf-8")
    assert r'KUBECTL_BIN=\"$KUBECTL\" python3 $LLM_CONTRACT cleanup' in text


def test_offline_install_exports_all_llm_urls_and_unexports_admin_password():
    text = INSTALL.read_text(encoding="utf-8")
    start = text.index("Export the effective configuration")
    end = text.index("check_args=()", start)
    block = text[start:end]
    for variable in (
        "OC_ADMIN_PASSWORD",
        "REGISTRY_CHAT_URL", "REGISTRY_EMBED_URL", "REGISTRY_RERANK_URL",
        "ORCH_CHAT_URL", "ORCH_EMBED_URL", "ORCH_RERANK_URL",
        "ORCH_A2AT_BASE_URL", "LLM_VALIDATE",
    ):
        assert variable in block, variable
    check_index = text.index('"$SCRIPT_DIR/check-env.sh"', start)
    unexport_index = text.index("unexport_llm_secret_env", check_index)
    assert unexport_index > check_index
