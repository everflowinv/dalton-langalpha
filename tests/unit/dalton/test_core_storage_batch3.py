"""Unit tests for Workspace File Storage Batch 3 Steps 1 & 2:

Step 1:
- ``agent_config.core.yaml`` delegates ``storage.provider`` (empty string) to
  environment ``STORAGE_PROVIDER`` while Everflow remains unchanged.
- ``docker-compose.core.yml`` raises built-in MinIO default memory to ``1g``,
  injects ``STORAGE_*`` defaults on ``minio-init`` and ``backend``, keeps
  secrets sourced strictly from ``env_file: .env``, and derives ``MINIO_ROOT_*``
  fallback + ``STORAGE_PUBLIC_URL_BASE`` only for built-in ``http://minio:9000``.
- ``.env.core.example`` and ``scripts/standalone/init.sh`` enable built-in
  ``dalton-storage`` by default, support ``STORAGE_PROVIDER=none`` and external
  S3 main bucket + built-in auxiliary bucket, and reject unsupported layouts
  (``oss``, ``S3_*`` legacy aliases, empty ``STORAGE_BUCKET_NAME=""``, external
  auxiliary buckets, colliding bucket names, missing external main credentials).

Step 2:
- ``scripts/standalone/minio_init.py`` uses ``src.dalton.storage_bucket_rules.apply_bucket_rules``
  for built-in ``ROLE_MAIN`` and ``ROLE_SECONDARY`` buckets, skips main bucket
  when ``STORAGE_PROVIDER=none`` or when main points to an external S3 endpoint,
  and rejects unsupported configurations at entry.
"""

from __future__ import annotations

import importlib.util
import json
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any
from unittest.mock import create_autospec

import boto3
import pytest
import yaml
from botocore.exceptions import ClientError
from botocore.parsers import ResponseParserError

from src.dalton import storage_bucket_rules as sbr
from src.dalton import storage_config as sc
from src.dalton.profile import DaltonStartupConfigError

REPO_ROOT = Path(__file__).resolve().parents[3]


class _ComposeLoader(yaml.SafeLoader):
    pass


def _compose_tag_passthrough(loader: yaml.SafeLoader, node: yaml.Node) -> Any:
    if isinstance(node, yaml.MappingNode):
        return loader.construct_mapping(node)
    if isinstance(node, yaml.SequenceNode):
        return loader.construct_sequence(node)
    return loader.construct_scalar(node)


_ComposeLoader.add_constructor("!reset", _compose_tag_passthrough)
_ComposeLoader.add_constructor("!override", _compose_tag_passthrough)


def _load_compose_core() -> dict[str, Any]:
    raw = (REPO_ROOT / "docker-compose.core.yml").read_text(encoding="utf-8")
    loaded = yaml.load(raw, Loader=_ComposeLoader)
    assert isinstance(loaded, dict)
    return loaded


def _load_minio_init_module() -> Any:
    spec = importlib.util.spec_from_file_location(
        "minio_init_batch3_test", REPO_ROOT / "scripts/standalone/minio_init.py"
    )
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _make_autospec_s3_client(
    *,
    buckets: set[str] | None = None,
    versioning: dict[str, str] | None = None,
    lifecycle: dict[str, list[dict[str, Any]]] | None = None,
    policy: dict[str, str] | None = None,
) -> tuple[Any, dict[str, Any]]:
    s3_spec = boto3.session.Session().client(
        "s3",
        endpoint_url="http://minio:9000",
        aws_access_key_id="ak",
        aws_secret_access_key="sk",
        region_name="us-east-1",
    )
    fake_s3 = create_autospec(s3_spec)
    state: dict[str, Any] = {
        "buckets": set(buckets or set()),
        "created_buckets": [],
        "versioning": dict(versioning or {}),
        "lifecycle": {k: [dict(r) for r in v] for k, v in (lifecycle or {}).items()},
        "policy": dict(policy or {}),
    }

    def _head_bucket(*, Bucket: str, **_kw: Any) -> dict[str, Any]:
        if Bucket not in state["buckets"]:
            raise ClientError(
                {"Error": {"Code": "404", "Message": "Not Found"}},
                "HeadBucket",
            )
        return {}

    def _create_bucket(*, Bucket: str, **_kw: Any) -> dict[str, Any]:
        state["buckets"].add(Bucket)
        state["created_buckets"].append(Bucket)
        return {}

    def _get_bucket_policy(*, Bucket: str, **_kw: Any) -> dict[str, Any]:
        if Bucket not in state["policy"]:
            raise ClientError(
                {"Error": {"Code": "NoSuchBucketPolicy", "Message": "none"}},
                "GetBucketPolicy",
            )
        return {"Policy": state["policy"][Bucket]}

    def _put_bucket_policy(*, Bucket: str, Policy: str, **_kw: Any) -> dict[str, Any]:
        state["policy"][Bucket] = Policy
        return {}

    def _delete_bucket_policy(*, Bucket: str, **_kw: Any) -> dict[str, Any]:
        if Bucket not in state["policy"]:
            raise ClientError(
                {"Error": {"Code": "NoSuchBucketPolicy", "Message": "none"}},
                "DeleteBucketPolicy",
            )
        del state["policy"][Bucket]
        return {}

    def _get_bucket_versioning(*, Bucket: str, **_kw: Any) -> dict[str, Any]:
        status = state["versioning"].get(Bucket)
        return {"Status": status} if status else {}

    def _put_bucket_versioning(
        *, Bucket: str, VersioningConfiguration: dict[str, Any], **_kw: Any
    ) -> dict[str, Any]:
        state["versioning"][Bucket] = VersioningConfiguration["Status"]
        return {}

    def _get_bucket_lifecycle(*, Bucket: str, **_kw: Any) -> dict[str, Any]:
        if Bucket not in state["lifecycle"]:
            raise ClientError(
                {"Error": {"Code": "NoSuchLifecycleConfiguration", "Message": "none"}},
                "GetBucketLifecycleConfiguration",
            )
        return {"Rules": [dict(r) for r in state["lifecycle"][Bucket]]}

    def _put_bucket_lifecycle(
        *, Bucket: str, LifecycleConfiguration: dict[str, Any], **_kw: Any
    ) -> dict[str, Any]:
        state["lifecycle"][Bucket] = [
            dict(r) for r in LifecycleConfiguration.get("Rules", [])
        ]
        return {}

    fake_s3.head_bucket.side_effect = _head_bucket
    fake_s3.create_bucket.side_effect = _create_bucket
    fake_s3.get_bucket_policy.side_effect = _get_bucket_policy
    fake_s3.put_bucket_policy.side_effect = _put_bucket_policy
    fake_s3.delete_bucket_policy.side_effect = _delete_bucket_policy
    fake_s3.get_bucket_versioning.side_effect = _get_bucket_versioning
    fake_s3.put_bucket_versioning.side_effect = _put_bucket_versioning
    fake_s3.get_bucket_lifecycle_configuration.side_effect = _get_bucket_lifecycle
    fake_s3.put_bucket_lifecycle_configuration.side_effect = _put_bucket_lifecycle
    return fake_s3, state


def _stage_init_workspace(tmp_path: Path, name: str) -> tuple[Path, dict[str, str]]:
    fake_bin = tmp_path / "fake_bin"
    if not fake_bin.exists():
        fake_bin.mkdir(parents=True)
        fake_docker = fake_bin / "docker"
        fake_docker.write_text(
            "#!/bin/bash\n"
            'if [[ "${1:-}" == "version" ]]; then echo "28.0.1"; exit 0; fi\n'
            'if [[ "${1:-}" == "compose" && "${2:-}" == "version" ]]; then echo "v2.24.4"; exit 0; fi\n'
            "exit 0\n",
            encoding="utf-8",
        )
        fake_docker.chmod(0o755)
        py_link = fake_bin / "python3"
        py_link.symlink_to(REPO_ROOT / ".venv/bin/python")

    inst = tmp_path / name
    scripts_dir = inst / "scripts/standalone"
    scripts_dir.mkdir(parents=True)
    for fname in ("init.sh", "env_tokens.sh", "_compose_env.sh"):
        shutil.copy2(REPO_ROOT / "scripts/standalone" / fname, scripts_dir / fname)
    shutil.copy2(REPO_ROOT / ".env.core.example", inst / ".env.core.example")

    env = {**os.environ, "PATH": f"{fake_bin}:{os.environ['PATH']}"}
    return inst, env


def _run_init(inst: Path, env: dict[str, str], *extra_args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            "bash",
            str(inst / "scripts/standalone/init.sh"),
            "--non-interactive",
            "--skip-sandbox-build",
            "--domain",
            "localhost",
            *extra_args,
        ],
        cwd=str(inst),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def _parse_env_lines(env_path: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    for raw in env_path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        val = re.split(r"\s+#", val, maxsplit=1)[0].strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
            val = val[1:-1]
        out[key.strip()] = val
    return out


# ---------------------------------------------------------------------------
# Step 1.1: agent_config.core.yaml merge priority & provider validation
# ---------------------------------------------------------------------------


def test_agent_config_core_yaml_delegates_storage_provider_to_env() -> None:
    core_yaml = yaml.safe_load((REPO_ROOT / "agent_config.core.yaml").read_text(encoding="utf-8"))
    assert isinstance(core_yaml, dict)
    assert core_yaml.get("storage") == {"provider": ""}

    # Core with STORAGE_PROVIDER=s3 + bucket -> enabled
    cfg_builtin = sc.resolve(
        env={
            "APP_ENV": "core",
            "DALTON_PROFILE": "core",
            "STORAGE_PROVIDER": "s3",
            "STORAGE_ENDPOINT_URL": "http://minio:9000",
            "STORAGE_BUCKET_NAME": "dalton-storage",
        },
        validate_core=True,
    )
    assert cfg_builtin.is_storage_enabled is True
    assert cfg_builtin.provider == "s3"
    assert cfg_builtin.bucket_name == "dalton-storage"
    assert cfg_builtin.endpoint_url == "http://minio:9000"

    # Core with STORAGE_PROVIDER=none -> disabled even if STORAGE_BUCKET_NAME is present
    cfg_none = sc.resolve(
        env={
            "APP_ENV": "core",
            "DALTON_PROFILE": "core",
            "STORAGE_PROVIDER": "none",
            "STORAGE_BUCKET_NAME": "dalton-storage",
        },
        validate_core=True,
    )
    assert cfg_none.is_storage_enabled is False
    assert cfg_none.provider == "none"
    assert cfg_none.bucket_name == ""

    # Core with unset STORAGE_PROVIDER -> empty overlay delegates to env default ("none")
    cfg_unset = sc.resolve(
        env={"APP_ENV": "core", "DALTON_PROFILE": "core", "STORAGE_BUCKET_NAME": "dalton-storage"},
        validate_core=True,
    )
    assert cfg_unset.raw_provider == "none"
    assert cfg_unset.is_storage_enabled is False

    # Core rejects STORAGE_PROVIDER=oss
    with pytest.raises(DaltonStartupConfigError, match="S3 兼容服务"):
        sc.validate_core_storage_provider(
            env={"APP_ENV": "core", "DALTON_PROFILE": "core", "STORAGE_PROVIDER": "oss"}
        )

    # Everflow profile still inherits base agent_config.yaml's "s3"
    cfg_everflow = sc.resolve(
        env={"APP_ENV": "dalton", "STORAGE_BUCKET_NAME": "dalton-main"},
    )
    assert cfg_everflow.raw_provider == "s3"
    assert cfg_everflow.is_storage_enabled is True
    assert cfg_everflow.bucket_name == "dalton-main"


# ---------------------------------------------------------------------------
# Step 1.2: docker-compose.core.yml defaults & backend entrypoint derivation
# ---------------------------------------------------------------------------


def test_compose_core_storage_defaults_and_secret_sourcing() -> None:
    compose_raw = (REPO_ROOT / "docker-compose.core.yml").read_text(encoding="utf-8")
    compose = _load_compose_core()

    minio_svc = compose["services"]["minio"]
    assert minio_svc["mem_limit"] == "${DALTON_MINIO_MEM_LIMIT:-1g}"
    assert minio_svc["memswap_limit"] == "${DALTON_MINIO_MEM_LIMIT:-1g}"

    expected_storage_env = {
        "STORAGE_PROVIDER": "${STORAGE_PROVIDER:-s3}",
        "STORAGE_ENDPOINT_URL": "${STORAGE_ENDPOINT_URL:-http://minio:9000}",
        "STORAGE_BUCKET_NAME": "${STORAGE_BUCKET_NAME-dalton-storage}",
        "STORAGE_REGION": "${STORAGE_REGION:-us-east-1}",
        "STORAGE_ADDRESSING_STYLE": "${STORAGE_ADDRESSING_STYLE:-path}",
    }
    for svc_name in ("minio-init", "backend"):
        svc_env = compose["services"][svc_name]["environment"]
        for key, expected_val in expected_storage_env.items():
            assert svc_env.get(key) == expected_val, (
                f"docker-compose.core.yml services.{svc_name}.environment[{key}] mismatch"
            )

    # Secret keys must never be Compose-interpolated with `${...}` (only runtime `$$` allowed)
    for secret_key in ("STORAGE_ACCESS_KEY_ID", "STORAGE_SECRET_ACCESS_KEY"):
        assert not re.search(rf"(?<!\$)\$\{{{secret_key}\b", compose_raw), (
            f"docker-compose.core.yml must not Compose-interpolate secret {secret_key}"
        )


def test_compose_core_backend_entrypoint_derives_creds_and_public_url_only_for_builtin_minio() -> None:
    compose = _load_compose_core()
    cmd = compose["services"]["backend"]["command"]
    assert isinstance(cmd, list) and len(cmd) == 3 and cmd[0] == "/bin/sh" and cmd[1] == "-c"
    # Simulate Docker Compose unescaping `$$` -> `$` and replace `exec uv run ...` with env dump
    rendered_script = cmd[2].replace("$$", "$")
    prefix_script = rendered_script.split("exec uv run", 1)[0]
    probe_script = (
        prefix_script
        + '\nprintf "AK=%s\\nSK=%s\\nPUB=%s\\n" '
        '"${STORAGE_ACCESS_KEY_ID:-}" '
        '"${STORAGE_SECRET_ACCESS_KEY:-}" '
        '"${STORAGE_PUBLIC_URL_BASE:-}"\n'
    )

    def _run_probe(extra_env: dict[str, str]) -> dict[str, str]:
        base = {"PATH": os.environ["PATH"]}
        base.update(extra_env)
        proc = subprocess.run(
            ["/bin/sh", "-c", probe_script],
            env=base,
            capture_output=True,
            text=True,
            check=True,
        )
        return dict(line.split("=", 1) for line in proc.stdout.strip().splitlines())

    # 1. Built-in MinIO (with trailing slash & uppercase host) -> derives MINIO_ROOT_* and /storage
    builtin_res = _run_probe(
        {
            "STORAGE_PROVIDER": "s3",
            "STORAGE_ENDPOINT_URL": "HTTP://MINIO:9000/",
            "MINIO_ROOT_USER": "minio-ak",
            "MINIO_ROOT_PASSWORD": "minio-sk",
            "PUBLIC_APP_URL": "https://dalton.example.com/",
        }
    )
    assert builtin_res == {
        "AK": "minio-ak",
        "SK": "minio-sk",
        "PUB": "https://dalton.example.com/storage",
    }

    # 2. Built-in MinIO with explicit values -> preserves explicit credentials & public URL base
    explicit_res = _run_probe(
        {
            "STORAGE_PROVIDER": "s3",
            "STORAGE_ENDPOINT_URL": "http://minio:9000",
            "MINIO_ROOT_USER": "minio-ak",
            "MINIO_ROOT_PASSWORD": "minio-sk",
            "STORAGE_ACCESS_KEY_ID": "custom-ak",
            "STORAGE_SECRET_ACCESS_KEY": "custom-sk",
            "STORAGE_PUBLIC_URL_BASE": "https://cdn.example.com/assets",
            "PUBLIC_APP_URL": "https://dalton.example.com",
        }
    )
    assert explicit_res == {
        "AK": "custom-ak",
        "SK": "custom-sk",
        "PUB": "https://cdn.example.com/assets",
    }

    # 3. External S3 endpoint -> NEVER falls back to MINIO_ROOT_* and NEVER derives /storage
    external_res = _run_probe(
        {
            "STORAGE_PROVIDER": "s3",
            "STORAGE_ENDPOINT_URL": "https://acct.r2.cloudflarestorage.com",
            "MINIO_ROOT_USER": "minio-ak",
            "MINIO_ROOT_PASSWORD": "minio-sk",
            "PUBLIC_APP_URL": "https://dalton.example.com",
        }
    )
    assert external_res == {"AK": "", "SK": "", "PUB": ""}


# ---------------------------------------------------------------------------
# Step 1.3: .env.core.example & init.sh defaults + validation rejections
# ---------------------------------------------------------------------------


def test_env_core_example_and_init_sh_default_to_builtin_main_bucket(tmp_path: Path) -> None:
    example_text = (REPO_ROOT / ".env.core.example").read_text(encoding="utf-8")
    assert "# DALTON_MINIO_MEM_LIMIT=1g" in example_text
    assert "STORAGE_PROVIDER=s3 # generated-by: dalton-init-default" in example_text
    assert "STORAGE_ENDPOINT_URL=http://minio:9000 # generated-by: dalton-init-default" in example_text
    assert "STORAGE_BUCKET_NAME=dalton-storage # generated-by: dalton-init-default" in example_text
    assert "STORAGE_REGION=us-east-1 # generated-by: dalton-init-default" in example_text
    assert "STORAGE_ADDRESSING_STYLE=path # generated-by: dalton-init-default" in example_text

    inst, env = _stage_init_workspace(tmp_path, "fresh-default")
    res = _run_init(inst, env)
    assert res.returncode == 0, f"stdout={res.stdout}\nstderr={res.stderr}"

    parsed = _parse_env_lines(inst / ".env")
    assert parsed["STORAGE_PROVIDER"] == "s3"
    assert parsed["STORAGE_ENDPOINT_URL"] == "http://minio:9000"
    assert parsed["STORAGE_BUCKET_NAME"] == "dalton-storage"
    assert parsed["STORAGE_REGION"] == "us-east-1"
    assert parsed["STORAGE_ADDRESSING_STYLE"] == "path"
    assert parsed["DALTON_CHAT_UPLOAD_STORAGE_ENDPOINT_URL"] == "http://minio:9000"
    assert parsed["DALTON_CHAT_UPLOAD_STORAGE_BUCKET_NAME"] == "chat-uploads"
    # Built-in MinIO main bucket mirrors MINIO_ROOT_* into .env (like chat auxiliary bucket)
    # so `docker compose exec backend ...` and one-off admin commands have credentials directly.
    assert parsed["MINIO_ROOT_USER"] != ""
    assert parsed["MINIO_ROOT_PASSWORD"] != ""
    assert parsed["STORAGE_ACCESS_KEY_ID"] == parsed["MINIO_ROOT_USER"]
    assert parsed["STORAGE_SECRET_ACCESS_KEY"] == parsed["MINIO_ROOT_PASSWORD"]
    assert parsed["DALTON_CHAT_UPLOAD_STORAGE_ACCESS_KEY_ID"] == parsed["MINIO_ROOT_USER"]
    assert parsed["DALTON_CHAT_UPLOAD_STORAGE_SECRET_ACCESS_KEY"] == parsed["MINIO_ROOT_PASSWORD"]


def test_init_sh_builtin_main_storage_creds_fill_and_preserve(tmp_path: Path) -> None:
    # 1. Existing .env with STORAGE_ENDPOINT_URL unset defaults to built-in MinIO and fills creds
    inst_unset, env = _stage_init_workspace(tmp_path, "builtin-unset-ep")
    (inst_unset / ".env").write_text(
        "DOMAIN=localhost\n"
        "MINIO_ROOT_USER=root-ak-unset\n"
        "MINIO_ROOT_PASSWORD=root-sk-unset\n",
        encoding="utf-8",
    )
    res_unset = _run_init(inst_unset, env)
    assert res_unset.returncode == 0, f"stdout={res_unset.stdout}\nstderr={res_unset.stderr}"
    parsed_unset = _parse_env_lines(inst_unset / ".env")
    assert parsed_unset["STORAGE_ENDPOINT_URL"] == "http://minio:9000"
    assert parsed_unset["STORAGE_ACCESS_KEY_ID"] == "root-ak-unset"
    assert parsed_unset["STORAGE_SECRET_ACCESS_KEY"] == "root-sk-unset"

    # 2. Built-in MinIO with uppercase + trailing slash normalizes to http://minio:9000 and fills empty creds
    inst_norm, _ = _stage_init_workspace(tmp_path, "builtin-norm-ep")
    (inst_norm / ".env").write_text(
        "DOMAIN=localhost\n"
        "STORAGE_PROVIDER=s3\n"
        "STORAGE_ENDPOINT_URL=HTTP://MINIO:9000/\n"
        "MINIO_ROOT_USER=root-ak-norm\n"
        "MINIO_ROOT_PASSWORD=root-sk-norm\n"
        "STORAGE_ACCESS_KEY_ID=\n"
        "STORAGE_SECRET_ACCESS_KEY=\n",
        encoding="utf-8",
    )
    res_norm = _run_init(inst_norm, env)
    assert res_norm.returncode == 0, f"stdout={res_norm.stdout}\nstderr={res_norm.stderr}"
    parsed_norm = _parse_env_lines(inst_norm / ".env")
    assert parsed_norm["STORAGE_ACCESS_KEY_ID"] == "root-ak-norm"
    assert parsed_norm["STORAGE_SECRET_ACCESS_KEY"] == "root-sk-norm"

    # 3. Built-in MinIO with existing custom creds preserves them without overwriting (including partial)
    inst_custom, _ = _stage_init_workspace(tmp_path, "builtin-custom-creds")
    (inst_custom / ".env").write_text(
        "DOMAIN=localhost\n"
        "STORAGE_PROVIDER=s3\n"
        "STORAGE_ENDPOINT_URL=http://minio:9000\n"
        "MINIO_ROOT_USER=root-ak-custom\n"
        "MINIO_ROOT_PASSWORD=root-sk-custom\n"
        "STORAGE_ACCESS_KEY_ID=svc-custom-ak\n"
        "STORAGE_SECRET_ACCESS_KEY=\n",
        encoding="utf-8",
    )
    res_custom = _run_init(inst_custom, env)
    assert res_custom.returncode == 0, f"stdout={res_custom.stdout}\nstderr={res_custom.stderr}"
    parsed_custom = _parse_env_lines(inst_custom / ".env")
    assert parsed_custom["STORAGE_ACCESS_KEY_ID"] == "svc-custom-ak"
    assert parsed_custom["STORAGE_SECRET_ACCESS_KEY"] == "root-sk-custom"


def test_init_sh_accepts_storage_provider_none_and_external_s3_main_bucket(tmp_path: Path) -> None:
    # 1. STORAGE_PROVIDER=none stays inline-only without error and does not fill main bucket creds
    inst_none, env = _stage_init_workspace(tmp_path, "provider-none")
    (inst_none / ".env").write_text(
        "DOMAIN=localhost\nSTORAGE_PROVIDER=none\n",
        encoding="utf-8",
    )
    res_none = _run_init(inst_none, env)
    assert res_none.returncode == 0, f"stdout={res_none.stdout}\nstderr={res_none.stderr}"
    parsed_none = _parse_env_lines(inst_none / ".env")
    assert parsed_none["STORAGE_PROVIDER"] == "none"
    assert parsed_none.get("STORAGE_ACCESS_KEY_ID", "") == ""
    assert parsed_none.get("STORAGE_SECRET_ACCESS_KEY", "") == ""

    # 2. External S3 main bucket + built-in auxiliary bucket with explicit credentials succeeds
    inst_ext, _ = _stage_init_workspace(tmp_path, "external-main")
    (inst_ext / ".env").write_text(
        "DOMAIN=localhost\n"
        "STORAGE_PROVIDER=s3\n"
        "STORAGE_ENDPOINT_URL=https://acct.r2.cloudflarestorage.com\n"
        "STORAGE_BUCKET_NAME=corp-main-bucket\n"
        "STORAGE_ACCESS_KEY_ID=r2-ak\n"
        "STORAGE_SECRET_ACCESS_KEY=r2-sk\n"
        "STORAGE_REGION=auto\n"
        "STORAGE_ADDRESSING_STYLE=virtual\n"
        "DALTON_CHAT_UPLOAD_STORAGE_ENDPOINT_URL=http://minio:9000\n"
        "DALTON_CHAT_UPLOAD_STORAGE_BUCKET_NAME=chat-uploads\n",
        encoding="utf-8",
    )
    res_ext = _run_init(inst_ext, env)
    assert res_ext.returncode == 0, f"stdout={res_ext.stdout}\nstderr={res_ext.stderr}"
    parsed_ext = _parse_env_lines(inst_ext / ".env")
    assert parsed_ext["STORAGE_ENDPOINT_URL"] == "https://acct.r2.cloudflarestorage.com"
    assert parsed_ext["STORAGE_BUCKET_NAME"] == "corp-main-bucket"
    assert parsed_ext["STORAGE_ACCESS_KEY_ID"] == "r2-ak"
    assert parsed_ext["STORAGE_SECRET_ACCESS_KEY"] == "r2-sk"
    assert parsed_ext["STORAGE_REGION"] == "auto"
    assert parsed_ext["STORAGE_ADDRESSING_STYLE"] == "virtual"


@pytest.mark.parametrize(
    ("case_name", "env_body", "expected_snippet"),
    [
        ("provider-oss", "STORAGE_PROVIDER=oss\n", "S3 兼容服务"),
        ("legacy-s3-bucket", "S3_BUCKET_NAME=old-bucket\n", "STORAGE_BUCKET_NAME"),
        ("legacy-s3-endpoint", "S3_ENDPOINT_URL=http://minio:9000\n", "STORAGE_ENDPOINT_URL"),
        ("empty-storage-bucket", 'STORAGE_PROVIDER=s3\nSTORAGE_BUCKET_NAME=""\n', "STORAGE_PROVIDER=none"),
        (
            "external-chat-aux",
            "STORAGE_PROVIDER=s3\nDALTON_CHAT_UPLOAD_STORAGE_ENDPOINT_URL=https://s3.external.example\n",
            "http://minio:9000",
        ),
        (
            "external-asr-aux",
            "STORAGE_PROVIDER=s3\nDALTON_ASR_STORAGE_ENDPOINT_URL=https://s3.external.example\n",
            "http://minio:9000",
        ),
        (
            "same-bucket-main-chat",
            "STORAGE_PROVIDER=s3\nSTORAGE_BUCKET_NAME=chat-uploads\nDALTON_CHAT_UPLOAD_STORAGE_BUCKET_NAME=chat-uploads\n",
            "不同桶名",
        ),
        (
            "same-bucket-main-asr",
            "STORAGE_PROVIDER=s3\nSTORAGE_BUCKET_NAME=transcriptions\nDALTON_ASR_STORAGE_BUCKET_NAME=transcriptions\n",
            "不同桶名",
        ),
        (
            "external-main-missing-creds",
            "STORAGE_PROVIDER=s3\nSTORAGE_ENDPOINT_URL=https://acct.r2.cloudflarestorage.com\nSTORAGE_BUCKET_NAME=ext-main\n",
            "STORAGE_ACCESS_KEY_ID",
        ),
    ],
)
def test_init_sh_rejects_unsupported_storage_configurations(
    tmp_path: Path,
    case_name: str,
    env_body: str,
    expected_snippet: str,
) -> None:
    inst, env = _stage_init_workspace(tmp_path, f"reject-{case_name}")
    (inst / ".env").write_text(f"DOMAIN=localhost\n{env_body}", encoding="utf-8")
    res = _run_init(inst, env)
    assert res.returncode != 0, f"{case_name} unexpectedly succeeded: stdout={res.stdout}"
    assert expected_snippet in res.stderr, f"{case_name}: stderr={res.stderr!r}"


# ---------------------------------------------------------------------------
# Step 2: minio_init.py unified bucket rules, external main skip, entry guards
# ---------------------------------------------------------------------------


def test_minio_init_applies_unified_main_and_secondary_rules_on_builtin_minio(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    minio_init = _load_minio_init_module()
    monkeypatch.setenv("MINIO_ROOT_USER", "minio-ak")
    monkeypatch.setenv("MINIO_ROOT_PASSWORD", "minio-sk")
    monkeypatch.setenv("STORAGE_PROVIDER", "s3")
    monkeypatch.setenv("STORAGE_ENDPOINT_URL", "http://minio:9000")
    monkeypatch.setenv("STORAGE_BUCKET_NAME", "dalton-storage")
    monkeypatch.setenv("STORAGE_KEY_PREFIX", "prod")
    monkeypatch.setenv("DALTON_CHAT_UPLOAD_STORAGE_ENDPOINT_URL", "http://minio:9000")
    monkeypatch.setenv("DALTON_CHAT_UPLOAD_STORAGE_BUCKET_NAME", "chat-uploads")
    monkeypatch.setenv("DALTON_CHAT_UPLOAD_STORAGE_KEY_PREFIX", "")
    monkeypatch.setenv("DALTON_ASR_STORAGE_ENDPOINT_URL", "http://minio:9000")
    monkeypatch.setenv("DALTON_ASR_STORAGE_BUCKET_NAME", "transcriptions")
    monkeypatch.setenv("DALTON_ASR_STORAGE_KEY_PREFIX", "asr")
    monkeypatch.delenv("S3_BUCKET_NAME", raising=False)
    monkeypatch.delenv("S3_ENDPOINT_URL", raising=False)

    # Pre-seed stale dalton-uploads-expire on chat-uploads to verify ROLE_SECONDARY removes it
    stale_uploads_rule = {
        "ID": sbr.RULE_ID_UPLOADS_EXPIRE,
        "Status": "Enabled",
        "Filter": {"Prefix": "uploads/"},
        "Expiration": {"Days": 2},
    }
    fake_s3, state = _make_autospec_s3_client(
        buckets={"chat-uploads"},
        lifecycle={"chat-uploads": [stale_uploads_rule]},
        policy={"chat-uploads": '{"Version":"2012-10-17","Statement":[{"Effect":"Allow"}]}'},
    )
    boto_mock = create_autospec(boto3.session.Session().client, return_value=fake_s3)
    monkeypatch.setattr(minio_init.boto3, "client", boto_mock)

    assert minio_init.main() == 0

    # Missing buckets were created
    assert set(state["created_buckets"]) == {"dalton-storage", "transcriptions"}
    assert state["buckets"] == {"chat-uploads", "dalton-storage", "transcriptions"}

    # All 3 buckets have Bucket Versioning Enabled
    for bname in ("chat-uploads", "dalton-storage", "transcriptions"):
        assert state["versioning"][bname] == "Enabled"

    # Main bucket matches ROLE_MAIN rules & avatars/* current-version read-only policy
    main_policy = json.loads(state["policy"]["dalton-storage"])
    sbr.verify_bucket_policy(
        main_policy,
        bucket="dalton-storage",
        role=sbr.ROLE_MAIN,
        key_prefix="prod",
    )
    sbr.verify_lifecycle_rules(
        state["lifecycle"]["dalton-storage"],
        role=sbr.ROLE_MAIN,
        key_prefix="prod",
    )
    main_ids = {r["ID"] for r in state["lifecycle"]["dalton-storage"]}
    assert main_ids == {
        sbr.RULE_ID_UPLOADS_EXPIRE,
        sbr.RULE_ID_NONCURRENT_EXPIRE,
        sbr.RULE_ID_EXPIRED_DELETE_MARKER,
    }

    # Auxiliary buckets stay strictly private & match ROLE_SECONDARY rules
    for bname, prefix in (("chat-uploads", ""), ("transcriptions", "asr")):
        assert bname not in state["policy"]
        sbr.verify_bucket_policy(None, bucket=bname, role=sbr.ROLE_SECONDARY, key_prefix=prefix)
        sbr.verify_lifecycle_rules(
            state["lifecycle"][bname],
            role=sbr.ROLE_SECONDARY,
            key_prefix=prefix,
        )
        sec_ids = {r["ID"] for r in state["lifecycle"][bname]}
        assert sec_ids == {
            sbr.RULE_ID_TRANSCRIPTION_AUDIO_EXPIRE,
            sbr.RULE_ID_NONCURRENT_EXPIRE,
            sbr.RULE_ID_EXPIRED_DELETE_MARKER,
        }


def test_minio_init_skips_main_bucket_when_storage_provider_none(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    minio_init = _load_minio_init_module()
    monkeypatch.setenv("MINIO_ROOT_USER", "minio-ak")
    monkeypatch.setenv("MINIO_ROOT_PASSWORD", "minio-sk")
    monkeypatch.setenv("STORAGE_PROVIDER", "none")
    monkeypatch.setenv("STORAGE_ENDPOINT_URL", "http://minio:9000")
    monkeypatch.setenv("STORAGE_BUCKET_NAME", "dalton-storage")
    monkeypatch.setenv("DALTON_CHAT_UPLOAD_STORAGE_ENDPOINT_URL", "http://minio:9000")
    monkeypatch.setenv("DALTON_CHAT_UPLOAD_STORAGE_BUCKET_NAME", "chat-uploads")
    monkeypatch.delenv("DALTON_ASR_STORAGE_BUCKET_NAME", raising=False)
    monkeypatch.delenv("S3_BUCKET_NAME", raising=False)
    monkeypatch.delenv("S3_ENDPOINT_URL", raising=False)

    fake_s3, state = _make_autospec_s3_client(buckets=set())
    monkeypatch.setattr(
        minio_init.boto3,
        "client",
        create_autospec(boto3.session.Session().client, return_value=fake_s3),
    )

    assert minio_init.main() == 0
    assert state["buckets"] == {"chat-uploads"}
    assert "dalton-storage" not in state["buckets"]
    assert state["versioning"]["chat-uploads"] == "Enabled"
    sbr.verify_lifecycle_rules(
        state["lifecycle"]["chat-uploads"], role=sbr.ROLE_SECONDARY, key_prefix=""
    )
    fake_s3.put_bucket_policy.assert_not_called()
    assert "STORAGE_PROVIDER=none" in capsys.readouterr().out


def test_minio_init_skips_external_main_bucket_and_initializes_builtin_aux_only(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    minio_init = _load_minio_init_module()
    monkeypatch.setenv("MINIO_ROOT_USER", "minio-ak")
    monkeypatch.setenv("MINIO_ROOT_PASSWORD", "minio-sk")
    monkeypatch.setenv("STORAGE_PROVIDER", "s3")
    monkeypatch.setenv("STORAGE_ENDPOINT_URL", "https://acct.r2.cloudflarestorage.com")
    monkeypatch.setenv("STORAGE_BUCKET_NAME", "corp-r2-main")
    monkeypatch.setenv("STORAGE_ACCESS_KEY_ID", "r2-ak")
    monkeypatch.setenv("STORAGE_SECRET_ACCESS_KEY", "r2-sk")
    monkeypatch.setenv("STORAGE_REGION", "auto")
    monkeypatch.setenv("STORAGE_ADDRESSING_STYLE", "virtual")
    monkeypatch.setenv("DALTON_CHAT_UPLOAD_STORAGE_ENDPOINT_URL", "http://minio:9000")
    monkeypatch.setenv("DALTON_CHAT_UPLOAD_STORAGE_BUCKET_NAME", "chat-uploads")
    monkeypatch.delenv("DALTON_CHAT_UPLOAD_STORAGE_ACCESS_KEY_ID", raising=False)
    monkeypatch.delenv("DALTON_CHAT_UPLOAD_STORAGE_SECRET_ACCESS_KEY", raising=False)
    monkeypatch.delenv("DALTON_ASR_STORAGE_BUCKET_NAME", raising=False)
    monkeypatch.delenv("S3_BUCKET_NAME", raising=False)
    monkeypatch.delenv("S3_ENDPOINT_URL", raising=False)

    fake_s3, state = _make_autospec_s3_client(buckets=set())
    boto_mock = create_autospec(boto3.session.Session().client, return_value=fake_s3)
    monkeypatch.setattr(minio_init.boto3, "client", boto_mock)

    assert minio_init.main() == 0

    # Built-in client uses MinIO endpoint, MinIO root creds, us-east-1, and path addressing (not R2's)
    boto_mock.assert_called_once()
    call_kw = boto_mock.call_args.kwargs
    assert call_kw["endpoint_url"] == "http://minio:9000"
    assert call_kw["aws_access_key_id"] == "minio-ak"
    assert call_kw["aws_secret_access_key"] == "minio-sk"
    assert call_kw["region_name"] == "us-east-1"
    assert call_kw["config"].s3["addressing_style"] == "path"

    # Only built-in auxiliary bucket is initialized; external main bucket is skipped with notice
    assert state["buckets"] == {"chat-uploads"}
    assert "corp-r2-main" not in state["buckets"]
    assert state["versioning"]["chat-uploads"] == "Enabled"
    sbr.verify_lifecycle_rules(
        state["lifecycle"]["chat-uploads"], role=sbr.ROLE_SECONDARY, key_prefix=""
    )
    fake_s3.put_bucket_policy.assert_not_called()
    out = capsys.readouterr().out
    assert "corp-r2-main" in out
    assert "https://acct.r2.cloudflarestorage.com" in out
    assert "skipping" in out.lower()


@pytest.mark.parametrize(
    ("case_name", "overrides", "expected_snippet"),
    [
        ("provider-oss", {"STORAGE_PROVIDER": "oss"}, "S3 兼容服务"),
        ("legacy-s3-bucket", {"S3_BUCKET_NAME": "old-bucket"}, "STORAGE_BUCKET_NAME"),
        ("legacy-s3-endpoint", {"S3_ENDPOINT_URL": "http://minio:9000"}, "STORAGE_ENDPOINT_URL"),
        ("empty-storage-bucket", {"STORAGE_PROVIDER": "s3", "STORAGE_BUCKET_NAME": ""}, "STORAGE_PROVIDER=none"),
        (
            "external-chat-aux",
            {"DALTON_CHAT_UPLOAD_STORAGE_ENDPOINT_URL": "https://s3.external.example"},
            "http://minio:9000",
        ),
        (
            "external-asr-aux",
            {
                "DALTON_ASR_STORAGE_BUCKET_NAME": "transcriptions",
                "DALTON_ASR_STORAGE_ENDPOINT_URL": "https://s3.external.example",
            },
            "http://minio:9000",
        ),
        (
            "same-bucket-main-chat",
            {"STORAGE_PROVIDER": "s3", "STORAGE_BUCKET_NAME": "chat-uploads"},
            "不同桶名",
        ),
        (
            "same-bucket-main-asr",
            {
                "STORAGE_PROVIDER": "s3",
                "STORAGE_BUCKET_NAME": "transcriptions",
                "DALTON_ASR_STORAGE_BUCKET_NAME": "transcriptions",
            },
            "不同桶名",
        ),
        (
            "external-main-missing-creds",
            {
                "STORAGE_PROVIDER": "s3",
                "STORAGE_ENDPOINT_URL": "https://acct.r2.cloudflarestorage.com",
                "STORAGE_BUCKET_NAME": "corp-r2-main",
            },
            "STORAGE_ACCESS_KEY_ID",
        ),
        (
            "external-main-missing-secret",
            {
                "STORAGE_PROVIDER": "s3",
                "STORAGE_ENDPOINT_URL": "https://acct.r2.cloudflarestorage.com",
                "STORAGE_BUCKET_NAME": "corp-r2-main",
                "STORAGE_ACCESS_KEY_ID": "r2-ak-only",
            },
            "STORAGE_SECRET_ACCESS_KEY",
        ),
    ],
)
def test_minio_init_rejects_unsupported_configurations_before_connecting(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    case_name: str,
    overrides: dict[str, str],
    expected_snippet: str,
) -> None:
    minio_init = _load_minio_init_module()
    monkeypatch.setenv("MINIO_ROOT_USER", "minio-ak")
    monkeypatch.setenv("MINIO_ROOT_PASSWORD", "minio-sk")
    monkeypatch.setenv("DALTON_CHAT_UPLOAD_STORAGE_ENDPOINT_URL", "http://minio:9000")
    monkeypatch.setenv("DALTON_CHAT_UPLOAD_STORAGE_BUCKET_NAME", "chat-uploads")
    monkeypatch.delenv("STORAGE_PROVIDER", raising=False)
    monkeypatch.delenv("STORAGE_ENDPOINT_URL", raising=False)
    monkeypatch.delenv("STORAGE_BUCKET_NAME", raising=False)
    monkeypatch.delenv("STORAGE_ACCESS_KEY_ID", raising=False)
    monkeypatch.delenv("STORAGE_SECRET_ACCESS_KEY", raising=False)
    monkeypatch.delenv("S3_BUCKET_NAME", raising=False)
    monkeypatch.delenv("S3_ENDPOINT_URL", raising=False)
    monkeypatch.delenv("DALTON_ASR_STORAGE_BUCKET_NAME", raising=False)
    monkeypatch.delenv("DALTON_ASR_STORAGE_ENDPOINT_URL", raising=False)
    for k, v in overrides.items():
        monkeypatch.setenv(k, v)

    boto_mock = create_autospec(boto3.session.Session().client)
    monkeypatch.setattr(minio_init.boto3, "client", boto_mock)

    rc = minio_init.main()
    assert rc == 1, f"{case_name} should return 1"
    boto_mock.assert_not_called()
    err = capsys.readouterr().err
    assert expected_snippet in err, f"{case_name}: stderr={err!r}"


def test_minio_init_sanitizes_raw_sdk_exceptions_in_apply_rules(
    capsys: pytest.CaptureFixture[str],
) -> None:
    minio_init = _load_minio_init_module()
    secret_body = "TOP-SECRET-XML-TOKEN-999"
    fake_s3, _state = _make_autospec_s3_client(buckets={"dalton-storage"})
    fake_s3.get_bucket_versioning.side_effect = ResponseParserError(
        f"<Secret>{secret_body}</Secret>"
    )
    rc = minio_init._apply_managed_bucket_rules(
        fake_s3,
        bucket="dalton-storage",
        role=sbr.ROLE_MAIN,
        key_prefix="",
        endpoint="http://minio:9000",
    )
    assert rc == 1
    err = capsys.readouterr().err
    assert "ResponseParserError" in err
    assert secret_body not in err


# ---------------------------------------------------------------------------
# Round 2 fixes: upgrade admin credentials, explicit empty bucket, Step 3 config
# ---------------------------------------------------------------------------


def test_minio_init_upgrade_uses_complete_minio_root_pair_when_chat_creds_scoped_to_chat_uploads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Codex High #1: Old Core .env has no STORAGE_* and chat credentials scoped ONLY to
    chat-uploads. During upgrade.sh (`compose run --rm minio-init`), minio_init MUST prefer
    the complete MINIO_ROOT_* admin pair to create default dalton-storage while chat runtime
    keeps its dedicated chat credentials."""
    minio_init = _load_minio_init_module()

    # Old .env had no STORAGE_*; new docker-compose.core.yml injects STORAGE_* defaults.
    monkeypatch.setenv("MINIO_ROOT_USER", "minio-admin")
    monkeypatch.setenv("MINIO_ROOT_PASSWORD", "minio-admin-secret")
    monkeypatch.setenv("DALTON_CHAT_UPLOAD_STORAGE_ENDPOINT_URL", "http://minio:9000")
    monkeypatch.setenv("DALTON_CHAT_UPLOAD_STORAGE_BUCKET_NAME", "chat-uploads")
    monkeypatch.setenv("DALTON_CHAT_UPLOAD_STORAGE_ACCESS_KEY_ID", "chat-only-ak")
    monkeypatch.setenv("DALTON_CHAT_UPLOAD_STORAGE_SECRET_ACCESS_KEY", "chat-only-sk")
    monkeypatch.setenv("STORAGE_PROVIDER", "s3")
    monkeypatch.setenv("STORAGE_ENDPOINT_URL", "http://minio:9000")
    monkeypatch.setenv("STORAGE_BUCKET_NAME", "dalton-storage")
    monkeypatch.delenv("STORAGE_ACCESS_KEY_ID", raising=False)
    monkeypatch.delenv("STORAGE_SECRET_ACCESS_KEY", raising=False)
    monkeypatch.delenv("DALTON_ASR_STORAGE_BUCKET_NAME", raising=False)
    monkeypatch.delenv("S3_BUCKET_NAME", raising=False)
    monkeypatch.delenv("S3_ENDPOINT_URL", raising=False)

    fake_s3, state = _make_autospec_s3_client(buckets={"chat-uploads"})
    orig_head = fake_s3.head_bucket.side_effect
    orig_create = fake_s3.create_bucket.side_effect
    seen_creds: list[tuple[str, str]] = []

    def _client_factory(*args: Any, **kwargs: Any) -> Any:
        ak = str(kwargs.get("aws_access_key_id") or "")
        sk = str(kwargs.get("aws_secret_access_key") or "")
        seen_creds.append((ak, sk))

        def _scoped_head(*, Bucket: str, **kw: Any) -> dict[str, Any]:
            if ak == "chat-only-ak" and Bucket != "chat-uploads":
                raise ClientError(
                    {"Error": {"Code": "AccessDenied", "Message": "Access Denied"}},
                    "HeadBucket",
                )
            return orig_head(Bucket=Bucket, **kw)

        def _scoped_create(*, Bucket: str, **kw: Any) -> dict[str, Any]:
            if ak == "chat-only-ak" and Bucket != "chat-uploads":
                raise ClientError(
                    {"Error": {"Code": "AccessDenied", "Message": "Access Denied"}},
                    "CreateBucket",
                )
            return orig_create(Bucket=Bucket, **kw)

        fake_s3.head_bucket.side_effect = _scoped_head
        fake_s3.create_bucket.side_effect = _scoped_create
        return fake_s3

    boto_mock = create_autospec(boto3.session.Session().client, side_effect=_client_factory)
    monkeypatch.setattr(minio_init.boto3, "client", boto_mock)

    assert minio_init.main() == 0
    assert seen_creds == [("minio-admin", "minio-admin-secret")]
    assert "dalton-storage" in state["created_buckets"]
    assert state["versioning"]["dalton-storage"] == "Enabled"
    assert state["versioning"]["chat-uploads"] == "Enabled"
    sbr.verify_lifecycle_rules(
        state["lifecycle"]["dalton-storage"], role=sbr.ROLE_MAIN, key_prefix=""
    )

    # Chat upload runtime STILL keeps its dedicated chat-only credentials (not MINIO_ROOT_*).
    compose = _load_compose_core()
    cmd = compose["services"]["backend"]["command"]
    prefix_script = cmd[2].replace("$$", "$").split("exec uv run", 1)[0]
    probe = subprocess.run(
        [
            "/bin/sh",
            "-c",
            prefix_script
            + '\nprintf "CHAT_AK=%s\\nCHAT_SK=%s\\nMAIN_AK=%s\\nMAIN_SK=%s\\n" '
            '"${DALTON_CHAT_UPLOAD_STORAGE_ACCESS_KEY_ID:-}" '
            '"${DALTON_CHAT_UPLOAD_STORAGE_SECRET_ACCESS_KEY:-}" '
            '"${STORAGE_ACCESS_KEY_ID:-}" "${STORAGE_SECRET_ACCESS_KEY:-}"\n',
        ],
        env={
            "PATH": os.environ["PATH"],
            "MINIO_ROOT_USER": "minio-admin",
            "MINIO_ROOT_PASSWORD": "minio-admin-secret",
            "DALTON_CHAT_UPLOAD_STORAGE_ACCESS_KEY_ID": "chat-only-ak",
            "DALTON_CHAT_UPLOAD_STORAGE_SECRET_ACCESS_KEY": "chat-only-sk",
            "STORAGE_ENDPOINT_URL": "http://minio:9000",
        },
        capture_output=True,
        text=True,
        check=True,
    )
    env_out = dict(line.split("=", 1) for line in probe.stdout.strip().splitlines())
    assert env_out == {
        "CHAT_AK": "chat-only-ak",
        "CHAT_SK": "chat-only-sk",
        "MAIN_AK": "minio-admin",
        "MAIN_SK": "minio-admin-secret",
    }

    # Incomplete MINIO_ROOT_* (missing password) falls back cleanly to complete chat pair (never mixes pairs).
    monkeypatch.setenv("MINIO_ROOT_PASSWORD", "")
    assert minio_init._resolve_builtin_minio_credentials(allow_storage_fallback=True) == (
        "chat-only-ak",
        "chat-only-sk",
    )


def test_standalone_storage_config_handles_core_overlay_defaults_and_rejections(
    tmp_path: Path,
) -> None:
    """Step 3: scripts/standalone/storage_config.py recognizes agent_config.core.yaml's
    empty provider, applies dalton-storage default with apply_compose_defaults=True, allows
    external S3 main + built-in aux, and rejects oss / S3_* / empty bucket / external aux."""
    from scripts.standalone import storage_config as standalone_sc

    work = tmp_path / "core-work"
    work.mkdir()
    (work / "agent_config.yaml").write_text('storage:\n  provider: "s3"\n', encoding="utf-8")
    (work / "agent_config.core.yaml").write_text('storage:\n  provider: ""\n', encoding="utf-8")

    # 1. Core YAML overlay `provider: ""` overrides base `"s3"` and delegates to env
    prov, found = standalone_sc.resolve_yaml_storage_provider(work, {"APP_ENV": "core"})
    assert found is True
    assert prov == ""

    # 2. Old Core .env without STORAGE_* + apply_compose_defaults=True -> defaults dalton-storage
    cfg_default = standalone_sc.resolve_effective_storage(
        {"MINIO_ROOT_USER": "ak", "MINIO_ROOT_PASSWORD": "sk"},
        work,
        apply_compose_defaults=True,
    )
    assert cfg_default["topology_ok"] is True
    assert cfg_default["targets"]["general"]["bucket"] == "dalton-storage"
    assert cfg_default["targets"]["general"]["endpoint"] == "http://minio:9000"
    assert cfg_default["targets"]["chat_upload"]["bucket"] == "chat-uploads"

    # 3. STORAGE_PROVIDER=none disables general target cleanly
    cfg_none = standalone_sc.resolve_effective_storage(
        {"MINIO_ROOT_USER": "ak", "MINIO_ROOT_PASSWORD": "sk", "STORAGE_PROVIDER": "none"},
        work,
        apply_compose_defaults=True,
    )
    assert cfg_none["topology_ok"] is True
    assert "general" not in cfg_none["targets"]
    assert cfg_none["targets"]["chat_upload"]["bucket"] == "chat-uploads"

    # 4. Hybrid topology (external S3 main + built-in aux) is allowed
    cfg_hybrid = standalone_sc.resolve_effective_storage(
        {
            "MINIO_ROOT_USER": "minio-ak",
            "MINIO_ROOT_PASSWORD": "minio-sk",
            "STORAGE_PROVIDER": "s3",
            "STORAGE_ENDPOINT_URL": "https://acct.r2.cloudflarestorage.com",
            "STORAGE_BUCKET_NAME": "corp-r2-main",
            "STORAGE_KEY_PREFIX": "prod",
            "STORAGE_ACCESS_KEY_ID": "r2-ak",
            "STORAGE_SECRET_ACCESS_KEY": "r2-sk",
            "DALTON_CHAT_UPLOAD_STORAGE_ENDPOINT_URL": "http://minio:9000",
            "DALTON_CHAT_UPLOAD_STORAGE_BUCKET_NAME": "chat-uploads",
        },
        work,
        apply_compose_defaults=True,
    )
    assert cfg_hybrid["topology_ok"] is True
    assert cfg_hybrid["hybrid_or_single_service_ok"] is True
    assert cfg_hybrid["targets"]["general"]["endpoint"] == "https://acct.r2.cloudflarestorage.com"
    assert cfg_hybrid["targets"]["general"]["bucket"] == "corp-r2-main"
    assert cfg_hybrid["targets"]["general"]["key_prefix"] == "prod/"
    assert cfg_hybrid["targets"]["chat_upload"]["endpoint"] == "http://minio:9000"

    # 5. CLI check-env rejects oss, S3_* aliases, explicit empty STORAGE_BUCKET_NAME="",
    #    external aux, and external main missing credentials
    for bad_name, env_body, expect_text in (
        ("oss", "STORAGE_PROVIDER=oss\nOSS_BUCKET_NAME=b\n", "S3 兼容服务"),
        ("s3-bucket-alias", "S3_BUCKET_NAME=old-b\n", "STORAGE_BUCKET_NAME"),
        ("s3-ep-alias", "S3_ENDPOINT_URL=http://minio:9000\n", "STORAGE_ENDPOINT_URL"),
        ("empty-bucket", 'STORAGE_PROVIDER=s3\nSTORAGE_BUCKET_NAME=""\n', "STORAGE_PROVIDER=none"),
        (
            "external-aux",
            "MINIO_ROOT_USER=ak\nMINIO_ROOT_PASSWORD=sk\n"
            "DALTON_CHAT_UPLOAD_STORAGE_ENDPOINT_URL=https://ext.s3.example\n",
            "http://minio:9000",
        ),
        (
            "ext-main-no-creds",
            "MINIO_ROOT_USER=ak\nMINIO_ROOT_PASSWORD=sk\n"
            "STORAGE_PROVIDER=s3\nSTORAGE_ENDPOINT_URL=https://ext.s3.example\n"
            "STORAGE_BUCKET_NAME=corp-main\n",
            "STORAGE_ACCESS_KEY_ID",
        ),
    ):
        env_p = tmp_path / f"bad-{bad_name}.env"
        env_p.write_text(env_body, encoding="utf-8")
        proc = subprocess.run(
            [
                os.environ.get("PYTHON", str(REPO_ROOT / ".venv/bin/python")),
                str(REPO_ROOT / "scripts/standalone/storage_config.py"),
                "check-env",
                "--env-file",
                str(env_p),
                "--work-dir",
                str(work),
                "--caller",
                "test",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 1, f"{bad_name}: unexpectedly succeeded"
        assert expect_text in proc.stderr, f"{bad_name}: stderr={proc.stderr!r}"


@pytest.mark.parametrize(
    ("raw_prefix", "expected_normalized"),
    [
        ("", ""),
        ("   ", ""),
        ("prod", "prod/"),
        ("staging/", "staging/"),
        ("prod//", "prod//"),
        ("a/b", "a/b/"),
        ("a//b/", "a//b/"),
    ],
)
def test_valid_storage_key_prefix_matches_runtime_at_all_entry_points(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    raw_prefix: str,
    expected_normalized: str,
) -> None:
    """Round 4 narrow fix item #2: init.sh, minio_init.py, and storage_config.py all follow
    runtime ``src/utils/storage/key_prefix.py:_load_key_prefix`` identically, accepting
    ``staging/`` and ``prod//`` without folding slashes."""
    from scripts.standalone import storage_config as standalone_sc
    from src.utils.storage import key_prefix as runtime_kp

    monkeypatch.setenv("STORAGE_KEY_PREFIX", raw_prefix)
    assert runtime_kp._load_key_prefix() == expected_normalized
    assert standalone_sc.normalize_storage_key_prefix(raw_prefix) == expected_normalized

    # 1. init.sh (with runtime key_prefix.py staged)
    inst, env = _stage_init_workspace(tmp_path, f"ok-prefix-{abs(hash(raw_prefix)) % 100000}")
    kp_dst = inst / "src/utils/storage/key_prefix.py"
    kp_dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(REPO_ROOT / "src/utils/storage/key_prefix.py", kp_dst)
    (inst / ".env").write_text(
        f'DOMAIN=localhost\nSTORAGE_PROVIDER=s3\nSTORAGE_KEY_PREFIX="{raw_prefix}"\n',
        encoding="utf-8",
    )
    res_init = _run_init(inst, env)
    assert res_init.returncode == 0, f"init.sh rejected valid prefix {raw_prefix!r}: {res_init.stderr}"

    # 2. minio_init.py (passes validation and applies exact runtime prefix to main bucket rules)
    minio_init = _load_minio_init_module()
    for var in (
        "S3_BUCKET_NAME",
        "S3_ENDPOINT_URL",
        "DALTON_ASR_STORAGE_BUCKET_NAME",
        "DALTON_ASR_STORAGE_ENDPOINT_URL",
        "DALTON_CHAT_UPLOAD_STORAGE_KEY_PREFIX",
    ):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("MINIO_ROOT_USER", "minio-admin")
    monkeypatch.setenv("MINIO_ROOT_PASSWORD", "minio-secret")
    monkeypatch.setenv("STORAGE_PROVIDER", "s3")
    monkeypatch.setenv("STORAGE_BUCKET_NAME", "dalton-storage")
    monkeypatch.setenv("STORAGE_ENDPOINT_URL", "http://minio:9000")
    monkeypatch.setenv("STORAGE_KEY_PREFIX", raw_prefix)
    fake_s3, state = _make_autospec_s3_client()
    boto_mock = create_autospec(boto3.session.Session().client, return_value=fake_s3)
    monkeypatch.setattr(minio_init.boto3, "client", boto_mock)
    assert minio_init.main() == 0
    main_policy = json.loads(state["policy"]["dalton-storage"])
    assert main_policy["Statement"][0]["Resource"] == [
        f"arn:aws:s3:::dalton-storage/{expected_normalized}avatars/*"
    ]

    # 3. storage_config.py check-env
    env_p = tmp_path / f"ok-prefix-{abs(hash(raw_prefix)) % 100000}.env"
    env_p.write_text(
        "MINIO_ROOT_USER=ak\nMINIO_ROOT_PASSWORD=sk\n"
        f'STORAGE_PROVIDER=s3\nSTORAGE_KEY_PREFIX="{raw_prefix}"\n',
        encoding="utf-8",
    )
    proc = subprocess.run(
        [
            os.environ.get("PYTHON", str(REPO_ROOT / ".venv/bin/python")),
            str(REPO_ROOT / "scripts/standalone/storage_config.py"),
            "check-env",
            "--env-file",
            str(env_p),
            "--work-dir",
            str(REPO_ROOT),
            "--caller",
            "test",
            "--json",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"check-env rejected valid prefix {raw_prefix!r}: {proc.stderr}"
    parsed = json.loads(proc.stdout)
    assert parsed["targets"]["general"]["key_prefix"] == expected_normalized


@pytest.mark.parametrize("bad_prefix", ["/prod", "/prod/", "/", "../staging", "a/../b", ".."])
def test_runtime_invalid_storage_key_prefix_rejected_at_all_entry_points(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    bad_prefix: str,
) -> None:
    """Round 4 narrow fix item #2: only runtime-invalid prefixes (leading '/' or '..' segment)
    are rejected at init.sh, minio-init, and storage_config.py check-env, matching
    ``src/utils/storage/key_prefix.py:_load_key_prefix``."""
    from src.utils.storage import key_prefix as runtime_kp

    monkeypatch.setenv("STORAGE_KEY_PREFIX", bad_prefix)
    with pytest.raises(ValueError, match="must be a relative path"):
        runtime_kp._load_key_prefix()

    # 1a. init.sh with repo key_prefix.py present
    inst, env = _stage_init_workspace(tmp_path, f"bad-prefix-{abs(hash(bad_prefix)) % 100000}")
    kp_dst = inst / "src/utils/storage/key_prefix.py"
    kp_dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(REPO_ROOT / "src/utils/storage/key_prefix.py", kp_dst)
    (inst / ".env").write_text(
        f'DOMAIN=localhost\nSTORAGE_PROVIDER=s3\nSTORAGE_KEY_PREFIX="{bad_prefix}"\n',
        encoding="utf-8",
    )
    res_init = _run_init(inst, env)
    assert res_init.returncode != 0, f"init.sh accepted {bad_prefix!r}"
    assert "must be a relative path" in res_init.stderr

    # 1b. init.sh minimal staging (bash fallback)
    inst_min, env_min = _stage_init_workspace(tmp_path, f"bad-prefix-min-{abs(hash(bad_prefix)) % 100000}")
    (inst_min / ".env").write_text(
        f'DOMAIN=localhost\nSTORAGE_PROVIDER=s3\nSTORAGE_KEY_PREFIX="{bad_prefix}"\n',
        encoding="utf-8",
    )
    res_min = _run_init(inst_min, env_min)
    assert res_min.returncode != 0, f"init.sh (minimal) accepted {bad_prefix!r}"
    assert "must be a relative path" in res_min.stderr

    # 2. minio_init.py (rejected before connecting to MinIO)
    minio_init = _load_minio_init_module()
    for var in (
        "S3_BUCKET_NAME",
        "S3_ENDPOINT_URL",
        "DALTON_ASR_STORAGE_BUCKET_NAME",
        "DALTON_ASR_STORAGE_ENDPOINT_URL",
        "STORAGE_ENDPOINT_URL",
        "STORAGE_BUCKET_NAME",
    ):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("MINIO_ROOT_USER", "minio-admin")
    monkeypatch.setenv("MINIO_ROOT_PASSWORD", "minio-secret")
    monkeypatch.setenv("STORAGE_PROVIDER", "s3")
    monkeypatch.setenv("STORAGE_BUCKET_NAME", "dalton-storage")
    monkeypatch.setenv("STORAGE_ENDPOINT_URL", "http://minio:9000")
    monkeypatch.setenv("STORAGE_KEY_PREFIX", bad_prefix)
    boto_mock = create_autospec(boto3.session.Session().client)
    monkeypatch.setattr(minio_init.boto3, "client", boto_mock)
    assert minio_init.main() == 1
    boto_mock.assert_not_called()
    assert "must be a relative path" in capsys.readouterr().err

    # 3. storage_config.py check-env
    env_p = tmp_path / f"prefix-{abs(hash(bad_prefix)) % 100000}.env"
    env_p.write_text(
        "MINIO_ROOT_USER=ak\nMINIO_ROOT_PASSWORD=sk\n"
        f'STORAGE_PROVIDER=s3\nSTORAGE_KEY_PREFIX="{bad_prefix}"\n',
        encoding="utf-8",
    )
    proc = subprocess.run(
        [
            os.environ.get("PYTHON", str(REPO_ROOT / ".venv/bin/python")),
            str(REPO_ROOT / "scripts/standalone/storage_config.py"),
            "check-env",
            "--env-file",
            str(env_p),
            "--work-dir",
            str(REPO_ROOT),
            "--caller",
            "test",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 1
    assert "must be a relative path" in proc.stderr


def test_double_slash_prefix_preserved_across_backup_compare_restore_and_reconcile() -> None:
    """Round 4 narrow fix item #2: ``prod//`` is never folded into ``prod/`` across backup,
    compare-backup, external emptiness check, and storage_refs reconcile."""
    from scripts.standalone import consistent_backup as standalone_cb
    from scripts.standalone import storage_config as standalone_sc
    from src.dalton import consistent_backup as dalton_cb
    from src.dalton import storage_refs

    base_env = {
        "MINIO_ROOT_USER": "minio-ak",
        "MINIO_ROOT_PASSWORD": "minio-sk",
        "STORAGE_PROVIDER": "s3",
        "STORAGE_ENDPOINT_URL": "https://acct.r2.cloudflarestorage.com",
        "STORAGE_BUCKET_NAME": "corp-r2-main",
        "STORAGE_ACCESS_KEY_ID": "r2-ak",
        "STORAGE_SECRET_ACCESS_KEY": "r2-sk",
        "DALTON_CHAT_UPLOAD_STORAGE_ENDPOINT_URL": "http://minio:9000",
        "DALTON_CHAT_UPLOAD_STORAGE_BUCKET_NAME": "chat-uploads",
    }

    # 1. Backup spec & manifest preserve "prod//" verbatim
    env_dbl = {**base_env, "STORAGE_KEY_PREFIX": "prod//"}
    specs = standalone_cb.resolve_standalone_bucket_specs(
        env=env_dbl,
        client_factory=lambda **_kw: object(),
    )
    main_spec = next(s for s in specs if "main" in s.roles)
    assert main_spec.key_prefix == "prod//"
    mf_extra = standalone_cb._standalone_manifest_extra(specs, env_dbl)
    assert mf_extra["targets"]["general"]["key_prefix"] == "prod//"

    # 2. list_all_object_versions / list_all_current_objects pass Prefix="prod//" (not "prod/")
    seen_prefixes: list[str] = []

    class _PrefixProbeS3:
        def head_bucket(self, **_kw: Any) -> dict[str, Any]:
            return {}

        def list_object_versions(self, **kw: Any) -> dict[str, Any]:
            seen_prefixes.append(str(kw.get("Prefix") or ""))
            return {"Versions": [], "DeleteMarkers": [], "IsTruncated": False}

        def list_objects_v2(self, **kw: Any) -> dict[str, Any]:
            seen_prefixes.append(str(kw.get("Prefix") or ""))
            return {"Contents": [], "IsTruncated": False}

    probe = _PrefixProbeS3()
    dalton_cb.list_all_object_versions(probe, "corp-r2-main", prefix="prod//")
    dalton_cb.list_all_current_objects(probe, "corp-r2-main", prefix="prod//")
    ext_cfg = standalone_cb.resolve_external_main_storage_config(env_dbl)
    assert ext_cfg is not None and ext_cfg["key_prefix"] == "prod//"
    ok, _ = standalone_cb.check_external_main_bucket_empty(
        probe,
        bucket="corp-r2-main",
        key_prefix=ext_cfg["key_prefix"],
    )
    assert ok is True
    assert seen_prefixes == ["prod//", "prod//", "prod//"]

    # 3. compare-backup rejects prod/ -> prod// mismatch, accepts prod <-> prod/ and prod// <-> prod//
    cfg_dbl = standalone_sc.resolve_effective_storage(env_dbl, REPO_ROOT, apply_compose_defaults=True)
    cfg_single = standalone_sc.resolve_effective_storage(
        {**base_env, "STORAGE_KEY_PREFIX": "prod"}, REPO_ROOT, apply_compose_defaults=True
    )
    cfg_single_slash = standalone_sc.resolve_effective_storage(
        {**base_env, "STORAGE_KEY_PREFIX": "prod/"}, REPO_ROOT, apply_compose_defaults=True
    )
    manifest_single = {
        "targets": {
            "general": {
                "endpoint": "https://acct.r2.cloudflarestorage.com",
                "bucket": "corp-r2-main",
                "key_prefix": "prod/",
            },
            "chat_upload": {
                "endpoint": "http://minio:9000",
                "bucket": "chat-uploads",
                "key_prefix": "",
            },
        }
    }
    manifest_legacy_no_slash = {
        "targets": {
            "general": {
                "endpoint": "https://acct.r2.cloudflarestorage.com",
                "bucket": "corp-r2-main",
                "key_prefix": "prod",
            },
            "chat_upload": {
                "endpoint": "http://minio:9000",
                "bucket": "chat-uploads",
                "key_prefix": "",
            },
        }
    }
    manifest_dbl = {
        "targets": {
            "general": {
                "endpoint": "https://acct.r2.cloudflarestorage.com",
                "bucket": "corp-r2-main",
                "key_prefix": "prod//",
            },
            "chat_upload": {
                "endpoint": "http://minio:9000",
                "bucket": "chat-uploads",
                "key_prefix": "",
            },
        }
    }
    mismatches_single_to_dbl = standalone_sc.compare_backup_with_target(cfg_dbl, manifest_single, None)
    assert any("general key_prefix mismatch" in m and "'prod/'" in m and "'prod//'" in m for m in mismatches_single_to_dbl)
    mismatches_dbl_to_single = standalone_sc.compare_backup_with_target(cfg_single, manifest_dbl, None)
    assert any("general key_prefix mismatch" in m and "'prod//'" in m and "'prod/'" in m for m in mismatches_dbl_to_single)
    assert standalone_sc.compare_backup_with_target(cfg_dbl, manifest_dbl, None) == []
    assert standalone_sc.compare_backup_with_target(cfg_single, manifest_single, None) == []
    assert standalone_sc.compare_backup_with_target(cfg_single_slash, manifest_legacy_no_slash, None) == []

    # 4. storage_refs reconcile resolves "prod//" and maps logical keys to "prod//blobs/..."
    targets_dbl = storage_refs.resolve_bucket_targets_from_env(env_dbl)
    assert targets_dbl["main"] == ("corp-r2-main", "prod//")
    assert storage_refs._apply_bucket_prefix("blobs/u1/abc", targets_dbl["main"][1]) == "prod//blobs/u1/abc"
    inv = storage_refs.SnapshotRefInventory(
        references=[
            storage_refs.ObjectReference(
                consumer="workspace_file_blobs",
                bucket_role="main",
                row_id="u1:abc",
                object_key="blobs/u1/abc",
                expected_sha256="a" * 64,
                expected_size=5,
            ),
        ]
    )
    rep_wrong = storage_refs.reconcile_inventory_against_manifest(
        inv,
        [{"bucket": "corp-r2-main", "key": "prod/blobs/u1/abc", "size": 5, "archived_sha256": "a" * 64}],
        bucket_targets=targets_dbl,
    )
    assert not rep_wrong.ok
    rep_right = storage_refs.reconcile_inventory_against_manifest(
        inv,
        [{"bucket": "corp-r2-main", "key": "prod//blobs/u1/abc", "size": 5, "archived_sha256": "a" * 64}],
        bucket_targets=targets_dbl,
    )
    assert rep_right.ok


def test_compare_backup_and_one_off_ops_apply_builtin_chat_credential_fallback(
    tmp_path: Path,
) -> None:
    """Round 3 narrow fix item #4: when target only sets MINIO_ROOT_* and leaves chat
    upload keys empty (no ASR), compare-backup via Compose config JSON and one-off ops
    helpers resolve chat_upload via built-in credential fallback identically to backend."""
    from scripts.standalone import consistent_backup as standalone_cb
    from scripts.standalone import storage_config as standalone_sc

    compose_json = tmp_path / "compose-config.json"
    compose_json.write_text(
        json.dumps(
            {
                "services": {
                    "backend": {
                        "environment": {
                            "APP_ENV": "core",
                            "MINIO_ROOT_USER": "minio-admin",
                            "MINIO_ROOT_PASSWORD": "minio-secret",
                            "STORAGE_PROVIDER": "s3",
                            "STORAGE_ENDPOINT_URL": "http://minio:9000",
                            "STORAGE_BUCKET_NAME": "dalton-storage",
                            "DALTON_CHAT_UPLOAD_STORAGE_ENDPOINT_URL": "http://minio:9000",
                            "DALTON_CHAT_UPLOAD_STORAGE_BUCKET_NAME": "chat-uploads",
                            "DALTON_CHAT_UPLOAD_STORAGE_ACCESS_KEY_ID": "",
                            "DALTON_CHAT_UPLOAD_STORAGE_SECRET_ACCESS_KEY": "",
                        }
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    old_inline_manifest = tmp_path / "minio-manifest.json"
    old_inline_manifest.write_text(
        json.dumps(
            {
                "primary_bucket": "chat-uploads",
                "primary_key_prefix": "",
                "targets": {
                    "chat_upload": {
                        "endpoint": "http://minio:9000",
                        "bucket": "chat-uploads",
                        "key_prefix": "",
                    }
                },
            }
        ),
        encoding="utf-8",
    )

    # 1. compare-backup succeeds (does NOT report chat_upload as unconfigured)
    proc = subprocess.run(
        [
            os.environ.get("PYTHON", str(REPO_ROOT / ".venv/bin/python")),
            str(REPO_ROOT / "scripts/standalone/storage_config.py"),
            "compare-backup",
            "--compose-config-json",
            str(compose_json),
            "--service",
            "backend",
            "--work-dir",
            str(REPO_ROOT),
            "--minio-manifest",
            str(old_inline_manifest),
            "--caller",
            "restore",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr!r}"

    # 2. Direct resolve_effective_storage(..., apply_compose_defaults=False) resolves chat_upload
    #    ONLY for built-in http://minio:9000, not for external endpoints.
    cfg_builtin = standalone_sc.resolve_effective_storage(
        {
            "MINIO_ROOT_USER": "minio-admin",
            "MINIO_ROOT_PASSWORD": "minio-secret",
            "DALTON_CHAT_UPLOAD_STORAGE_ENDPOINT_URL": "http://minio:9000",
            "DALTON_CHAT_UPLOAD_STORAGE_BUCKET_NAME": "chat-uploads",
        },
        REPO_ROOT,
        apply_compose_defaults=False,
    )
    assert cfg_builtin["targets"]["chat_upload"]["bucket"] == "chat-uploads"
    assert cfg_builtin["targets"]["chat_upload"]["endpoint"] == "http://minio:9000"

    cfg_no_creds = standalone_sc.resolve_effective_storage(
        {
            "DALTON_CHAT_UPLOAD_STORAGE_ENDPOINT_URL": "http://minio:9000",
            "DALTON_CHAT_UPLOAD_STORAGE_BUCKET_NAME": "chat-uploads",
        },
        REPO_ROOT,
        apply_compose_defaults=False,
    )
    assert "chat_upload" not in cfg_no_creds["targets"]

    # 3. One-off ops helper resolves chat_upload bucket even when ASR is also configured
    env_with_asr = {
        "MINIO_ROOT_USER": "minio-admin",
        "MINIO_ROOT_PASSWORD": "minio-secret",
        "DALTON_CHAT_UPLOAD_STORAGE_ENDPOINT_URL": "http://minio:9000",
        "DALTON_CHAT_UPLOAD_STORAGE_BUCKET_NAME": "chat-uploads",
        "DALTON_ASR_STORAGE_ENDPOINT_URL": "http://minio:9000",
        "DALTON_ASR_STORAGE_BUCKET_NAME": "transcriptions",
    }
    captured_clients: list[dict[str, Any]] = []

    def _rec_factory(**kw: Any) -> Any:
        captured_clients.append(dict(kw))
        return object()

    specs = standalone_cb.resolve_standalone_bucket_specs(
        env=env_with_asr,
        client_factory=_rec_factory,
    )
    assert {(s.bucket, s.roles) for s in specs} == {
        ("chat-uploads", ("chat_upload",)),
        ("transcriptions", ("asr",)),
    }
    assert all(c["access_key"] == "minio-admin" and c["secret_key"] == "minio-secret" for c in captured_clients)


# ---------------------------------------------------------------------------
# Step 4: upgrade.sh ENV_UNSET_ARGS refresh, DEPLOY doc, and b6 scenario helpers
# ---------------------------------------------------------------------------


def test_step4_upgrade_refreshes_env_unset_args_for_newly_added_storage_vars(tmp_path: Path) -> None:
    """Upgrading from a pre-Batch-3 compose file without STORAGE_* must isolate new compose vars from shell env."""
    work_dir = tmp_path / "work"
    release_dir = tmp_path / "release"
    fake_bin = tmp_path / "bin"
    for d in (work_dir, release_dir, fake_bin):
        d.mkdir(parents=True)

    (work_dir / ".env").write_text(
        "\n".join(
            [
                "DB_HOST=postgres",
                "DB_USER=postgres",
                "DB_NAME=postgres",
                "DOMAIN=localhost",
                "DALTON_TLS_MODE=loopback",
                "DALTON_EDGE_PORT=8088",
                "DALTON_BACKEND_IMAGE=dalton-core-backend:local",
                "DALTON_EDGE_IMAGE=dalton-core-edge:local",
                "MINIO_ROOT_USER=root-ak",
                "MINIO_ROOT_PASSWORD=root-sk",
                "DALTON_CHAT_UPLOAD_STORAGE_BUCKET_NAME=chat-uploads",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    for d, has_storage in ((work_dir, False), (release_dir, True)):
        (d / "scripts/standalone").mkdir(parents=True, exist_ok=True)
        (d / "deploy/standalone").mkdir(parents=True, exist_ok=True)
        (d / "migrations/versions").mkdir(parents=True, exist_ok=True)
        (d / "src/dalton/migrations/versions").mkdir(parents=True, exist_ok=True)
        (d / "docker-compose.yml").write_text("services: {}\n", encoding="utf-8")
        if has_storage:
            (d / "docker-compose.core.yml").write_text(
                "services:\n"
                "  minio-init:\n"
                "    environment:\n"
                "      STORAGE_PROVIDER: ${STORAGE_PROVIDER:-s3}\n"
                "      STORAGE_BUCKET_NAME: ${STORAGE_BUCKET_NAME-dalton-storage}\n",
                encoding="utf-8",
            )
        else:
            (d / "docker-compose.core.yml").write_text(
                "services:\n"
                "  minio-init:\n"
                "    environment:\n"
                "      DALTON_CHAT_UPLOAD_STORAGE_BUCKET_NAME: ${DALTON_CHAT_UPLOAD_STORAGE_BUCKET_NAME:-chat-uploads}\n",
                encoding="utf-8",
            )
        (d / "scripts/standalone/migrate.sh").write_text("#!/bin/bash\nexit 0\n", encoding="utf-8")
        (d / "scripts/standalone/restore.sh").write_text("#!/bin/bash\nexit 0\n", encoding="utf-8")
        (d / "deploy/standalone/Caddyfile").write_text(":80 {}\n", encoding="utf-8")
        backup_sh = d / "scripts/standalone/backup.sh"
        backup_sh.write_text(
            "#!/bin/bash\n"
            "set -euo pipefail\n"
            'out_dir=""\n'
            'while [[ $# -gt 0 ]]; do\n'
            '  case "$1" in\n'
            '    --output-dir) out_dir="$2"; shift 2 ;;\n'
            "    *) shift ;;\n"
            "  esac\n"
            "done\n"
            'bdir="${out_dir}/backup-pre"\n'
            'mkdir -p "$bdir"\n'
            "printf 'Backup directory : %s\\n' \"$bdir\"\n",
            encoding="utf-8",
        )
        backup_sh.chmod(0o755)
        (d / "migrations/versions/148_base.py").write_text(
            'revision = "148"\ndown_revision = None\n', encoding="utf-8"
        )
        (d / "src/dalton/migrations/versions/d069_base.py").write_text(
            'revision = "d069"\ndown_revision = None\n', encoding="utf-8"
        )

    env_capture = tmp_path / "minio_init_env.txt"
    fake_docker = fake_bin / "docker"
    fake_docker.write_text(
        f"""#!/bin/bash
set -euo pipefail
if [[ "${{1:-}}" == "tag" ]]; then exit 0; fi
if [[ "${{1:-}}" == "compose" ]]; then
  shift
  while [[ $# -gt 0 ]]; do
    case "$1" in
      -p|-f|--env-file|--project-directory) shift 2 ;;
      *) break ;;
    esac
  done
  sub="${{1:-}}"
  shift || true
  case "$sub" in
    config) printf 'postgres\\nredis\\nbackend\\ncrawler\\nedge\\n'; exit 0 ;;
    images) echo "img1234"; exit 0 ;;
    stop|build|up) exit 0 ;;
    ps) printf 'postgres\\nredis\\nbackend\\ncrawler\\nedge\\n'; exit 0 ;;
    run)
      for arg in "$@"; do
        if [[ "$arg" == "minio-init" ]]; then
          printf 'STORAGE_PROVIDER=%s\\nSTORAGE_BUCKET_NAME=%s\\n' "${{STORAGE_PROVIDER-<UNSET>}}" "${{STORAGE_BUCKET_NAME-<UNSET>}}" > "{env_capture}"
          exit 0
        fi
      done
      exit 0
      ;;
    exec)
      cmd_str="$*"
      if [[ "$cmd_str" == *"src.server.ops.drain"* ]]; then exit 3; fi
      if [[ "$cmd_str" == *"pg_stat_activity"* ]]; then echo "0"; exit 0; fi
      if [[ "$cmd_str" == *"alembic_version_dalton"* ]]; then echo "d069"; exit 0; fi
      if [[ "$cmd_str" == *"alembic_version"* ]]; then echo "148"; exit 0; fi
      if [[ "$cmd_str" == *"COUNTS|"* ]]; then echo "COUNTS|0|0|0|0|0"; exit 0; fi
      exit 0
      ;;
  esac
fi
exit 0
""",
        encoding="utf-8",
    )
    fake_docker.chmod(0o755)
    fake_curl = fake_bin / "curl"
    fake_curl.write_text("#!/bin/bash\nexit 0\n", encoding="utf-8")
    fake_curl.chmod(0o755)

    env = {
        **os.environ,
        "PATH": f"{fake_bin}:{os.environ['PATH']}",
        "STORAGE_PROVIDER": "none",
        "STORAGE_BUCKET_NAME": "poison-shell-bucket",
        "DALTON_POST_UPGRADE_HEALTH_RETRIES": "1",
        "DALTON_POST_UPGRADE_HEALTH_SLEEP_S": "0",
    }
    proc = subprocess.run(
        [
            "bash",
            str(REPO_ROOT / "scripts/standalone/upgrade.sh"),
            "--work-dir",
            str(work_dir),
            "--release-dir",
            str(release_dir),
            "--skip-build",
        ],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"upgrade.sh failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    captured = env_capture.read_text(encoding="utf-8")
    assert "STORAGE_PROVIDER=<UNSET>" in captured, f"Shell STORAGE_PROVIDER leaked into minio-init: {captured!r}"
    assert "STORAGE_BUCKET_NAME=<UNSET>" in captured, f"Shell STORAGE_BUCKET_NAME leaked into minio-init: {captured!r}"


def test_step4_b6_storage_scenario_helpers_and_deploy_doc(tmp_path: Path) -> None:
    """Offline check for b6 Batch 3 storage scenario helpers and STANDALONE-DEPLOY.md updates."""
    spec = importlib.util.spec_from_file_location(
        "b6_step4_check_mod", REPO_ROOT / "tests/standalone/checks/b6_tls_backup_upgrade.py"
    )
    assert spec is not None and spec.loader is not None
    b6 = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(b6)

    # 1. CLI parser handles default (CI), each scenario independently, and all-storage
    assert b6._parse_cli_args([]).scenario == ""
    for name in ("dual-bucket", "inline-upgrade", "external-main", "all-storage"):
        parsed = b6._parse_cli_args(["--scenario", name])
        assert parsed.scenario == name
    assert b6.STORAGE_SCENARIO_PREFIX == "dalton-b6s4-"

    # 2. Legacy compose downgrade helper cleanly transforms the real docker-compose.core.yml
    staged_compose = tmp_path / "docker-compose.core.yml"
    shutil.copy2(REPO_ROOT / "docker-compose.core.yml", staged_compose)
    b6._make_legacy_inline_compose_core(staged_compose)
    downgraded = staged_compose.read_text(encoding="utf-8")
    assert "${DALTON_MINIO_MEM_LIMIT:-512m}" in downgraded
    assert "${STORAGE_PROVIDER:-s3}" not in downgraded
    assert "${STORAGE_BUCKET_NAME-dalton-storage}" not in downgraded
    assert "_storage_ep=" not in downgraded

    # 3. _remove_env_keys strips STORAGE_* while preserving MINIO_ROOT_* and chat upload settings
    stripped = b6._remove_env_keys(
        "MINIO_ROOT_USER=ak\nSTORAGE_PROVIDER=s3\nSTORAGE_BUCKET_NAME=dalton-storage\n"
        "DALTON_CHAT_UPLOAD_STORAGE_BUCKET_NAME=chat-uploads\n",
        b6._LEGACY_STRIP_STORAGE_KEYS,
    )
    assert stripped.splitlines() == [
        "MINIO_ROOT_USER=ak",
        "DALTON_CHAT_UPLOAD_STORAGE_BUCKET_NAME=chat-uploads",
    ]

    # 4. STANDALONE-DEPLOY.md reflects default dalton-storage, STORAGE_PROVIDER=none, external S3 + staging/,
    #    prefix-only empty restore, and removal of obsolete docker cp workaround
    doc = (REPO_ROOT / "docs/dalton/dev-guide/STANDALONE-DEPLOY.md").read_text(encoding="utf-8")
    assert "dalton-storage" in doc
    assert "STORAGE_PROVIDER=none" in doc
    assert "STORAGE_KEY_PREFIX=staging/" in doc
    assert "当前 `STORAGE_KEY_PREFIX` 前缀下为空" in doc
    assert 'docker cp "$C:$SRC"' not in doc
