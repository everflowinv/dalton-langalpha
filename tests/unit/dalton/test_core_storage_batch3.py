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
        "STORAGE_BUCKET_NAME": "${STORAGE_BUCKET_NAME:-dalton-storage}",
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
    # Main credentials stay empty in .env so switching to external S3 never leaks MINIO_ROOT_*
    assert parsed.get("STORAGE_ACCESS_KEY_ID", "") == ""
    assert parsed.get("STORAGE_SECRET_ACCESS_KEY", "") == ""
    assert parsed["MINIO_ROOT_USER"] != ""
    assert parsed["MINIO_ROOT_PASSWORD"] != ""


def test_init_sh_accepts_storage_provider_none_and_external_s3_main_bucket(tmp_path: Path) -> None:
    # 1. STORAGE_PROVIDER=none stays inline-only without error
    inst_none, env = _stage_init_workspace(tmp_path, "provider-none")
    (inst_none / ".env").write_text(
        "DOMAIN=localhost\nSTORAGE_PROVIDER=none\n",
        encoding="utf-8",
    )
    res_none = _run_init(inst_none, env)
    assert res_none.returncode == 0, f"stdout={res_none.stdout}\nstderr={res_none.stderr}"
    parsed_none = _parse_env_lines(inst_none / ".env")
    assert parsed_none["STORAGE_PROVIDER"] == "none"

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
