"""Unit tests for the backup & restore pre-migration hotfix pack (Items 1-3).

Covers:
1. ``scripts/dalton/ops/prod/backup.sh`` + ``backup_lib.py`` Docker Compose dotenv
   parsing (no direct ``source .env``): unquoted values with spaces, quotes,
   inline comments, ``export`` prefix, blank lines, allowlist-only export, and
   non-zero failure with line number and zero leaked values on syntax error.
2. ``verify-restored-refs --backup-set`` allowing ``expired_by_rule_objects`` to
   overlap with archived ``manifest['objects']`` (treated as expired / allowed
   absent in target bucket, while still rejecting foreign tampered entries and
   non-expired missing objects).
3. ``verify-restored-refs --refs-json`` requiring every expired item declared in
   ``--refs-json`` (``expired_by_rule_objects`` and ``skipped_expired``) to be
   registered in the backup set's own ``expired_by_rule_objects`` metadata.

All test doubles use ``create_autospec``.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any
from unittest.mock import create_autospec

import pytest

from scripts.dalton.ops import backup_lib
from scripts.dalton.ops.prod import local_backup_set
from src.dalton import consistent_backup, storage_bucket_rules, storage_refs

REPO_ROOT = Path(__file__).resolve().parents[3]
PROD_BACKUP_SH = REPO_ROOT / "scripts/dalton/ops/prod/backup.sh"


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class _S3ClientContract:
    def list_objects_v2(
        self, *, Bucket: str, Prefix: str = "", **kwargs: Any
    ) -> dict[str, Any]: ...


def _make_autospec_target_s3(objects_by_bucket: dict[str, dict[str, bytes]]) -> Any:
    client = create_autospec(_S3ClientContract, instance=True)

    def _list_v2(*, Bucket: str, Prefix: str = "", **_kw: Any) -> dict[str, Any]:
        contents = []
        for k, data in sorted(objects_by_bucket.get(Bucket, {}).items()):
            if Prefix and not k.startswith(Prefix):
                continue
            contents.append({"Key": k, "Size": len(data)})
        return {"Contents": contents, "IsTruncated": False}

    client.list_objects_v2.side_effect = _list_v2
    return client


# ---------------------------------------------------------------------------
# Item 1: Docker Compose-compatible dotenv parsing & backup.sh allowlist export
# ---------------------------------------------------------------------------


def test_backup_dotenv_parser_handles_spaces_quotes_comments_export_and_blank_lines(
    tmp_path: Path,
) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text(
        "\n"
        "   # Full-line comment\n"
        "\n"
        "SEC_USER_AGENT=Everflow Research ops@example.com\n"
        "DB_HOST=127.0.0.1 # inline comment after unquoted value\n"
        "export DB_PORT=5432   # export prefix + inline comment\n"
        "DB_NAME=my spaced db name   # unquoted spaces + trailing comment\n"
        "DB_PASSWORD=p@ss#notcomment\n"
        "STORAGE_PROVIDER=\"s3\" # double-quoted + comment\n"
        "STORAGE_BUCKET_NAME='dalton-main # kept inside single quotes' # comment\n"
        "SINGLE_ESCAPED_QUOTE='it\\'s ok'\n"
        "PUBLIC_APP_URL=https://dalton.example.com\n"
        "STORAGE_PUBLIC_URL_BASE=${PUBLIC_APP_URL}/storage\n"
        "BARE_DOLLAR_VAR=$PUBLIC_APP_URL/bare\n"
        "DEFAULT_INTERP_VAR=${UNSET_DALTON_VAR_TEST_ONLY:-fallback-val}\n"
        "MINIO_ROOT_PASSWORD='raw $NOT_EXPANDED \\n literal'\n"
        'export DALTON_ASR_STORAGE_BUCKET_NAME="dalton-asr"\n'
        'ESCAPED_DQ="line1\\nline2 \\"quoted\\""\n'
        "EMPTY_VAL=\n"
        "UNRELATED_SECRET=must-not-be-exported-value\n",
        encoding="utf-8",
    )

    all_parsed = backup_lib.parse_dotenv_file(env_file)
    assert all_parsed["SEC_USER_AGENT"] == "Everflow Research ops@example.com"
    assert all_parsed["DB_HOST"] == "127.0.0.1"
    assert all_parsed["DB_PORT"] == "5432"
    assert all_parsed["DB_NAME"] == "my spaced db name"
    assert all_parsed["DB_PASSWORD"] == "p@ss#notcomment"
    assert all_parsed["STORAGE_PROVIDER"] == "s3"
    assert all_parsed["STORAGE_BUCKET_NAME"] == "dalton-main # kept inside single quotes"
    # python-dotenv unescapes \' inside single quotes
    assert all_parsed["SINGLE_ESCAPED_QUOTE"] == "it's ok"
    # python-dotenv interpolates ${VAR} and ${VAR:-default}, keeping bare $VAR literal
    assert all_parsed["STORAGE_PUBLIC_URL_BASE"] == "https://dalton.example.com/storage"
    assert all_parsed["BARE_DOLLAR_VAR"] == "$PUBLIC_APP_URL/bare"
    assert all_parsed["DEFAULT_INTERP_VAR"] == "fallback-val"
    assert all_parsed["MINIO_ROOT_PASSWORD"] == "raw $NOT_EXPANDED \\n literal"
    assert all_parsed["DALTON_ASR_STORAGE_BUCKET_NAME"] == "dalton-asr"
    assert all_parsed["ESCAPED_DQ"] == 'line1\nline2 "quoted"'
    assert all_parsed["EMPTY_VAL"] == ""

    filtered = backup_lib.parse_dotenv_file(
        env_file,
        allow_keys=("DB_HOST", "DB_NAME", "STORAGE_PUBLIC_URL_BASE"),
    )
    assert filtered == {
        "DB_HOST": "127.0.0.1",
        "DB_NAME": "my spaced db name",
        "STORAGE_PUBLIC_URL_BASE": "https://dalton.example.com/storage",
    }
    assert "UNRELATED_SECRET" not in filtered
    assert "SEC_USER_AGENT" not in filtered


@pytest.mark.parametrize(
    ("case_name", "content", "expected_line", "secret_sentinel"),
    [
        (
            "missing_equals",
            "DB_HOST=127.0.0.1\n\nBROKEN_LINE_SECRET_VAL_111111\n",
            3,
            "BROKEN_LINE_SECRET_VAL_111111",
        ),
        (
            "invalid_key_name",
            "# ok\n123_BAD_KEY=SUPER_SECRET_222222\n",
            2,
            "SUPER_SECRET_222222",
        ),
        (
            "unterminated_double_quote",
            'DB_HOST=127.0.0.1\nDB_PASSWORD="UNCLOSED_SECRET_333333\nDB_PORT=5432\n',
            2,
            "UNCLOSED_SECRET_333333",
        ),
        (
            "unterminated_single_quote",
            "DB_HOST=127.0.0.1\n# comment\nMINIO_ROOT_PASSWORD='UNCLOSED_SINGLE_444444\n",
            3,
            "UNCLOSED_SINGLE_444444",
        ),
        (
            "trailing_garbage_after_quote",
            'DB_HOST=127.0.0.1\nDB_PASSWORD="SECRET_555555" trailing_junk\n',
            2,
            "SECRET_555555",
        ),
        (
            "colon_separator_rejected_by_python_dotenv",
            "DB_HOST=127.0.0.1\n\nDB_PASSWORD: COLON_SECRET_666666\n",
            3,
            "COLON_SECRET_666666",
        ),
    ],
)
def test_backup_dotenv_parser_fails_with_line_number_and_never_prints_values(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    case_name: str,
    content: str,
    expected_line: int,
    secret_sentinel: str,
) -> None:
    env_file = tmp_path / f"{case_name}.env"
    env_file.write_text(content, encoding="utf-8")

    with pytest.raises(backup_lib.DotenvParseError) as exc_info:
        backup_lib.parse_dotenv_file(env_file)
    assert exc_info.value.line_number == expected_line
    assert f"line {expected_line}" in str(exc_info.value)
    assert secret_sentinel not in str(exc_info.value)

    rc = backup_lib.main(
        ["export-dotenv", "--env-file", str(env_file), "--allow-key", "DB_HOST"]
    )
    assert rc != 0
    captured = capsys.readouterr()
    assert captured.out == ""
    assert f"line {expected_line}" in captured.err
    assert secret_sentinel not in captured.err


def test_backup_sh_exports_allowlisted_dotenv_keys_and_fails_loud_on_parse_error(
    tmp_path: Path,
) -> None:
    """End-to-end test of scripts/dalton/ops/prod/backup.sh dotenv loading under macOS bash."""
    # Mirror the minimal directory layout expected by scripts/dalton/ops/prod/backup.sh
    fake_repo = tmp_path / "repo"
    ops_dir = fake_repo / "scripts" / "dalton" / "ops"
    prod_dir = ops_dir / "prod"
    prod_dir.mkdir(parents=True)

    shutil.copy2(PROD_BACKUP_SH, prod_dir / "backup.sh")
    shutil.copy2(REPO_ROOT / "scripts/dalton/ops/backup_lib.py", ops_dir / "backup_lib.py")
    shutil.copy2(
        REPO_ROOT / "scripts/dalton/ops/prod/offsite_sync.py",
        prod_dir / "offsite_sync.py",
    )

    # Confirm backup.sh no longer uses `source "${REPO_ROOT}/.env"`
    backup_sh_text = (prod_dir / "backup.sh").read_text(encoding="utf-8")
    assert 'source "${REPO_ROOT}/.env"' not in backup_sh_text

    captured_env_file = tmp_path / "captured_env.json"
    dump_file = tmp_path / "fake.dump"
    dump_file.write_bytes(b"PGDMP-TEST")

    # Stub local_backup_set.py that dumps selected env vars seen by the child process
    stub_local_backup = prod_dir / "local_backup_set.py"
    stub_local_backup.write_text(
        f"""#!/usr/bin/env python3
import json, os
from pathlib import Path

keys = [
    "DB_HOST",
    "DB_USER",
    "DB_PASSWORD",
    "STORAGE_PROVIDER",
    "STORAGE_BUCKET_NAME",
    "STORAGE_PUBLIC_URL_BASE",
    "DALTON_ASR_STORAGE_BUCKET_NAME",
    "SEC_USER_AGENT",
    "GEMINI_API_KEY",
]
Path({str(captured_env_file)!r}).write_text(
    json.dumps({{k: os.environ.get(k) for k in keys}}, sort_keys=True),
    encoding="utf-8",
)
print(json.dumps({{"dump_path": {str(dump_file)!r}, "backup_set_id": "20261128-030000"}}))
""",
        encoding="utf-8",
    )
    stub_local_backup.chmod(0o755)

    # 1. Valid `.env` including unquoted value with spaces (the exact 2026-11-28 prod incident)
    (fake_repo / ".env").write_text(
        "\n"
        "# Production-style .env\n"
        "SEC_USER_AGENT=Everflow Research ops@example.com\n"
        "DB_HOST=127.0.0.1 # comment\n"
        "export DB_USER='dalton user'\n"
        "DB_PASSWORD='p@ss#word $literal $(echo nope)'\n"
        'STORAGE_PROVIDER="s3" # comment\n'
        "STORAGE_BUCKET_NAME=dalton-main\n"
        "PUBLIC_APP_URL=https://dalton.example.com\n"
        "STORAGE_PUBLIC_URL_BASE=${PUBLIC_APP_URL}/storage\n"
        "DALTON_ASR_STORAGE_BUCKET_NAME=dalton-asr\n"
        "GEMINI_API_KEY=gemini-secret-not-for-backup\n",
        encoding="utf-8",
    )

    backups_root = tmp_path / "backups"
    (backups_root / ".tmp").mkdir(parents=True)
    detail_log = tmp_path / "detail.log"

    base_env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(tmp_path),
        "PYTHONPATH": str(REPO_ROOT),
        "DALTON_REPO_ROOT": str(fake_repo),
        "DALTON_REPO_PYTHON": sys.executable,
        "DALTON_BACKUP_ROOT": str(backups_root),
        "DALTON_BACKUP_DETAIL_LOG": str(detail_log),
        "DALTON_PG_BACKUP_NEXT_ID_FILE": str(tmp_path / "next-id"),
        "DALTON_PG_BACKUP_ACTIVE_ID_FILE": str(tmp_path / "active-id"),
    }

    ok_proc = subprocess.run(
        ["/bin/bash", str(prod_dir / "backup.sh"), "--tag", "daily", "--skip-mount-check"],
        env=base_env,
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    assert ok_proc.returncode == 0, f"stdout={ok_proc.stdout}\nstderr={ok_proc.stderr}"
    assert " ok " in ok_proc.stdout
    seen = json.loads(captured_env_file.read_text(encoding="utf-8"))
    assert seen["DB_HOST"] == "127.0.0.1"
    assert seen["DB_USER"] == "dalton user"
    assert seen["DB_PASSWORD"] == "p@ss#word $literal $(echo nope)"
    assert seen["STORAGE_PROVIDER"] == "s3"
    assert seen["STORAGE_BUCKET_NAME"] == "dalton-main"
    assert seen["STORAGE_PUBLIC_URL_BASE"] == "https://dalton.example.com/storage"
    assert seen["DALTON_ASR_STORAGE_BUCKET_NAME"] == "dalton-asr"
    # Non-backup keys must NOT be exported into backup process env
    assert seen["SEC_USER_AGENT"] is None
    assert seen["GEMINI_API_KEY"] is None

    # 2. Malformed `.env` -> backup.sh MUST exit non-zero, print line number, never print secret
    secret_val = "ULTRA_SECRET_TOKEN_NEVER_PRINT_777888"
    (fake_repo / ".env").write_text(
        "DB_HOST=127.0.0.1\n"
        "# line 2\n"
        "STORAGE_PROVIDER=s3\n"
        f'DB_PASSWORD="{secret_val}\n',
        encoding="utf-8",
    )
    fail_proc = subprocess.run(
        ["/bin/bash", str(prod_dir / "backup.sh"), "--tag", "daily", "--skip-mount-check"],
        env=base_env,
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    assert fail_proc.returncode != 0
    combined = fail_proc.stdout + "\n" + fail_proc.stderr
    assert "line 4" in combined
    assert secret_val not in combined


# ---------------------------------------------------------------------------
# Item 2: verify-restored-refs --backup-set allows expired overlap with objects
# ---------------------------------------------------------------------------


def _publish_test_backup_set(
    tmp_path: Path,
    *,
    objects: list[tuple[str, str, bytes]],
    expired_by_rule: list[storage_refs.ExpiredByRuleObject],
    backup_set_id: str = "20261128-060000",
) -> local_backup_set.PublishedBackupSet:
    backups_root = tmp_path / f"backups-{backup_set_id}"
    pool_dir = backups_root / "minio-mirror" / "objects"
    records: list[consistent_backup.ArchivedObjectRecord] = []
    for bucket, key, payload in objects:
        digest = _sha(payload)
        obj_file = pool_dir / digest[:2] / digest
        obj_file.parent.mkdir(parents=True, exist_ok=True)
        obj_file.write_bytes(payload)
        records.append(
            consistent_backup.ArchivedObjectRecord(
                bucket=bucket,
                key=key,
                version_id=None,
                size=len(payload),
                archived_sha256=digest,
            )
        )
    staged_dump = backups_root / ".tmp" / "pg.dump"
    staged_dump.parent.mkdir(parents=True, exist_ok=True)
    staged_dump.write_bytes(b"PGDMP")
    return local_backup_set.publish_local_backup_set(
        backups_root=backups_root,
        backup_set_id=backup_set_id,
        tag="daily",
        snapshot_id=f"snap-{backup_set_id}",
        staged_dump_path=staged_dump,
        manifest_objects=records,
        asr_summary=None,
        reconcile_ok=True,
        expired_by_rule_objects=expired_by_rule,
    )


def _clear_storage_env_and_set_aux(monkeypatch: pytest.MonkeyPatch) -> None:
    for k in (
        "STORAGE_PROVIDER",
        "STORAGE_ENDPOINT_URL",
        "STORAGE_BUCKET_NAME",
        "S3_ENDPOINT_URL",
        "S3_BUCKET_NAME",
        "STORAGE_KEY_PREFIX",
        "DALTON_CHAT_UPLOAD_STORAGE_ENDPOINT_URL",
        "DALTON_CHAT_UPLOAD_STORAGE_BUCKET_NAME",
        "DALTON_CHAT_UPLOAD_STORAGE_KEY_PREFIX",
        "DALTON_ASR_STORAGE_KEY_PREFIX",
    ):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("DALTON_ASR_STORAGE_ENDPOINT_URL", "http://127.0.0.1:9000")
    monkeypatch.setenv("DALTON_ASR_STORAGE_BUCKET_NAME", "dalton-asr")


def test_verify_restored_refs_backup_set_allows_expired_audio_also_in_manifest_objects(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Item 2: Valid backup set with an expired audio present in BOTH manifest['objects']
    and expired_by_rule_objects MUST NOT be rejected as foreign; treated as expired/may-be-absent."""
    _clear_storage_env_and_set_aux(monkeypatch)

    live_audio = b"recent-asr-audio"
    expired_still_archived_audio = b"old-asr-audio-still-in-minio-at-backup-time"
    key_live = "transcriptions/ws1/job-live/source/live.m4a"
    key_exp = "transcriptions/ws1/job-exp/source/old.m4a"

    published = _publish_test_backup_set(
        tmp_path,
        objects=[
            ("dalton-asr", key_live, live_audio),
            ("dalton-asr", key_exp, expired_still_archived_audio),
        ],
        expired_by_rule=[
            storage_refs.ExpiredByRuleObject(
                bucket="dalton-asr",
                key=key_exp,
                consumer="dalton_transcription_jobs",
                rule_id=storage_bucket_rules.RULE_ID_TRANSCRIPTION_AUDIO_EXPIRE,
                row_id="job-exp",
            )
        ],
    )

    asr_dir = tmp_path / "asr-dir"
    for jid in ("job-live", "job-exp"):
        jd = asr_dir / jid
        jd.mkdir(parents=True)
        (jd / "state.json").write_text(json.dumps({"status": "succeeded"}), encoding="utf-8")
        (jd / "result.json").write_text(json.dumps({"text": "ok"}), encoding="utf-8")

    # References inventory including both jobs (simulating skip_expired_asr=False on restore)
    inv_both = storage_refs.SnapshotRefInventory(
        references=[
            storage_refs.ObjectReference(
                consumer="dalton_transcription_jobs",
                bucket_role="asr",
                object_key=key_live,
                row_id="job-live",
                expected_size=len(live_audio),
                expected_sha256=_sha(live_audio),
                check_mode="strict",
            ),
            storage_refs.ObjectReference(
                consumer="dalton_transcription_jobs",
                bucket_role="asr",
                object_key=key_exp,
                row_id="job-exp",
                expected_size=len(expired_still_archived_audio),
                expected_sha256=_sha(expired_still_archived_audio),
                check_mode="strict",
                require_present=False,
            ),
        ],
        succeeded_asr_job_ids=["job-live", "job-exp"],
    )
    refs_both_path = tmp_path / "refs-both.json"
    refs_both_path.write_text(json.dumps(inv_both.to_dict()), encoding="utf-8")

    orig_builder = storage_refs._build_target_s3_clients_for_reconcile

    # 2a. Both objects present in restored target bucket -> PASS (exit 0)
    monkeypatch.setattr(
        storage_refs,
        "_build_target_s3_clients_for_reconcile",
        create_autospec(
            orig_builder,
            return_value={
                "dalton-asr": _make_autospec_target_s3(
                    {
                        "dalton-asr": {
                            key_live: live_audio,
                            key_exp: expired_still_archived_audio,
                        }
                    }
                )
            },
        ),
    )
    rc_present = backup_lib.main(
        [
            "verify-restored-refs",
            "--backup-set",
            str(published.set_path),
            "--refs-json",
            str(refs_both_path),
            "--asr-dir",
            str(asr_dir),
            "--aux-bucket",
            "dalton-asr",
        ]
    )
    assert rc_present == 0
    out_present = json.loads(capsys.readouterr().out)
    assert out_present["ok"] is True
    assert out_present["error_count"] == 0

    # 2b. Expired audio is ABSENT from restored target bucket (e.g., expired by lifecycle):
    #     - DB-connected verification (no --refs-json) proves row-level ownership and grants
    #       expired_by_rule_object exemption -> PASS (exit 0)!
    #     - Offline --refs-json verification grants NO expired exemption -> FAIL (exit 1)
    #       with missing_in_target_bucket and an explicit offline note!
    monkeypatch.setattr(
        storage_refs,
        "_build_target_s3_clients_for_reconcile",
        create_autospec(
            orig_builder,
            return_value={
                "dalton-asr": _make_autospec_target_s3({"dalton-asr": {key_live: live_audio}})
            },
        ),
    )
    now = datetime(2026, 11, 29, 0, 0, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(
        storage_refs,
        "_open_cli_readonly_connection",
        _make_autospec_db_opener(
            [
                {
                    "job_id": "job-live",
                    "status": "succeeded",
                    "source_object_key": key_live,
                    "source_size_bytes": len(live_audio),
                    "source_sha256": _sha(live_audio),
                    "usage": {"upload": {"completed": True}},
                    "completed_at": now - timedelta(days=1),
                },
                {
                    "job_id": "job-exp",
                    "status": "succeeded",
                    "source_object_key": key_exp,
                    "source_size_bytes": len(expired_still_archived_audio),
                    "source_sha256": _sha(expired_still_archived_audio),
                    "usage": {"upload": {"completed": True}},
                    "completed_at": now - timedelta(days=14),
                },
            ]
        ),
    )
    rc_exp_absent = backup_lib.main(
        [
            "verify-restored-refs",
            "--backup-set",
            str(published.set_path),
            "--asr-dir",
            str(asr_dir),
            "--aux-bucket",
            "dalton-asr",
        ]
    )
    assert rc_exp_absent == 0
    out_exp_absent = json.loads(capsys.readouterr().out)
    assert out_exp_absent["ok"] is True
    assert out_exp_absent["error_count"] == 0
    assert out_exp_absent["expired_by_rule_count"] == 1
    assert out_exp_absent["expired_by_rule"][0]["row_id"] == "job-exp"
    assert out_exp_absent["notes"] == []

    rc_exp_absent_offline = backup_lib.main(
        [
            "verify-restored-refs",
            "--backup-set",
            str(published.set_path),
            "--refs-json",
            str(refs_both_path),
            "--asr-dir",
            str(asr_dir),
            "--aux-bucket",
            "dalton-asr",
        ]
    )
    assert rc_exp_absent_offline == 1
    out_exp_absent_offline = json.loads(capsys.readouterr().out)
    assert out_exp_absent_offline["ok"] is False
    assert out_exp_absent_offline["expired_by_rule_count"] == 0
    assert any(
        e["code"] == "missing_in_target_bucket" and e["row_id"] == "job-exp"
        for e in out_exp_absent_offline["errors"]
    )
    assert storage_refs.OFFLINE_REFS_JSON_NO_EXPIRED_EXEMPTION_NOTE in out_exp_absent_offline["notes"]

    # 2c. Non-expired audio is ABSENT from restored target bucket -> MUST FAIL (exit 1)!
    monkeypatch.setattr(
        storage_refs,
        "_build_target_s3_clients_for_reconcile",
        create_autospec(
            orig_builder,
            return_value={
                "dalton-asr": _make_autospec_target_s3(
                    {"dalton-asr": {key_exp: expired_still_archived_audio}}
                )
            },
        ),
    )
    rc_live_absent = backup_lib.main(
        [
            "verify-restored-refs",
            "--backup-set",
            str(published.set_path),
            "--refs-json",
            str(refs_both_path),
            "--asr-dir",
            str(asr_dir),
            "--aux-bucket",
            "dalton-asr",
        ]
    )
    assert rc_live_absent == 1
    out_live_absent = json.loads(capsys.readouterr().out)
    assert out_live_absent["ok"] is False
    assert any(
        e["code"] == "missing_in_target_bucket" and e["row_id"] == "job-live"
        for e in out_live_absent["errors"]
    )

    # 2d. Tampered backup-set adding key_live (NOT registered in manifest expired_by_rule_objects) ->
    #     MUST STILL FAIL (exit 2)!
    tampered_set = json.loads(published.set_path.read_text(encoding="utf-8"))
    tampered_set["expired_by_rule_objects"].append(
        {
            "bucket": "dalton-asr",
            "key": key_live,
            "consumer": "dalton_transcription_jobs",
            "rule_id": storage_bucket_rules.RULE_ID_TRANSCRIPTION_AUDIO_EXPIRE,
            "row_id": "job-live",
        }
    )
    tampered_set_path = tmp_path / "tampered-set.json"
    tampered_set_path.write_text(json.dumps(tampered_set), encoding="utf-8")
    rc_tampered = backup_lib.main(
        [
            "verify-restored-refs",
            "--manifest",
            str(published.manifest_path),
            "--backup-set",
            str(tampered_set_path),
            "--refs-json",
            str(refs_both_path),
            "--asr-dir",
            str(asr_dir),
            "--aux-bucket",
            "dalton-asr",
        ]
    )
    assert rc_tampered == 2
    assert "expired_by_rule_objects" in capsys.readouterr().err


# ---------------------------------------------------------------------------
# Item 3: verify-restored-refs --refs-json validates expired items against backup set
# ---------------------------------------------------------------------------


def test_verify_restored_refs_refs_json_rejects_unregistered_expired_items(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Item 3: Expired items passed via --refs-json MUST exist in the backup set's
    registered expired_by_rule_objects metadata, otherwise verification errors out."""
    _clear_storage_env_and_set_aux(monkeypatch)

    live_audio = b"live-asr-audio-item3"
    key_live = "transcriptions/ws1/job-live/source/live.m4a"
    key_reg_exp = "transcriptions/ws1/job-reg-exp/source/registered-old.m4a"
    key_unreg_exp = "transcriptions/ws1/job-unreg-exp/source/unregistered-old.m4a"

    published = _publish_test_backup_set(
        tmp_path,
        objects=[("dalton-asr", key_live, live_audio)],
        expired_by_rule=[
            storage_refs.ExpiredByRuleObject(
                bucket="dalton-asr",
                key=key_reg_exp,
                consumer="dalton_transcription_jobs",
                rule_id=storage_bucket_rules.RULE_ID_TRANSCRIPTION_AUDIO_EXPIRE,
                row_id="job-reg-exp",
            )
        ],
        backup_set_id="20261128-070000",
    )

    orig_builder = storage_refs._build_target_s3_clients_for_reconcile
    monkeypatch.setattr(
        storage_refs,
        "_build_target_s3_clients_for_reconcile",
        create_autospec(
            orig_builder,
            return_value={
                "dalton-asr": _make_autospec_target_s3({"dalton-asr": {key_live: live_audio}})
            },
        ),
    )

    live_ref = storage_refs.ObjectReference(
        consumer="dalton_transcription_jobs",
        bucket_role="asr",
        object_key=key_live,
        row_id="job-live",
        expected_size=len(live_audio),
        expected_sha256=_sha(live_audio),
        check_mode="strict",
    )

    # 3a. --refs-json declares ONLY the registered expired item -> PASSES (exit 0)
    refs_ok = storage_refs.SnapshotRefInventory(
        references=[live_ref],
        skipped_expired={"dalton_transcription_jobs": 1},
        expired_by_rule_objects=[
            storage_refs.ExpiredByRuleObject(
                bucket="dalton-asr",
                key=key_reg_exp,
                consumer="dalton_transcription_jobs",
                rule_id=storage_bucket_rules.RULE_ID_TRANSCRIPTION_AUDIO_EXPIRE,
                row_id="job-reg-exp",
            )
        ],
    )
    refs_ok_path = tmp_path / "refs-ok.json"
    refs_ok_path.write_text(json.dumps(refs_ok.to_dict()), encoding="utf-8")
    rc_ok = backup_lib.main(
        [
            "verify-restored-refs",
            "--backup-set",
            str(published.set_path),
            "--refs-json",
            str(refs_ok_path),
            "--aux-bucket",
            "dalton-asr",
        ]
    )
    assert rc_ok == 0
    assert json.loads(capsys.readouterr().out)["ok"] is True

    # 3b. --refs-json declares an UNREGISTERED expired item -> MUST FAIL (exit 2)
    refs_unreg = storage_refs.SnapshotRefInventory(
        references=[live_ref],
        skipped_expired={"dalton_transcription_jobs": 1},
        expired_by_rule_objects=[
            storage_refs.ExpiredByRuleObject(
                bucket="dalton-asr",
                key=key_unreg_exp,
                consumer="dalton_transcription_jobs",
                rule_id=storage_bucket_rules.RULE_ID_TRANSCRIPTION_AUDIO_EXPIRE,
                row_id="job-unreg-exp",
            )
        ],
    )
    refs_unreg_path = tmp_path / "refs-unreg.json"
    refs_unreg_path.write_text(json.dumps(refs_unreg.to_dict()), encoding="utf-8")
    rc_unreg = backup_lib.main(
        [
            "verify-restored-refs",
            "--backup-set",
            str(published.set_path),
            "--refs-json",
            str(refs_unreg_path),
            "--aux-bucket",
            "dalton-asr",
        ]
    )
    assert rc_unreg == 2
    err_unreg = capsys.readouterr().err
    assert "--refs-json expired_by_rule_objects" in err_unreg
    assert key_unreg_exp in err_unreg

    # 3c. --refs-json uses registered key with WRONG row_id -> MUST FAIL (exit 2)
    refs_wrong_row = storage_refs.SnapshotRefInventory(
        references=[live_ref],
        skipped_expired={"dalton_transcription_jobs": 1},
        expired_by_rule_objects=[
            storage_refs.ExpiredByRuleObject(
                bucket="dalton-asr",
                key=key_reg_exp,
                consumer="dalton_transcription_jobs",
                rule_id=storage_bucket_rules.RULE_ID_TRANSCRIPTION_AUDIO_EXPIRE,
                row_id="job-spoofed-row-id",
            )
        ],
    )
    refs_wrong_row_path = tmp_path / "refs-wrong-row.json"
    refs_wrong_row_path.write_text(json.dumps(refs_wrong_row.to_dict()), encoding="utf-8")
    rc_wrong_row = backup_lib.main(
        [
            "verify-restored-refs",
            "--backup-set",
            str(published.set_path),
            "--refs-json",
            str(refs_wrong_row_path),
            "--aux-bucket",
            "dalton-asr",
        ]
    )
    assert rc_wrong_row == 2
    assert "--refs-json expired_by_rule_objects" in capsys.readouterr().err

    # 3d. --refs-json claims skipped_expired > 0 without listing items -> MUST FAIL (exit 2)
    refs_silent_skip = storage_refs.SnapshotRefInventory(
        references=[live_ref],
        skipped_expired={"dalton_transcription_jobs": 1},
        expired_by_rule_objects=[],
    )
    refs_silent_skip_path = tmp_path / "refs-silent-skip.json"
    refs_silent_skip_path.write_text(json.dumps(refs_silent_skip.to_dict()), encoding="utf-8")
    rc_silent = backup_lib.main(
        [
            "verify-restored-refs",
            "--backup-set",
            str(published.set_path),
            "--refs-json",
            str(refs_silent_skip_path),
            "--aux-bucket",
            "dalton-asr",
        ]
    )
    assert rc_silent == 2
    assert "skipped_expired" in capsys.readouterr().err

    # 3e. --refs-json duplicates the single registered entry to pad skipped_expired=2 -> MUST FAIL (exit 2)
    reg_obj = storage_refs.ExpiredByRuleObject(
        bucket="dalton-asr",
        key=key_reg_exp,
        consumer="dalton_transcription_jobs",
        rule_id=storage_bucket_rules.RULE_ID_TRANSCRIPTION_AUDIO_EXPIRE,
        row_id="job-reg-exp",
    )
    refs_dup_pad = storage_refs.SnapshotRefInventory(
        references=[live_ref],
        skipped_expired={"dalton_transcription_jobs": 2},
        expired_by_rule_objects=[reg_obj, reg_obj],
    )
    refs_dup_pad_path = tmp_path / "refs-dup-pad.json"
    refs_dup_pad_path.write_text(json.dumps(refs_dup_pad.to_dict()), encoding="utf-8")
    rc_dup = backup_lib.main(
        [
            "verify-restored-refs",
            "--backup-set",
            str(published.set_path),
            "--refs-json",
            str(refs_dup_pad_path),
            "--aux-bucket",
            "dalton-asr",
        ]
    )
    assert rc_dup == 2
    assert "skipped_expired" in capsys.readouterr().err


# ---------------------------------------------------------------------------
# R2 Item 4: legacy mode & custom prune script configured ONLY in .env
# ---------------------------------------------------------------------------


def test_backup_sh_legacy_mode_and_custom_prune_script_from_dotenv_only(
    tmp_path: Path,
) -> None:
    """R2 Item 4: DALTON_BACKUP_SET_MODE=legacy and DALTON_PRUNE_SCRIPT configured
    ONLY in repo `.env` (not parent env) must take effect in backup.sh."""
    fake_repo = tmp_path / "repo"
    ops_dir = fake_repo / "scripts" / "dalton" / "ops"
    prod_dir = ops_dir / "prod"
    prod_dir.mkdir(parents=True)

    shutil.copy2(PROD_BACKUP_SH, prod_dir / "backup.sh")
    shutil.copy2(REPO_ROOT / "scripts/dalton/ops/backup_lib.py", ops_dir / "backup_lib.py")

    # Sentinel: consistent-mode script must NOT be invoked when .env selects legacy
    consistent_marker = tmp_path / "consistent_invoked.marker"
    stub_local = prod_dir / "local_backup_set.py"
    stub_local.write_text(
        f"#!/usr/bin/env python3\nfrom pathlib import Path\n"
        f"Path({str(consistent_marker)!r}).write_text('should-not-run')\n",
        encoding="utf-8",
    )
    stub_local.chmod(0o755)

    prune_marker = tmp_path / "prune_invoked.json"
    custom_prune = tmp_path / "custom_prune_backups.py"
    custom_prune.write_text(
        f"#!/usr/bin/env python3\nimport json, sys\nfrom pathlib import Path\n"
        f"Path({str(prune_marker)!r}).write_text(json.dumps(sys.argv[1:]), encoding='utf-8')\n",
        encoding="utf-8",
    )
    custom_prune.chmod(0o755)

    backup_dir = tmp_path / "pg-legacy-backups"
    (fake_repo / ".env").write_text(
        "POSTGRES_USER=dalton_legacy\n"
        "POSTGRES_DB=dalton_db\n"
        "DALTON_BACKUP_SET_MODE=legacy\n"
        f"DALTON_PRUNE_SCRIPT={custom_prune}\n",
        encoding="utf-8",
    )

    docker_calls_file = tmp_path / "docker_calls.log"
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(tmp_path),
        "PYTHONPATH": str(REPO_ROOT),
        "DALTON_REPO_ROOT": str(fake_repo),
        "DALTON_REPO_PYTHON": sys.executable,
        "DALTON_BACKUP_DIR": str(backup_dir),
        "DALTON_BACKUP_ROOT": str(tmp_path / "backups"),
        "DALTON_PG_BACKUP_NEXT_ID_FILE": str(tmp_path / "next-id"),
        "DALTON_PG_BACKUP_ACTIVE_ID_FILE": str(tmp_path / "active-id"),
        "FAKE_DOCKER_LOG": str(docker_calls_file),
    }
    # Export a bash function `docker` so we intercept `docker compose exec` without
    # running real Docker (shell functions take precedence over PATH reset in backup.sh).
    wrapper_cmd = (
        'docker() { printf "%s\\n" "$*" >> "${FAKE_DOCKER_LOG}"; '
        'printf "PGDMP-LEGACY-TEST-BYTES"; }\n'
        "export -f docker\n"
        f'/bin/bash "{prod_dir / "backup.sh"}" --skip-mount-check\n'
    )
    proc = subprocess.run(
        ["/bin/bash", "-c", wrapper_cmd],
        env=env,
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"
    assert " ok " in proc.stdout
    assert not consistent_marker.exists()
    dumps = list(backup_dir.glob("dalton-pg-*.dump"))
    assert len(dumps) == 1
    assert dumps[0].read_bytes() == b"PGDMP-LEGACY-TEST-BYTES"
    assert "compose exec -T postgres" in docker_calls_file.read_text(encoding="utf-8")
    assert prune_marker.exists()
    assert json.loads(prune_marker.read_text(encoding="utf-8")) == ["--apply"]


# ---------------------------------------------------------------------------
# R2 Item 1: Exemption index validates managed rule ID, bucket role, prefix & identity
# ---------------------------------------------------------------------------


def test_reconcile_rejects_mislabeled_workspace_object_in_expired_list(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R2 Item 1: If manifest expired_by_rule_objects mislabels a normal workspace object
    (or main-bucket object, wrong prefix, wrong rule_id, wrong consumer, or missing row_id),
    a missing object in the restore target bucket MUST NOT be exempted."""
    for k in (
        "STORAGE_PROVIDER",
        "STORAGE_ENDPOINT_URL",
        "STORAGE_BUCKET_NAME",
        "S3_ENDPOINT_URL",
        "S3_BUCKET_NAME",
        "STORAGE_KEY_PREFIX",
        "DALTON_CHAT_UPLOAD_STORAGE_ENDPOINT_URL",
        "DALTON_CHAT_UPLOAD_STORAGE_BUCKET_NAME",
        "DALTON_CHAT_UPLOAD_STORAGE_KEY_PREFIX",
        "DALTON_ASR_STORAGE_KEY_PREFIX",
    ):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("STORAGE_PROVIDER", "s3")
    monkeypatch.setenv("STORAGE_ENDPOINT_URL", "http://127.0.0.1:9000")
    monkeypatch.setenv("STORAGE_BUCKET_NAME", "dalton-main")
    monkeypatch.setenv("DALTON_ASR_STORAGE_ENDPOINT_URL", "http://127.0.0.1:9000")
    monkeypatch.setenv("DALTON_ASR_STORAGE_BUCKET_NAME", "dalton-asr")

    ws_main_key = "workspaces/ws-1/report.pdf"
    ws_aux_key = "workspaces/ws-1/misplaced.pdf"
    main_trans_key = "transcriptions/ws-1/job-main/audio.m4a"
    bad_rule_key = "transcriptions/ws-1/job-bad-rule/audio.m4a"
    bad_consumer_key = "transcriptions/ws-1/job-bad-consumer/audio.m4a"
    no_rowid_key = "transcriptions/ws-1/job-no-rowid/audio.m4a"
    valid_exp_key = "transcriptions/ws-1/job-valid-exp/audio.m4a"

    payload = b"important-workspace-bytes"
    manifest_objects = [
        {"bucket": "dalton-main", "key": ws_main_key, "size": len(payload), "archived_sha256": _sha(payload)},
        {"bucket": "dalton-asr", "key": ws_aux_key, "size": len(payload), "archived_sha256": _sha(payload)},
        {"bucket": "dalton-main", "key": main_trans_key, "size": len(payload), "archived_sha256": _sha(payload)},
        {"bucket": "dalton-asr", "key": bad_rule_key, "size": len(payload), "archived_sha256": _sha(payload)},
        {"bucket": "dalton-asr", "key": bad_consumer_key, "size": len(payload), "archived_sha256": _sha(payload)},
        {"bucket": "dalton-asr", "key": no_rowid_key, "size": len(payload), "archived_sha256": _sha(payload)},
        {"bucket": "dalton-asr", "key": valid_exp_key, "size": len(payload), "archived_sha256": _sha(payload)},
    ]
    # Mislabel every non-eligible object inside expired_by_rule_objects, plus one valid ASR entry
    expired_entries = [
        {
            "bucket": "dalton-main",
            "key": ws_main_key,
            "consumer": "dalton_transcription_jobs",
            "rule_id": storage_bucket_rules.RULE_ID_TRANSCRIPTION_AUDIO_EXPIRE,
            "row_id": "fake-ws-main",
        },
        {
            "bucket": "dalton-asr",
            "key": ws_aux_key,
            "consumer": "dalton_transcription_jobs",
            "rule_id": storage_bucket_rules.RULE_ID_TRANSCRIPTION_AUDIO_EXPIRE,
            "row_id": "fake-ws-aux",
        },
        {
            "bucket": "dalton-main",
            "key": main_trans_key,
            "consumer": "dalton_transcription_jobs",
            "rule_id": storage_bucket_rules.RULE_ID_TRANSCRIPTION_AUDIO_EXPIRE,
            "row_id": "fake-main-trans",
        },
        {
            "bucket": "dalton-asr",
            "key": bad_rule_key,
            "consumer": "dalton_transcription_jobs",
            "rule_id": "unmanaged-custom-rule",
            "row_id": "job-bad-rule",
        },
        {
            "bucket": "dalton-asr",
            "key": bad_consumer_key,
            "consumer": "workspace_files",
            "rule_id": storage_bucket_rules.RULE_ID_TRANSCRIPTION_AUDIO_EXPIRE,
            "row_id": "job-bad-consumer",
        },
        {
            "bucket": "dalton-asr",
            "key": no_rowid_key,
            "consumer": "dalton_transcription_jobs",
            "rule_id": storage_bucket_rules.RULE_ID_TRANSCRIPTION_AUDIO_EXPIRE,
            "row_id": "",
        },
        {
            "bucket": "dalton-asr",
            "key": valid_exp_key,
            "consumer": "dalton_transcription_jobs",
            "rule_id": storage_bucket_rules.RULE_ID_TRANSCRIPTION_AUDIO_EXPIRE,
            "row_id": "job-valid-exp",
        },
    ]

    # 1a. Without any DB snapshot / row-level reference confirming row ownership,
    # even valid_exp_key MUST NOT be exempted (all 7 objects fail with missing_in_target_bucket).
    targets = {
        "main": ("dalton-main", ""),
        "asr": ("dalton-asr", ""),
        "chat_upload": ("dalton-asr", ""),
    }
    report_unconfirmed = storage_refs.reconcile_inventory_against_manifest(
        storage_refs.SnapshotRefInventory(),
        manifest_objects,
        bucket_targets=targets,
        expired_by_rule_objects=expired_entries,
        target_bucket_objects={},
        verify_target_buckets=True,
    )
    assert report_unconfirmed.ok is False
    unconfirmed_missing = {
        e.object_key for e in report_unconfirmed.errors if e.code == "missing_in_target_bucket"
    }
    assert f"dalton-asr/{valid_exp_key}" in unconfirmed_missing
    assert len(report_unconfirmed.expired_by_rule) == 0

    # 1b. With independent row-level reference confirming ONLY job-valid-exp -> valid_exp_key,
    # all 6 mislabeled / ineligible objects still fail and ONLY valid_exp_key is exempted.
    valid_row_ref = storage_refs.ObjectReference(
        consumer="dalton_transcription_jobs",
        bucket_role="asr",
        object_key=valid_exp_key,
        row_id="job-valid-exp",
        expected_size=len(payload),
        expected_sha256=_sha(payload),
        check_mode="strict",
        require_present=False,
    )
    report = storage_refs.reconcile_inventory_against_manifest(
        storage_refs.SnapshotRefInventory(),
        manifest_objects,
        bucket_targets=targets,
        expired_by_rule_objects=expired_entries,
        row_references=[valid_row_ref],
        target_bucket_objects={},
        verify_target_buckets=True,
    )
    assert report.ok is False
    missing_keys = {e.object_key for e in report.errors if e.code == "missing_in_target_bucket"}
    # ALL 6 mislabeled / ineligible objects MUST fail with missing_in_target_bucket
    assert f"dalton-main/{ws_main_key}" in missing_keys
    assert f"dalton-asr/{ws_aux_key}" in missing_keys
    assert f"dalton-main/{main_trans_key}" in missing_keys
    assert f"dalton-asr/{bad_rule_key}" in missing_keys
    assert f"dalton-asr/{bad_consumer_key}" in missing_keys
    assert f"dalton-asr/{no_rowid_key}" in missing_keys
    # ONLY the single genuinely eligible AND row-verified managed-rule ASR audio is exempted
    assert f"dalton-asr/{valid_exp_key}" not in missing_keys
    assert len(report.expired_by_rule) == 1
    assert report.expired_by_rule[0].object_key == f"dalton-asr/{valid_exp_key}"
    assert report.expired_by_rule[0].row_id == "job-valid-exp"


# ---------------------------------------------------------------------------
# R2 Item 5: Expired exemption skips target-bucket existence ONLY (checks archived size & SHA-256)
# ---------------------------------------------------------------------------


def test_expired_exemption_still_verifies_archived_manifest_size_and_sha256() -> None:
    """R2 Item 5: When an expired audio object is present in manifest['objects'] and absent
    from the restore target bucket, target-bucket existence is exempted, yet size and SHA-256
    of the archived manifest entry MUST still be verified against DB expectations."""
    audio = b"archived-expired-audio-bytes"
    key_exp = "transcriptions/ws1/job-exp-integrity/source/old.m4a"
    targets = {"asr": ("dalton-asr", ""), "chat_upload": ("dalton-asr", "")}
    exp_list = [
        storage_refs.ExpiredByRuleObject(
            bucket="dalton-asr",
            key=key_exp,
            consumer="dalton_transcription_jobs",
            rule_id=storage_bucket_rules.RULE_ID_TRANSCRIPTION_AUDIO_EXPIRE,
            row_id="job-exp-integrity",
        )
    ]
    ref = storage_refs.ObjectReference(
        consumer="dalton_transcription_jobs",
        bucket_role="asr",
        object_key=key_exp,
        row_id="job-exp-integrity",
        expected_size=len(audio),
        expected_sha256=_sha(audio),
        check_mode="strict",
        require_present=False,
    )

    # 5a. Corrupted archived size in manifest -> MUST FAIL with size_mismatch (no missing_in_target_bucket)
    rep_bad_size = storage_refs.reconcile_inventory_against_manifest(
        storage_refs.SnapshotRefInventory(references=[ref]),
        [
            {
                "bucket": "dalton-asr",
                "key": key_exp,
                "size": len(audio) + 99,
                "archived_sha256": _sha(audio),
            }
        ],
        bucket_targets=targets,
        expired_by_rule_objects=exp_list,
        target_bucket_objects={},
        verify_target_buckets=True,
    )
    assert rep_bad_size.ok is False
    codes_size = {e.code for e in rep_bad_size.errors}
    assert "size_mismatch" in codes_size
    assert "missing_in_target_bucket" not in codes_size
    assert len(rep_bad_size.expired_by_rule) == 1

    # 5b. Corrupted archived SHA-256 in manifest -> MUST FAIL with sha256_mismatch
    rep_bad_sha = storage_refs.reconcile_inventory_against_manifest(
        storage_refs.SnapshotRefInventory(references=[ref]),
        [
            {
                "bucket": "dalton-asr",
                "key": key_exp,
                "size": len(audio),
                "archived_sha256": "0" * 64,
            }
        ],
        bucket_targets=targets,
        expired_by_rule_objects=exp_list,
        target_bucket_objects={},
        verify_target_buckets=True,
    )
    assert rep_bad_sha.ok is False
    codes_sha = {e.code for e in rep_bad_sha.errors}
    assert "sha256_mismatch" in codes_sha
    assert "missing_in_target_bucket" not in codes_sha
    assert len(rep_bad_sha.expired_by_rule) == 1


# ---------------------------------------------------------------------------
# R2 Item 6: --refs-json deduplicates by matched manifest registration & rejects missing identity
# ---------------------------------------------------------------------------


def test_refs_json_rejects_wildcard_or_missing_row_identity_in_manifest_registration(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """R2 Item 6: A manifest expired_by_rule_objects registration missing row_id (or consumer)
    must NEVER act as a wildcard to justify one or multiple row-level exemptions in --refs-json."""
    _clear_storage_env_and_set_aux(monkeypatch)

    key_exp = "transcriptions/ws1/job-wildcard/source/old.m4a"
    targets = {"asr": ("dalton-asr", ""), "chat_upload": ("dalton-asr", "")}

    # 6a. Direct check: manifest entry missing row_id vs --refs-json submitting two row_ids
    manifest_missing_rowid = [
        {
            "bucket": "dalton-asr",
            "key": key_exp,
            "consumer": "dalton_transcription_jobs",
            "rule_id": storage_bucket_rules.RULE_ID_TRANSCRIPTION_AUDIO_EXPIRE,
            "row_id": "",
        }
    ]
    inv_multi_rows = storage_refs.SnapshotRefInventory(
        skipped_expired={"dalton_transcription_jobs": 2},
        expired_by_rule_objects=[
            storage_refs.ExpiredByRuleObject(
                bucket="dalton-asr",
                key=key_exp,
                consumer="dalton_transcription_jobs",
                rule_id=storage_bucket_rules.RULE_ID_TRANSCRIPTION_AUDIO_EXPIRE,
                row_id="job-row-1",
            ),
            storage_refs.ExpiredByRuleObject(
                bucket="dalton-asr",
                key=key_exp,
                consumer="dalton_transcription_jobs",
                rule_id=storage_bucket_rules.RULE_ID_TRANSCRIPTION_AUDIO_EXPIRE,
                row_id="job-row-2",
            ),
        ],
    )
    with pytest.raises(ValueError, match="not registered"):
        storage_refs._validate_refs_json_expired_by_rule(
            inv_multi_rows,
            manifest_missing_rowid,
            bucket_targets=targets,
        )

    # 6b. Direct check: manifest entry missing consumer vs --refs-json row-level exemption
    manifest_missing_consumer = [
        {
            "bucket": "dalton-asr",
            "key": key_exp,
            "consumer": "",
            "rule_id": storage_bucket_rules.RULE_ID_TRANSCRIPTION_AUDIO_EXPIRE,
            "row_id": "job-row-1",
        }
    ]
    inv_one_row = storage_refs.SnapshotRefInventory(
        skipped_expired={"dalton_transcription_jobs": 1},
        expired_by_rule_objects=[
            storage_refs.ExpiredByRuleObject(
                bucket="dalton-asr",
                key=key_exp,
                consumer="dalton_transcription_jobs",
                rule_id=storage_bucket_rules.RULE_ID_TRANSCRIPTION_AUDIO_EXPIRE,
                row_id="job-row-1",
            )
        ],
    )
    with pytest.raises(ValueError, match="not registered"):
        storage_refs._validate_refs_json_expired_by_rule(
            inv_one_row,
            manifest_missing_consumer,
            bucket_targets=targets,
        )

    # 6c. End-to-end CLI verify-restored-refs --refs-json with manifest missing row_id -> exit 2
    manifest_path = tmp_path / "manifest-no-rowid.json"
    manifest_path.write_text(
        json.dumps(
            {
                "objects": [],
                "expired_by_rule_objects": manifest_missing_rowid,
            }
        ),
        encoding="utf-8",
    )
    refs_path = tmp_path / "refs-multi.json"
    refs_path.write_text(json.dumps(inv_multi_rows.to_dict()), encoding="utf-8")
    orig_builder = storage_refs._build_target_s3_clients_for_reconcile
    monkeypatch.setattr(
        storage_refs,
        "_build_target_s3_clients_for_reconcile",
        create_autospec(
            orig_builder,
            return_value={"dalton-asr": _make_autospec_target_s3({"dalton-asr": {}})},
        ),
    )
    rc = backup_lib.main(
        [
            "verify-restored-refs",
            "--manifest",
            str(manifest_path),
            "--refs-json",
            str(refs_path),
            "--aux-bucket",
            "dalton-asr",
        ]
    )
    assert rc == 2
    assert "--refs-json expired_by_rule_objects" in capsys.readouterr().err


# ---------------------------------------------------------------------------
# R3 Item 1: Row-level correspondence check rejects misbinding to another job's row
# ---------------------------------------------------------------------------


def test_reconcile_rejects_expired_entry_misbound_to_another_job_row() -> None:
    """R3 Item 1: An ASR aux object under ``transcriptions/`` that is misbound in
    ``expired_by_rule_objects`` to ANOTHER job's ``row_id`` (whose DB row points to a
    different ``source_object_key``) MUST NOT be exempted when missing in target bucket."""
    real_audio = b"job-real-audio-bytes"
    stray_audio = b"stray-audio-object-bytes"
    key_real = "transcriptions/ws-1/job-real/source/real.m4a"
    key_stray = "transcriptions/ws-1/job-other/source/stray.m4a"
    targets = {
        "main": ("dalton-main", ""),
        "asr": ("dalton-asr", ""),
        "chat_upload": ("dalton-asr", ""),
    }
    manifest_objects = [
        {"bucket": "dalton-asr", "key": key_real, "size": len(real_audio), "archived_sha256": _sha(real_audio)},
        {"bucket": "dalton-asr", "key": key_stray, "size": len(stray_audio), "archived_sha256": _sha(stray_audio)},
    ]
    # DB snapshot confirms job-real owns key_real (NOT key_stray)
    ref_real = storage_refs.ObjectReference(
        consumer="dalton_transcription_jobs",
        bucket_role="asr",
        object_key=key_real,
        row_id="job-real",
        expected_size=len(real_audio),
        expected_sha256=_sha(real_audio),
        check_mode="strict",
        require_present=False,
    )
    # Expired manifest list misbinds key_stray to job-real's row_id
    misbound_expired = [
        {
            "bucket": "dalton-asr",
            "key": key_stray,
            "consumer": "dalton_transcription_jobs",
            "rule_id": storage_bucket_rules.RULE_ID_TRANSCRIPTION_AUDIO_EXPIRE,
            "row_id": "job-real",
        }
    ]

    # Case 1a: Restore-time DB snapshot has job-real -> key_real; target bucket has key_real
    #          but is missing key_stray -> MUST FAIL with missing_in_target_bucket!
    report_misbound = storage_refs.reconcile_inventory_against_manifest(
        storage_refs.SnapshotRefInventory(references=[ref_real]),
        manifest_objects,
        bucket_targets=targets,
        expired_by_rule_objects=misbound_expired,
        target_bucket_objects={("dalton-asr", key_real): {"size": len(real_audio)}},
        verify_target_buckets=True,
    )
    assert report_misbound.ok is False
    missing_keys = {e.object_key for e in report_misbound.errors if e.code == "missing_in_target_bucket"}
    assert f"dalton-asr/{key_stray}" in missing_keys
    assert len(report_misbound.expired_by_rule) == 0

    # Case 1b: Even if inventory.expired_by_rule_objects also attempts to bind key_stray to
    #          job-real while inventory.references binds job-real to key_real -> cross-row
    #          conflict blocks exemption and reports missing_in_target_bucket!
    report_conflict = storage_refs.reconcile_inventory_against_manifest(
        storage_refs.SnapshotRefInventory(
            references=[ref_real],
            expired_by_rule_objects=[
                storage_refs.ExpiredByRuleObject(
                    bucket="dalton-asr",
                    key=key_stray,
                    consumer="dalton_transcription_jobs",
                    rule_id=storage_bucket_rules.RULE_ID_TRANSCRIPTION_AUDIO_EXPIRE,
                    row_id="job-real",
                    expected_size=len(stray_audio),
                    expected_sha256=_sha(stray_audio),
                )
            ],
        ),
        manifest_objects,
        bucket_targets=targets,
        expired_by_rule_objects=misbound_expired,
        target_bucket_objects={("dalton-asr", key_real): {"size": len(real_audio)}},
        verify_target_buckets=True,
    )
    assert report_conflict.ok is False
    conflict_missing = {
        e.object_key for e in report_conflict.errors if e.code == "missing_in_target_bucket"
    }
    assert f"dalton-asr/{key_stray}" in conflict_missing
    assert len(report_conflict.expired_by_rule) == 0


# ---------------------------------------------------------------------------
# R3 Item 3: Snapshot-enumerated --refs-json preserves expired size & SHA-256
#            and verifies archived manifest entries when they overlap
# ---------------------------------------------------------------------------


class _AsyncCursorContract:
    async def __aenter__(self) -> _AsyncCursorContract: ...
    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None: ...
    async def execute(self, query: str, params: Any = None) -> None: ...
    async def fetchone(self) -> Any: ...
    async def fetchall(self) -> list[Any]: ...


class _AsyncConnContract:
    def cursor(self) -> _AsyncCursorContract: ...
    async def close(self) -> None: ...


def _make_autospec_snapshot_conn(asr_rows: list[dict[str, Any]]) -> Any:
    cursor = create_autospec(_AsyncCursorContract, instance=True)
    state: dict[str, Any] = {"last_query": "", "last_params": None}

    async def _aenter() -> Any:
        return cursor

    async def _aexit(_exc_type: Any, _exc: Any, _tb: Any) -> None:
        return None

    async def _execute(query: str, params: Any = None) -> None:
        state["last_query"] = query
        state["last_params"] = params

    async def _fetchone() -> Any:
        q = state["last_query"]
        params = state["last_params"]
        if "to_regclass" in q and params:
            tbl = params[0]
            return ("public.dalton_transcription_jobs",) if tbl == "public.dalton_transcription_jobs" else (None,)
        return (None,)

    async def _fetchall() -> list[Any]:
        if "FROM dalton_transcription_jobs" in state["last_query"]:
            return list(asr_rows)
        return []

    async def _close() -> None:
        return None

    cursor.__aenter__.side_effect = _aenter
    cursor.__aexit__.side_effect = _aexit
    cursor.execute.side_effect = _execute
    cursor.fetchone.side_effect = _fetchone
    cursor.fetchall.side_effect = _fetchall

    conn = create_autospec(_AsyncConnContract, instance=True)
    conn.cursor.return_value = cursor
    conn.close.side_effect = _close
    return conn


_ORIG_OPEN_CLI_READONLY_CONNECTION = storage_refs._open_cli_readonly_connection


def _make_autospec_db_opener(asr_rows: list[dict[str, Any]]) -> Any:
    async def _open() -> Any:
        return _make_autospec_snapshot_conn(asr_rows)

    return create_autospec(_ORIG_OPEN_CLI_READONLY_CONNECTION, side_effect=_open)


def test_expired_overlap_from_snapshot_enumeration_refs_json_verifies_size_and_sha256(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """R3 Item 3: ``enumerate_snapshot_refs(..., skip_expired_asr=True)`` must keep
    ``expected_size`` and ``expected_sha256`` on ``ExpiredByRuleObject``; when passed
    via ``--refs-json`` and overlapping with archived ``manifest['objects']``, restore
    verification MUST still catch archived size/SHA-256 corruption even when absent
    from the target bucket."""
    _clear_storage_env_and_set_aux(monkeypatch)

    now = datetime(2026, 11, 29, 0, 0, 0, tzinfo=timezone.utc)
    expired_audio = b"expired-asr-audio-with-known-size-and-sha256"
    live_audio = b"live-asr-audio-recent"
    key_exp = "transcriptions/ws1/job-old-enum/source/old.m4a"
    key_live = "transcriptions/ws1/job-live-enum/source/live.m4a"

    conn = _make_autospec_snapshot_conn(
        [
            {
                "job_id": "job-live-enum",
                "status": "succeeded",
                "source_object_key": key_live,
                "source_size_bytes": len(live_audio),
                "source_sha256": _sha(live_audio),
                "usage": {"upload": {"completed": True}},
                "completed_at": now - timedelta(days=1),
            },
            {
                "job_id": "job-old-enum",
                "status": "succeeded",
                "source_object_key": key_exp,
                "source_size_bytes": len(expired_audio),
                "source_sha256": _sha(expired_audio),
                "usage": {"upload": {"completed": True}},
                "completed_at": now - timedelta(days=14),
            },
        ]
    )

    inv = asyncio.run(
        storage_refs.enumerate_snapshot_refs(
            conn,
            include_main=False,
            include_aux=True,
            now=now,
            asr_bucket_target=("dalton-asr", ""),
            asr_bucket_role=storage_bucket_rules.ROLE_SECONDARY,
            skip_expired_asr=True,
        )
    )
    assert inv.skipped_expired == {"dalton_transcription_jobs": 1}
    assert len(inv.expired_by_rule_objects) == 1
    exp_item = inv.expired_by_rule_objects[0]
    assert exp_item.row_id == "job-old-enum"
    assert exp_item.key == key_exp
    assert exp_item.expected_size == len(expired_audio)
    assert exp_item.expected_sha256 == _sha(expired_audio)

    # Write --refs-json directly from snapshot enumeration output
    refs_json_path = tmp_path / "snapshot-enum-refs.json"
    refs_json_path.write_text(json.dumps(inv.to_dict()), encoding="utf-8")

    asr_dir = tmp_path / "asr-enum-dir"
    for jid in ("job-live-enum", "job-old-enum"):
        jd = asr_dir / jid
        jd.mkdir(parents=True)
        (jd / "state.json").write_text(json.dumps({"status": "succeeded"}), encoding="utf-8")
        (jd / "result.json").write_text(json.dumps({"text": "ok"}), encoding="utf-8")

    # Target bucket has BOTH live_audio and expired_audio for offline --refs-json integrity checks
    orig_builder = storage_refs._build_target_s3_clients_for_reconcile
    monkeypatch.setattr(
        storage_refs,
        "_build_target_s3_clients_for_reconcile",
        create_autospec(
            orig_builder,
            return_value={
                "dalton-asr": _make_autospec_target_s3(
                    {"dalton-asr": {key_live: live_audio, key_exp: expired_audio}}
                )
            },
        ),
    )

    # 3a. Archived manifest entry matches DB expected size & SHA-256 and target has both -> PASS (exit 0)
    published_ok = _publish_test_backup_set(
        tmp_path,
        objects=[
            ("dalton-asr", key_live, live_audio),
            ("dalton-asr", key_exp, expired_audio),
        ],
        expired_by_rule=[exp_item],
        backup_set_id="20261129-010000",
    )
    rc_ok = backup_lib.main(
        [
            "verify-restored-refs",
            "--backup-set",
            str(published_ok.set_path),
            "--refs-json",
            str(refs_json_path),
            "--asr-dir",
            str(asr_dir),
            "--aux-bucket",
            "dalton-asr",
        ]
    )
    assert rc_ok == 0
    out_ok = json.loads(capsys.readouterr().out)
    assert out_ok["ok"] is True
    assert out_ok["expired_by_rule_count"] == 0
    assert storage_refs.OFFLINE_REFS_JSON_NO_EXPIRED_EXEMPTION_NOTE in out_ok["notes"]

    # 3b. Archived manifest entry has corrupted SIZE -> MUST FAIL with size_mismatch
    bad_size_manifest = json.loads(published_ok.manifest_path.read_text(encoding="utf-8"))
    for obj in bad_size_manifest["objects"]:
        if obj["key"] == key_exp:
            obj["size"] = len(expired_audio) + 77
    bad_size_manifest_path = tmp_path / "manifest-bad-size.json"
    bad_size_manifest_path.write_text(json.dumps(bad_size_manifest), encoding="utf-8")
    rc_bad_size = backup_lib.main(
        [
            "verify-restored-refs",
            "--manifest",
            str(bad_size_manifest_path),
            "--refs-json",
            str(refs_json_path),
            "--asr-dir",
            str(asr_dir),
            "--aux-bucket",
            "dalton-asr",
        ]
    )
    assert rc_bad_size == 1
    out_bad_size = json.loads(capsys.readouterr().out)
    assert out_bad_size["ok"] is False
    size_codes = {e["code"] for e in out_bad_size["errors"]}
    assert "size_mismatch" in size_codes
    assert "missing_in_target_bucket" not in size_codes

    # 3c. Archived manifest entry has corrupted SHA-256 -> MUST FAIL with sha256_mismatch
    bad_sha_manifest = json.loads(published_ok.manifest_path.read_text(encoding="utf-8"))
    for obj in bad_sha_manifest["objects"]:
        if obj["key"] == key_exp:
            obj["archived_sha256"] = "f" * 64
    bad_sha_manifest_path = tmp_path / "manifest-bad-sha.json"
    bad_sha_manifest_path.write_text(json.dumps(bad_sha_manifest), encoding="utf-8")
    rc_bad_sha = backup_lib.main(
        [
            "verify-restored-refs",
            "--manifest",
            str(bad_sha_manifest_path),
            "--refs-json",
            str(refs_json_path),
            "--asr-dir",
            str(asr_dir),
            "--aux-bucket",
            "dalton-asr",
        ]
    )
    assert rc_bad_sha == 1
    out_bad_sha = json.loads(capsys.readouterr().out)
    assert out_bad_sha["ok"] is False
    sha_codes = {e["code"] for e in out_bad_sha["errors"]}
    assert "sha256_mismatch" in sha_codes
    assert "missing_in_target_bucket" not in sha_codes

    # 3d. Target bucket is MISSING expired_audio:
    #     - Under --refs-json offline mode, even though manifest & refs-json both list key_exp
    #       as expired, it STILL fails with missing_in_target_bucket (AND still reports size/sha mismatch);
    #     - Under DB-connected mode, valid archive passes with expired_by_rule_count=1 while
    #       corrupted size/SHA still fails with size_mismatch/sha256_mismatch!
    monkeypatch.setattr(
        storage_refs,
        "_build_target_s3_clients_for_reconcile",
        create_autospec(
            orig_builder,
            return_value={
                "dalton-asr": _make_autospec_target_s3({"dalton-asr": {key_live: live_audio}})
            },
        ),
    )
    rc_offline_missing = backup_lib.main(
        [
            "verify-restored-refs",
            "--backup-set",
            str(published_ok.set_path),
            "--refs-json",
            str(refs_json_path),
            "--asr-dir",
            str(asr_dir),
            "--aux-bucket",
            "dalton-asr",
        ]
    )
    assert rc_offline_missing == 1
    out_offline_missing = json.loads(capsys.readouterr().out)
    assert out_offline_missing["ok"] is False
    assert out_offline_missing["expired_by_rule_count"] == 0
    assert any(
        e["code"] == "missing_in_target_bucket" and e["object_key"] == f"dalton-asr/{key_exp}"
        for e in out_offline_missing["errors"]
    )
    assert storage_refs.OFFLINE_REFS_JSON_NO_EXPIRED_EXEMPTION_NOTE in out_offline_missing["notes"]

    # Direct reconcile_inventory_against_manifest (default allow_expired_exemption=True) still
    # checks size & SHA-256 on snapshot-enumerated expired overlap when exempted
    rep_direct_bad_sha = storage_refs.reconcile_inventory_against_manifest(
        inv,
        bad_sha_manifest["objects"],
        bucket_targets={"asr": ("dalton-asr", ""), "chat_upload": ("dalton-asr", "")},
        asr_jobs_dir=asr_dir,
        expired_by_rule_objects=bad_sha_manifest["expired_by_rule_objects"],
        target_bucket_objects={("dalton-asr", key_live): {"size": len(live_audio)}},
        verify_target_buckets=True,
    )
    assert rep_direct_bad_sha.ok is False
    assert {e.code for e in rep_direct_bad_sha.errors} == {"sha256_mismatch"}
    assert len(rep_direct_bad_sha.expired_by_rule) == 1


# ---------------------------------------------------------------------------
# R3 Item 6: backup.sh verifies python-dotenv on selected Python interpreter
#            and fails clearly without silent fallback (incl. legacy mode)
# ---------------------------------------------------------------------------


def test_backup_sh_fails_clearly_without_venv_when_python_lacks_dotenv_including_legacy(
    tmp_path: Path,
) -> None:
    """R3 Item 6: When no repo ``.venv`` exists and system Python lacks ``python-dotenv``
    (or when ``DALTON_REPO_PYTHON`` / ``.venv`` lacks ``python-dotenv``), ``backup.sh``
    MUST abort immediately with a clear error pointing to ``.venv`` / ``DALTON_REPO_PYTHON``
    without silently falling back to another interpreter — covering both consistent and
    legacy backup modes."""
    fake_repo = tmp_path / "repo-no-venv"
    ops_dir = fake_repo / "scripts" / "dalton" / "ops"
    prod_dir = ops_dir / "prod"
    prod_dir.mkdir(parents=True)

    shutil.copy2(PROD_BACKUP_SH, prod_dir / "backup.sh")
    shutil.copy2(REPO_ROOT / "scripts/dalton/ops/backup_lib.py", ops_dir / "backup_lib.py")

    # Isolated Python wrapper guaranteed to fail `import dotenv` regardless of host site-packages
    no_dotenv_py = tmp_path / "python-no-dotenv"
    no_dotenv_py.write_text(
        f"#!/usr/bin/env bash\nexec {sys.executable!r} -I -S \"$@\"\n",
        encoding="utf-8",
    )
    no_dotenv_py.chmod(0o755)

    # Confirm the wrapper truly fails `import dotenv`
    probe = subprocess.run(
        [str(no_dotenv_py), "-c", "import dotenv"],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert probe.returncode != 0

    docker_marker = tmp_path / "docker-invoked.log"

    def _run_backup(
        script_path: Path,
        *,
        repo_dir: Path,
        extra_env: dict[str, str],
    ) -> subprocess.CompletedProcess[str]:
        env = {
            "PATH": "/usr/bin:/bin",
            "HOME": str(tmp_path),
            "DALTON_REPO_ROOT": str(repo_dir),
            "DALTON_BACKUP_DIR": str(tmp_path / "pg-backups"),
            "DALTON_BACKUP_ROOT": str(tmp_path / "backups"),
            "DALTON_PG_BACKUP_NEXT_ID_FILE": str(tmp_path / "next-id"),
            "DALTON_PG_BACKUP_ACTIVE_ID_FILE": str(tmp_path / "active-id"),
            "FAKE_DOCKER_LOG": str(docker_marker),
        }
        env.update(extra_env)
        wrapper_cmd = (
            'docker() { printf "invoked\\n" >> "${FAKE_DOCKER_LOG}"; }\n'
            "export -f docker\n"
            f'/bin/bash "{script_path}" --skip-mount-check\n'
        )
        return subprocess.run(
            ["/bin/bash", "-c", wrapper_cmd],
            env=env,
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )

    # 6a. No .venv + system Python fallback (simulated without /opt/homebrew/bin/python3
    #     by copying backup.sh with Homebrew path redirected to a missing dir so resolve_py
    #     exercises the real system python3 fallback on hosts where Homebrew happens to have dotenv)
    #     — tested for BOTH consistent mode and legacy mode (via .env and via env var).
    no_brew_backup_sh = prod_dir / "backup_no_brew.sh"
    fake_sys_bin = tmp_path / "sys-bin"
    fake_sys_bin.mkdir()
    shutil.copy2(no_dotenv_py, fake_sys_bin / "python3")
    script_src = PROD_BACKUP_SH.read_text(encoding="utf-8")
    assert 'elif [[ -x "/opt/homebrew/bin/python3" ]]; then' in script_src
    no_brew_src = script_src.replace(
        "/opt/homebrew/bin/python3",
        str(tmp_path / "nonexistent-homebrew-python3"),
    ).replace(
        'export PATH="/usr/local/bin:/opt/homebrew/bin:/Applications/Docker.app/Contents/Resources/bin:/usr/bin:/bin:/usr/sbin:/sbin:${PATH:-}"',
        f'export PATH="{fake_sys_bin}:/usr/bin:/bin"',
    )
    no_brew_backup_sh.write_text(no_brew_src, encoding="utf-8")
    no_brew_backup_sh.chmod(0o755)

    for case_name, dotenv_body, env_override in (
        ("consistent", "POSTGRES_USER=dalton\nPOSTGRES_DB=dalton\n", {}),
        (
            "legacy_from_dotenv",
            "POSTGRES_USER=dalton\nPOSTGRES_DB=dalton\nDALTON_BACKUP_SET_MODE=legacy\n",
            {},
        ),
        (
            "legacy_from_env",
            "POSTGRES_USER=dalton\nPOSTGRES_DB=dalton\n",
            {"DALTON_BACKUP_SET_MODE": "legacy"},
        ),
    ):
        (fake_repo / ".env").write_text(dotenv_body, encoding="utf-8")
        proc = _run_backup(no_brew_backup_sh, repo_dir=fake_repo, extra_env=env_override)
        assert proc.returncode != 0, f"[{case_name}] expected failure, got rc=0"
        assert "python-dotenv" in proc.stderr, f"[{case_name}] stderr={proc.stderr!r}"
        assert "请用仓库 .venv 或设置 DALTON_REPO_PYTHON" in proc.stderr, (
            f"[{case_name}] stderr={proc.stderr!r}"
        )
        assert "set=" in proc.stderr, f"[{case_name}] missing set= in stderr={proc.stderr!r}"
        assert not docker_marker.exists(), f"[{case_name}] docker must not run on python check failure"

    # 6b. Real unmodified backup.sh with repo .venv present (valid), yet DALTON_REPO_PYTHON
    #     explicitly points to a Python lacking python-dotenv -> MUST NOT silently fall back to .venv!
    repo_with_venv = tmp_path / "repo-with-venv"
    venv_bin = repo_with_venv / ".venv" / "bin"
    venv_ops = repo_with_venv / "scripts" / "dalton" / "ops"
    venv_prod = venv_ops / "prod"
    venv_bin.mkdir(parents=True)
    venv_prod.mkdir(parents=True)
    shutil.copy2(PROD_BACKUP_SH, venv_prod / "backup.sh")
    shutil.copy2(REPO_ROOT / "scripts/dalton/ops/backup_lib.py", venv_ops / "backup_lib.py")
    (venv_bin / "python").symlink_to(Path(sys.executable))
    (repo_with_venv / ".env").write_text(
        "POSTGRES_USER=dalton\nDALTON_BACKUP_SET_MODE=legacy\n", encoding="utf-8"
    )

    proc_explicit = _run_backup(
        venv_prod / "backup.sh",
        repo_dir=repo_with_venv,
        extra_env={"DALTON_REPO_PYTHON": str(no_dotenv_py)},
    )
    assert proc_explicit.returncode != 0
    assert "请用仓库 .venv 或设置 DALTON_REPO_PYTHON" in proc_explicit.stderr
    assert not docker_marker.exists()

    # 6c. Repo .venv/bin/python itself lacks python-dotenv -> MUST NOT silently fall back
    #     to /opt/homebrew/bin/python3 even if Homebrew Python has python-dotenv!
    (venv_bin / "python").unlink()
    shutil.copy2(no_dotenv_py, venv_bin / "python")
    proc_broken_venv = _run_backup(
        venv_prod / "backup.sh",
        repo_dir=repo_with_venv,
        extra_env={},
    )
    assert proc_broken_venv.returncode != 0
    assert "请用仓库 .venv 或设置 DALTON_REPO_PYTHON" in proc_broken_venv.stderr
    assert not docker_marker.exists()


# ---------------------------------------------------------------------------
# R4 Item 1: --refs-json offline verification grants NO expired exemption
# ---------------------------------------------------------------------------


def test_refs_json_offline_verification_grants_no_expired_exemption_even_when_both_lists_agree(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """R4 Item 1: Offline ``--refs-json`` verification does not query the restored DB
    and therefore NEVER grants expired-by-rule exemptions: even when BOTH manifest and
    ``--refs-json`` register the missing archived object as expired (including when both
    agree on a wrong ``row_id`` absent from ``references``), target-bucket absence MUST
    fail with ``missing_in_target_bucket`` and note that DB-connected verification is
    required for expiry exemptions. DB-connected verification keeps current behavior."""
    _clear_storage_env_and_set_aux(monkeypatch)

    live_audio = b"r4-live-audio-bytes"
    missing_audio = b"r4-missing-expired-audio-bytes"
    key_live = "transcriptions/ws1/job-r4-live/source/live.m4a"
    key_missing = "transcriptions/ws1/job-r4-missing/source/old.m4a"

    # Both manifest and --refs-json register key_missing as expired under a wrong row_id
    # that does NOT appear in inventory.references (exact Codex R3 Row 1 scenario).
    spoofed_exp = storage_refs.ExpiredByRuleObject(
        bucket="dalton-asr",
        key=key_missing,
        consumer="dalton_transcription_jobs",
        rule_id=storage_bucket_rules.RULE_ID_TRANSCRIPTION_AUDIO_EXPIRE,
        row_id="job-r4-wrong-row",
        expected_size=len(missing_audio),
        expected_sha256=_sha(missing_audio),
    )
    published = _publish_test_backup_set(
        tmp_path,
        objects=[
            ("dalton-asr", key_live, live_audio),
            ("dalton-asr", key_missing, missing_audio),
        ],
        expired_by_rule=[spoofed_exp],
        backup_set_id="20261129-020000",
    )

    refs_inv = storage_refs.SnapshotRefInventory(
        references=[
            storage_refs.ObjectReference(
                consumer="dalton_transcription_jobs",
                bucket_role="asr",
                object_key=key_live,
                row_id="job-r4-live",
                expected_size=len(live_audio),
                expected_sha256=_sha(live_audio),
                check_mode="strict",
            )
        ],
        skipped_expired={"dalton_transcription_jobs": 1},
        expired_by_rule_objects=[spoofed_exp],
    )
    refs_json_path = tmp_path / "r4-offline-refs.json"
    refs_json_path.write_text(json.dumps(refs_inv.to_dict()), encoding="utf-8")

    # Target bucket has ONLY live_audio (missing_audio is absent)
    orig_builder = storage_refs._build_target_s3_clients_for_reconcile
    monkeypatch.setattr(
        storage_refs,
        "_build_target_s3_clients_for_reconcile",
        create_autospec(
            orig_builder,
            return_value={
                "dalton-asr": _make_autospec_target_s3({"dalton-asr": {key_live: live_audio}})
            },
        ),
    )

    # 1a. backup_lib verify-restored-refs --refs-json -> MUST FAIL (exit 1)
    rc_vrr = backup_lib.main(
        [
            "verify-restored-refs",
            "--backup-set",
            str(published.set_path),
            "--refs-json",
            str(refs_json_path),
            "--aux-bucket",
            "dalton-asr",
        ]
    )
    assert rc_vrr == 1
    out_vrr = json.loads(capsys.readouterr().out)
    assert out_vrr["ok"] is False
    assert out_vrr["expired_by_rule_count"] == 0
    assert "离线校验不做过期豁免，需要豁免时请用连接恢复后数据库的校验方式" in out_vrr["notes"]
    missing_errs = [
        e
        for e in out_vrr["errors"]
        if e["code"] == "missing_in_target_bucket" and e["object_key"] == f"dalton-asr/{key_missing}"
    ]
    assert len(missing_errs) == 1
    assert "离线校验不做过期豁免，需要豁免时请用连接恢复后数据库的校验方式" in missing_errs[0]["detail"]

    # 1b. storage_refs reconcile --refs-json --verify-target-buckets -> MUST ALSO FAIL (exit 1)
    rc_cli = storage_refs.main(
        [
            "reconcile",
            "--manifest",
            str(published.manifest_path),
            "--refs-json",
            str(refs_json_path),
            "--verify-target-buckets",
            "--aux-bucket",
            "dalton-asr",
        ]
    )
    assert rc_cli == storage_refs.EXIT_REFERENCES_FOUND
    out_cli = json.loads(capsys.readouterr().out)
    assert out_cli["ok"] is False
    assert out_cli["expired_by_rule_count"] == 0
    assert "离线校验不做过期豁免，需要豁免时请用连接恢复后数据库的校验方式" in out_cli["notes"]
    assert any(
        e["code"] == "missing_in_target_bucket" and e["object_key"] == f"dalton-asr/{key_missing}"
        for e in out_cli["errors"]
    )

    # 1c. DB-connected verification (no --refs-json) keeps current behavior:
    #     - When DB does NOT have job-r4-wrong-row pointing to key_missing -> FAILS
    #     - When DB DOES have job-r4-wrong-row pointing to key_missing -> PASSES with exemption
    now = datetime(2026, 11, 29, 0, 0, 0, tzinfo=timezone.utc)
    asr_dir = tmp_path / "r4-asr-dir"
    for jid in ("job-r4-live", "job-r4-wrong-row"):
        jd = asr_dir / jid
        jd.mkdir(parents=True)
        (jd / "state.json").write_text(json.dumps({"status": "succeeded"}), encoding="utf-8")
        (jd / "result.json").write_text(json.dumps({"text": "ok"}), encoding="utf-8")

    live_row = {
        "job_id": "job-r4-live",
        "status": "succeeded",
        "source_object_key": key_live,
        "source_size_bytes": len(live_audio),
        "source_sha256": _sha(live_audio),
        "usage": {"upload": {"completed": True}},
        "completed_at": now - timedelta(days=1),
    }
    monkeypatch.setattr(
        storage_refs,
        "_open_cli_readonly_connection",
        _make_autospec_db_opener([live_row]),
    )
    rc_db_unconfirmed = backup_lib.main(
        [
            "verify-restored-refs",
            "--backup-set",
            str(published.set_path),
            "--asr-dir",
            str(asr_dir),
            "--aux-bucket",
            "dalton-asr",
        ]
    )
    assert rc_db_unconfirmed == 1
    out_db_unconfirmed = json.loads(capsys.readouterr().out)
    assert out_db_unconfirmed["ok"] is False
    assert out_db_unconfirmed["notes"] == []
    assert any(
        e["code"] == "missing_in_target_bucket" and e["object_key"] == f"dalton-asr/{key_missing}"
        for e in out_db_unconfirmed["errors"]
    )

    matched_row = {
        "job_id": "job-r4-wrong-row",
        "status": "succeeded",
        "source_object_key": key_missing,
        "source_size_bytes": len(missing_audio),
        "source_sha256": _sha(missing_audio),
        "usage": {"upload": {"completed": True}},
        "completed_at": now - timedelta(days=14),
    }
    monkeypatch.setattr(
        storage_refs,
        "_open_cli_readonly_connection",
        _make_autospec_db_opener([live_row, matched_row]),
    )
    rc_db_confirmed = backup_lib.main(
        [
            "verify-restored-refs",
            "--backup-set",
            str(published.set_path),
            "--asr-dir",
            str(asr_dir),
            "--aux-bucket",
            "dalton-asr",
        ]
    )
    assert rc_db_confirmed == 0
    out_db_confirmed = json.loads(capsys.readouterr().out)
    assert out_db_confirmed["ok"] is True
    assert out_db_confirmed["expired_by_rule_count"] == 1
    assert out_db_confirmed["notes"] == []
