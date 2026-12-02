#!/usr/bin/env python3
"""Idempotent one-shot bucket initialization for Standalone Core built-in MinIO.

Applies unified bucket policy, versioning (Enabled), and per-role lifecycle rules
via ``src.dalton.storage_bucket_rules.apply_bucket_rules``:
- Built-in auxiliary buckets (``chat-uploads`` and optional transcription bucket)
  receive ``ROLE_SECONDARY`` (strictly private, versioning Enabled, 7-day
  ``<prefix>transcriptions/`` expiration, 30-day noncurrent expiration, and
  expired delete-marker cleanup).
- Built-in enabled main bucket (default ``dalton-storage``) receives ``ROLE_MAIN``
  (anonymous ``s3:GetObject`` on current versions of ``<prefix>avatars/*`` only,
  versioning Enabled, 2-day ``<prefix>uploads/`` expiration, 30-day noncurrent
  expiration, and expired delete-marker cleanup).
- External S3-compatible main buckets are skipped with an informational notice so
  bucket policy, versioning, and lifecycle remain managed on the external service.
- Unsupported Standalone Core layouts (``STORAGE_PROVIDER=oss``, legacy aliases
  ``S3_BUCKET_NAME`` / ``S3_ENDPOINT_URL``, empty ``STORAGE_BUCKET_NAME=""``,
  external auxiliary buckets, or main/auxiliary bucket name collisions) fail fast.
"""

from __future__ import annotations

import os
from pathlib import Path
import sys
from urllib.parse import urlsplit, urlunsplit

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError

_REPO_ROOT = Path(__file__).resolve().parents[2]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

try:
    from src.dalton.storage_bucket_rules import (
        BucketRuleError,
        BucketRuleVerificationError,
        ROLE_MAIN,
        ROLE_SECONDARY,
        RULE_ID_TRANSCRIPTION_AUDIO_EXPIRE,
        apply_bucket_rules,
        merge_lifecycle_rules,
        normalize_key_prefix,
        normalize_storage_key_prefix,
        verify_lifecycle_rules,
    )
except ImportError:
    from dalton.storage_bucket_rules import (  # type: ignore[no-redef]
        BucketRuleError,
        BucketRuleVerificationError,
        ROLE_MAIN,
        ROLE_SECONDARY,
        RULE_ID_TRANSCRIPTION_AUDIO_EXPIRE,
        apply_bucket_rules,
        merge_lifecycle_rules,
        normalize_key_prefix,
        normalize_storage_key_prefix,
        verify_lifecycle_rules,
    )

BUILTIN_MINIO_ENDPOINT = "http://minio:9000"
CORE_DEFAULT_MAIN_BUCKET = "dalton-storage"
CORE_ALLOWED_PROVIDERS = frozenset({"s3", "none"})


def _env(primary: str, *fallbacks: str, default: str = "") -> str:
    for key in (primary, *fallbacks):
        val = (os.getenv(key) or "").strip()
        if val:
            return val
    return default


def _resolve_builtin_minio_credentials(*, allow_storage_fallback: bool) -> tuple[str, str]:
    """Return the highest-priority complete (access_key, secret_key) pair for built-in MinIO.

    Prefers the complete ``MINIO_ROOT_USER`` / ``MINIO_ROOT_PASSWORD`` admin pair so
    bucket creation and rule application succeed even when dedicated chat upload
    credentials are scoped solely to ``chat-uploads``. Falls back to the complete
    ``DALTON_CHAT_UPLOAD_STORAGE_*`` pair, and (only when main storage also targets
    built-in MinIO) the complete ``STORAGE_*`` pair.
    """
    candidates = [
        ("MINIO_ROOT_USER", "MINIO_ROOT_PASSWORD"),
        (
            "DALTON_CHAT_UPLOAD_STORAGE_ACCESS_KEY_ID",
            "DALTON_CHAT_UPLOAD_STORAGE_SECRET_ACCESS_KEY",
        ),
    ]
    if allow_storage_fallback:
        candidates.append(("STORAGE_ACCESS_KEY_ID", "STORAGE_SECRET_ACCESS_KEY"))
    for ak_key, sk_key in candidates:
        ak = (os.getenv(ak_key) or "").strip()
        sk = (os.getenv(sk_key) or "").strip()
        if ak and sk:
            return ak, sk
    return "", ""


def _normalize_endpoint(url: str | None) -> str:
    raw = (url or "").strip().rstrip("/")
    if not raw:
        return ""
    try:
        has_scheme = "://" in raw
        parts = urlsplit(raw if has_scheme else f"//{raw}")
        if parts.hostname is not None:
            host = parts.hostname.lower()
            if ":" in host and not host.startswith("["):
                host = f"[{host}]"
            port = parts.port
            netloc = f"{host}:{port}" if port is not None else host
            path = parts.path.rstrip("/") if not (parts.query or parts.fragment) else parts.path
            if has_scheme:
                return urlunsplit((parts.scheme.lower(), netloc, path, parts.query, parts.fragment))
            return urlunsplit(("", netloc, path, parts.query, parts.fragment)).lstrip("/")
    except Exception:
        pass
    return raw.lower()


def _format_sdk_error(exc: BaseException, *, operation: str) -> str:
    """Format an S3/Botocore exception using safe metadata only (never raw SDK text/body)."""
    parts = [f"op={operation}", f"type={type(exc).__name__}"]
    resp = getattr(exc, "response", None)
    if isinstance(resp, dict):
        err = resp.get("Error")
        if isinstance(err, dict):
            code = str(err.get("Code") or "").strip()
            if code:
                parts.append(f"code={code}")
        meta = resp.get("ResponseMetadata")
        if isinstance(meta, dict):
            http_status = meta.get("HTTPStatusCode")
            if http_status is not None and str(http_status).strip():
                parts.append(f"http_status={http_status}")
            req_id = str(meta.get("RequestId") or "").strip()
            if req_id:
                parts.append(f"request_id={req_id}")
    return ", ".join(parts)


def _ensure_bucket_exists(
    client: object,
    *,
    bucket: str,
    region: str,
    endpoint: str,
) -> int:
    try:
        client.head_bucket(Bucket=bucket)  # type: ignore[attr-defined]
        print(f"[minio-init] Bucket '{bucket}' already exists at {endpoint}.", flush=True)
        return 0
    except ClientError as exc:
        code = str(exc.response.get("Error", {}).get("Code", ""))
        status = int(exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode", 0) or 0)
        if code in ("404", "NoSuchBucket", "NotFound") or status == 404:
            create_kwargs: dict[str, object] = {"Bucket": bucket}
            if region and region != "us-east-1":
                create_kwargs["CreateBucketConfiguration"] = {"LocationConstraint": region}
            try:
                client.create_bucket(**create_kwargs)  # type: ignore[attr-defined]
            except Exception as create_exc:
                print(
                    f"[minio-init] ERROR creating bucket '{bucket}': "
                    f"{_format_sdk_error(create_exc, operation='CreateBucket')}",
                    file=sys.stderr,
                )
                return 1
            print(f"[minio-init] Created bucket '{bucket}' at {endpoint}.", flush=True)
            return 0
        print(
            f"[minio-init] ERROR checking bucket '{bucket}': "
            f"{_format_sdk_error(exc, operation='HeadBucket')}",
            file=sys.stderr,
        )
        return 1
    except Exception as exc:
        print(
            f"[minio-init] ERROR checking bucket '{bucket}': "
            f"{_format_sdk_error(exc, operation='HeadBucket')}",
            file=sys.stderr,
        )
        return 1


def _apply_managed_bucket_rules(
    client: object,
    *,
    bucket: str,
    role: str,
    key_prefix: str,
    endpoint: str,
    uploads_expire_days: int = 2,
) -> int:
    """Apply and read-back verify policy, versioning, and lifecycle rules for ``role``."""
    try:
        res = apply_bucket_rules(
            client,
            bucket=bucket,
            role=role,
            key_prefix=key_prefix,
            uploads_expire_days=uploads_expire_days,
        )
    except BucketRuleError as exc:
        print(
            f"[minio-init] ERROR applying {role} rules on '{bucket}': {exc}",
            file=sys.stderr,
        )
        return 1
    except Exception as exc:
        print(
            f"[minio-init] ERROR applying {role} rules on '{bucket}': "
            f"{_format_sdk_error(exc, operation='ApplyBucketRules')}",
            file=sys.stderr,
        )
        return 1

    print(
        f"[minio-init] Verified {res.role} rules on bucket '{res.bucket}' "
        f"(prefix='{res.key_prefix}', versioning={res.versioning_status}, "
        f"rules={','.join(res.managed_rule_ids)}) at {endpoint}.",
        flush=True,
    )
    return 0


def _ensure_secondary_lifecycle(
    client: object,
    *,
    bucket: str,
    key_prefix: str,
    endpoint: str,
) -> int:
    """Apply and read-back verify managed secondary lifecycle rules on ``bucket``."""
    prefix = normalize_key_prefix(key_prefix)
    try:
        resp = client.get_bucket_lifecycle_configuration(Bucket=bucket)  # type: ignore[attr-defined]
    except ClientError as exc:
        code = str(exc.response.get("Error", {}).get("Code", ""))
        if code in ("NoSuchLifecycleConfiguration", "404"):
            resp = {}
        else:
            print(
                f"[minio-init] ERROR reading lifecycle rules on '{bucket}': "
                f"{_format_sdk_error(exc, operation='GetBucketLifecycleConfiguration')}",
                file=sys.stderr,
            )
            return 1
    except Exception as exc:
        print(
            f"[minio-init] ERROR reading lifecycle rules on '{bucket}': "
            f"{_format_sdk_error(exc, operation='GetBucketLifecycleConfiguration')}",
            file=sys.stderr,
        )
        return 1

    existing_rules = (
        list(resp.get("Rules"))
        if isinstance(resp, dict) and isinstance(resp.get("Rules"), list)
        else []
    )
    merged_rules, _preserved, _removed = merge_lifecycle_rules(
        existing_rules,
        role=ROLE_SECONDARY,
        key_prefix=prefix,
    )
    try:
        client.put_bucket_lifecycle_configuration(  # type: ignore[attr-defined]
            Bucket=bucket,
            LifecycleConfiguration={"Rules": merged_rules},
        )
    except Exception as exc:
        print(
            f"[minio-init] ERROR setting lifecycle rules on '{bucket}': "
            f"{_format_sdk_error(exc, operation='PutBucketLifecycleConfiguration')}",
            file=sys.stderr,
        )
        return 1

    try:
        verify_resp = client.get_bucket_lifecycle_configuration(Bucket=bucket)  # type: ignore[attr-defined]
    except Exception as exc:
        print(
            f"[minio-init] ERROR verifying lifecycle rules on '{bucket}': "
            f"{_format_sdk_error(exc, operation='GetBucketLifecycleConfiguration')}",
            file=sys.stderr,
        )
        return 1

    if isinstance(verify_resp, dict):
        actual_rules = (
            list(verify_resp.get("Rules"))
            if isinstance(verify_resp.get("Rules"), list)
            else []
        )
        try:
            verify_lifecycle_rules(
                actual_rules,
                role=ROLE_SECONDARY,
                key_prefix=prefix,
            )
        except BucketRuleVerificationError as exc:
            print(
                f"[minio-init] ERROR lifecycle verification failed on '{bucket}': {exc}",
                file=sys.stderr,
            )
            return 1

    print(
        f"[minio-init] Verified secondary lifecycle rules (including '{RULE_ID_TRANSCRIPTION_AUDIO_EXPIRE}') "
        f"on bucket '{bucket}' (prefix='{prefix}') at {endpoint}.",
        flush=True,
    )
    return 0


def main() -> int:
    # 1. Reject deprecated S3_* aliases in Standalone Core.
    for legacy_key, std_key in (
        ("S3_BUCKET_NAME", "STORAGE_BUCKET_NAME"),
        ("S3_ENDPOINT_URL", "STORAGE_ENDPOINT_URL"),
    ):
        if legacy_key in os.environ:
            print(
                f"[minio-init] ERROR: 核心安装请改用标准变量 {std_key} 替代旧别名 {legacy_key}"
                f"（关闭主存储请设 STORAGE_PROVIDER=none 并移除 {legacy_key}）。",
                file=sys.stderr,
            )
            return 1

    # 2. Validate auxiliary endpoints stay on built-in MinIO (http://minio:9000).
    raw_chat_ep = (os.getenv("DALTON_CHAT_UPLOAD_STORAGE_ENDPOINT_URL") or "").strip()
    endpoint = _normalize_endpoint(raw_chat_ep or BUILTIN_MINIO_ENDPOINT)
    if endpoint != BUILTIN_MINIO_ENDPOINT:
        print(
            "[minio-init] ERROR: 核心安装辅桶仅支持内置 MinIO（http://minio:9000），"
            f"当前 DALTON_CHAT_UPLOAD_STORAGE_ENDPOINT_URL='{raw_chat_ep}'；请改回 http://minio:9000。",
            file=sys.stderr,
        )
        return 1

    chat_bucket = _env("DALTON_CHAT_UPLOAD_STORAGE_BUCKET_NAME", default="chat-uploads")
    if not chat_bucket:
        print("[minio-init] ERROR: chat upload bucket name is empty.", file=sys.stderr)
        return 1

    asr_bucket = _env("DALTON_ASR_STORAGE_BUCKET_NAME")
    raw_asr_ep = (os.getenv("DALTON_ASR_STORAGE_ENDPOINT_URL") or "").strip()
    asr_endpoint = _normalize_endpoint(raw_asr_ep or BUILTIN_MINIO_ENDPOINT)
    if (asr_bucket or raw_asr_ep) and asr_endpoint != BUILTIN_MINIO_ENDPOINT:
        print(
            "[minio-init] ERROR: 核心安装辅桶仅支持内置 MinIO（http://minio:9000），"
            f"当前 DALTON_ASR_STORAGE_ENDPOINT_URL='{raw_asr_ep}'；请改回 http://minio:9000。",
            file=sys.stderr,
        )
        return 1

    # 3. Validate main-storage provider, key prefix, bucket name, and endpoint topology.
    try:
        storage_key_prefix = normalize_storage_key_prefix(os.getenv("STORAGE_KEY_PREFIX"))
    except ValueError as exc:
        print(f"[minio-init] ERROR: {exc}", file=sys.stderr)
        return 1

    raw_provider = (os.getenv("STORAGE_PROVIDER") or "").strip()
    storage_provider = raw_provider.lower()
    if storage_provider and storage_provider not in CORE_ALLOWED_PROVIDERS:
        print(
            "[minio-init] ERROR: 核心安装的主存储请用 S3 兼容服务（内置 MinIO 或外部 S3），"
            f"当前 STORAGE_PROVIDER='{raw_provider}'；请改设为 STORAGE_PROVIDER=s3 或 STORAGE_PROVIDER=none。",
            file=sys.stderr,
        )
        return 1

    storage_bucket = ""
    if storage_provider != "none":
        if "STORAGE_BUCKET_NAME" in os.environ:
            storage_bucket = (os.environ.get("STORAGE_BUCKET_NAME") or "").strip()
            if not storage_bucket:
                print(
                    "[minio-init] ERROR: 核心安装检测到空串 STORAGE_BUCKET_NAME；"
                    "关闭主存储请设 STORAGE_PROVIDER=none 并移除该空赋值，"
                    "启用主存储请填写非空 STORAGE_BUCKET_NAME（默认 dalton-storage）。",
                    file=sys.stderr,
                )
                return 1
        elif storage_provider == "s3":
            storage_bucket = CORE_DEFAULT_MAIN_BUCKET

    storage_endpoint = BUILTIN_MINIO_ENDPOINT
    main_is_builtin = True
    if storage_bucket:
        if storage_bucket == chat_bucket:
            print(
                f"[minio-init] ERROR: 主桶 STORAGE_BUCKET_NAME='{storage_bucket}' 与聊天辅桶 "
                f"DALTON_CHAT_UPLOAD_STORAGE_BUCKET_NAME='{chat_bucket}' 同名；请为主桶和辅桶配置不同桶名"
                "（默认主桶 dalton-storage、辅桶 chat-uploads）。",
                file=sys.stderr,
            )
            return 1
        if asr_bucket and storage_bucket == asr_bucket:
            print(
                f"[minio-init] ERROR: 主桶 STORAGE_BUCKET_NAME='{storage_bucket}' 与转写辅桶 "
                f"DALTON_ASR_STORAGE_BUCKET_NAME='{asr_bucket}' 同名；请为主桶和辅桶配置不同桶名"
                "（默认主桶 dalton-storage、转写桶 transcriptions）。",
                file=sys.stderr,
            )
            return 1
        raw_storage_ep = (os.getenv("STORAGE_ENDPOINT_URL") or "").strip()
        storage_endpoint = _normalize_endpoint(raw_storage_ep or BUILTIN_MINIO_ENDPOINT)
        main_is_builtin = storage_endpoint == BUILTIN_MINIO_ENDPOINT
        if not main_is_builtin:
            ext_ak = (os.getenv("STORAGE_ACCESS_KEY_ID") or "").strip()
            ext_sk = (os.getenv("STORAGE_SECRET_ACCESS_KEY") or "").strip()
            if not ext_ak or not ext_sk:
                print(
                    f"[minio-init] ERROR: 主桶指向外部 S3 兼容端点 '{raw_storage_ep}' 时，"
                    "请在 .env 显式填写 STORAGE_ACCESS_KEY_ID 与 STORAGE_SECRET_ACCESS_KEY；"
                    "改用内置 MinIO 请设 STORAGE_ENDPOINT_URL=http://minio:9000。",
                    file=sys.stderr,
                )
                return 1

    uploads_expire_days = 2
    if storage_bucket and main_is_builtin:
        raw_days = (os.getenv("DALTON_UPLOADS_EXPIRE_DAYS") or "").strip()
        if raw_days:
            try:
                uploads_expire_days = int(raw_days)
            except ValueError:
                print(
                    f"[minio-init] ERROR: DALTON_UPLOADS_EXPIRE_DAYS='{raw_days}' must be 1 or 2.",
                    file=sys.stderr,
                )
                return 1

    # 4. Build S3 client strictly for built-in MinIO (prefer complete MINIO_ROOT_* admin pair;
    #    never fall back to external main credentials).
    access_key, secret_key = _resolve_builtin_minio_credentials(
        allow_storage_fallback=main_is_builtin
    )

    if not access_key or not secret_key:
        print(
            "[minio-init] ERROR: MinIO credentials are missing "
            "(set MINIO_ROOT_USER / MINIO_ROOT_PASSWORD or DALTON_CHAT_UPLOAD_STORAGE_*).",
            file=sys.stderr,
        )
        return 1

    region = _env("DALTON_CHAT_UPLOAD_STORAGE_REGION", default="us-east-1")
    addressing_style = _env("DALTON_CHAT_UPLOAD_STORAGE_ADDRESSING_STYLE", default="path").lower()

    client = boto3.client(
        "s3",
        endpoint_url=endpoint,
        aws_access_key_id=access_key,
        aws_secret_access_key=secret_key,
        region_name=region,
        config=Config(
            signature_version="s3v4",
            s3={"addressing_style": addressing_style},
            connect_timeout=5,
            read_timeout=15,
            retries={"max_attempts": 5, "mode": "standard"},
        ),
    )

    initialized_buckets: set[str] = set()
    applied_secondary: set[tuple[str, str]] = set()

    # 5. Built-in chat-uploads auxiliary bucket -> ROLE_SECONDARY.
    rc = _ensure_bucket_exists(client, bucket=chat_bucket, region=region, endpoint=endpoint)
    if rc != 0:
        return rc
    initialized_buckets.add(chat_bucket)

    chat_prefix = (os.getenv("DALTON_CHAT_UPLOAD_STORAGE_KEY_PREFIX") or "").strip()
    rc = _apply_managed_bucket_rules(
        client,
        bucket=chat_bucket,
        role=ROLE_SECONDARY,
        key_prefix=chat_prefix,
        endpoint=endpoint,
    )
    if rc != 0:
        return rc
    applied_secondary.add((chat_bucket, normalize_key_prefix(chat_prefix)))

    # 6. Main bucket -> ROLE_MAIN on built-in MinIO, or skip when disabled / external.
    if storage_provider == "none":
        print(
            "[minio-init] STORAGE_PROVIDER=none; skipping main bucket initialization.",
            flush=True,
        )
    elif storage_bucket:
        if not main_is_builtin:
            print(
                f"[minio-init] Main bucket '{storage_bucket}' uses external S3 endpoint "
                f"'{storage_endpoint}'; skipping bucket creation and rule application "
                "(manage bucket policy, versioning, and lifecycle on the external S3 service).",
                flush=True,
            )
        else:
            storage_region = _env("STORAGE_REGION", default=region)
            rc = _ensure_bucket_exists(
                client,
                bucket=storage_bucket,
                region=storage_region,
                endpoint=storage_endpoint,
            )
            if rc != 0:
                return rc
            initialized_buckets.add(storage_bucket)

            rc = _apply_managed_bucket_rules(
                client,
                bucket=storage_bucket,
                role=ROLE_MAIN,
                key_prefix=storage_key_prefix,
                endpoint=storage_endpoint,
                uploads_expire_days=uploads_expire_days,
            )
            if rc != 0:
                return rc

    # 7. Optional built-in transcription auxiliary bucket -> ROLE_SECONDARY.
    if asr_bucket:
        if asr_bucket not in initialized_buckets:
            asr_region = _env("DALTON_ASR_STORAGE_REGION", default=region)
            rc = _ensure_bucket_exists(
                client,
                bucket=asr_bucket,
                region=asr_region,
                endpoint=asr_endpoint,
            )
            if rc != 0:
                return rc
            initialized_buckets.add(asr_bucket)

        asr_prefix = (os.getenv("DALTON_ASR_STORAGE_KEY_PREFIX") or "").strip()
        asr_key = (asr_bucket, normalize_key_prefix(asr_prefix))
        if asr_key not in applied_secondary:
            rc = _apply_managed_bucket_rules(
                client,
                bucket=asr_bucket,
                role=ROLE_SECONDARY,
                key_prefix=asr_prefix,
                endpoint=asr_endpoint,
            )
            if rc != 0:
                return rc
            applied_secondary.add(asr_key)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
