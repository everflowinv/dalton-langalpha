#!/usr/bin/env python3
"""Scan CI logs and upload artifacts for leaked `.env` secrets and one-time runtime tokens.

Uses the exact same ``python-dotenv`` (``dotenv_values(..., interpolate=True)``) parser as
``scripts/dalton/ops/backup_lib.py`` so expanded values are included in the scan vocabulary
and any unparseable credential source blocks upload fail-closed.
Never prints or returns any secret value — only offending file paths and key names.
"""

from __future__ import annotations

import argparse
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
import fnmatch
import gzip
import json
import os
from pathlib import Path
import re
import shutil
import sys
from urllib.parse import quote, unquote, urlsplit
import zlib

_REPO_ROOT = Path(__file__).resolve().parents[3]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from scripts.dalton.ops.backup_lib import DotenvParseError, parse_dotenv_file  # noqa: E402

KNOWN_SECRET_ENV_KEYS: frozenset[str] = frozenset(
    {
        "DB_PASSWORD",
        "POSTGRES_PASSWORD",
        "REDIS_PASSWORD",
        "MINIO_ROOT_USER",
        "MINIO_ROOT_PASSWORD",
        "STORAGE_ACCESS_KEY_ID",
        "STORAGE_SECRET_ACCESS_KEY",
        "S3_ACCESS_KEY_ID",
        "S3_SECRET_ACCESS_KEY",
        "AWS_ACCESS_KEY_ID",
        "AWS_SECRET_ACCESS_KEY",
        "AWS_SESSION_TOKEN",
        "DALTON_ASR_STORAGE_ACCESS_KEY_ID",
        "DALTON_ASR_STORAGE_SECRET_ACCESS_KEY",
        "DALTON_CHAT_UPLOAD_STORAGE_ACCESS_KEY_ID",
        "DALTON_CHAT_UPLOAD_STORAGE_SECRET_ACCESS_KEY",
        "DALTON_CHAT_UPLOAD_SIGNING_SECRET",
        "DALTON_TRANSCRIPTION_TOKEN",
        "DALTON_TRANSCRIPTION_TICKET_SECRET",
        "DALTON_WHISPER_API_KEY",
        "INTERNAL_SERVICE_TOKEN",
        "BYOK_ENCRYPTION_KEY",
        "EGRESS_RELAY_SECRET",
        "JWT_SIGNING_SECRET",
        "BOOTSTRAP_SETUP_TOKEN",
        "DALTON_RESEARCH_HOST_TOKEN",
        "DALTON_RESEARCH_ADMIN_TOKEN",
        "LANGALPHA_OWNER_SECRET",
    }
)

_SECRET_ENV_KEY_RE = re.compile(
    r"(?:^|_)(?:"
    r"TOKEN|SECRET|PASSWORD|PASSWD|PASSPHRASE|CREDENTIAL|CREDENTIALS|"
    r"API_KEY|APIKEY|ACCESS_KEY|ACCESS_KEY_ID|SECRET_KEY|SECRET_ACCESS_KEY|"
    r"PRIVATE_KEY|ENCRYPTION_KEY|SIGNING_KEY|AUTH_KEY|BEARER|MINIO_ROOT_USER"
    r")(?:$|_)",
    re.IGNORECASE,
)

_URL_SECRET_KEYS: frozenset[str] = frozenset({"DATABASE_URL", "REDIS_URL"})

_NON_SECRET_LITERAL_VALUES: frozenset[str] = frozenset(
    {"", "true", "false", "yes", "no", "on", "off", "null", "none", "0", "1"}
)

_BINARY_SKIP_SUFFIXES: frozenset[str] = frozenset(
    {".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico", ".bmp", ".woff", ".woff2"}
)

_ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_SAFE_LABEL_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,128}$")
_JSON_LABEL_EXTRACT_RE = re.compile(r'"label"\s*:\s*"([A-Za-z0-9_.:-]{1,128})"')


@dataclass(frozen=True)
class SourceParseFailure:
    """One credential source parse failure (never contains any secret value)."""

    file: str
    key: str


class SecretSourceParseError(ValueError):
    """Raised when an existing credential source file fails to parse (never embeds values)."""

    def __init__(self, failures: Sequence[SourceParseFailure]) -> None:
        self.failures: tuple[SourceParseFailure, ...] = tuple(failures)
        summary = ", ".join(f"{f.file}: {f.key}" for f in self.failures)
        super().__init__(f"failed to parse credential source(s): {summary}")


@dataclass(frozen=True)
class LeakHit:
    """One secret match in a scanned file (never contains the secret value)."""

    file: str
    key: str


class GzipDecompressError(OSError):
    """Raised when a gzip log/artifact fails decompression (filename only, never content)."""


@dataclass(frozen=True)
class ScanResult:
    """Summary of scanning CI artifacts and logs for leaked secrets."""

    files_scanned: int
    secrets_checked: int
    hits: tuple[LeakHit, ...]
    read_errors: tuple[str, ...] = ()
    decompress_errors: tuple[str, ...] = ()
    skipped_files: tuple[str, ...] = ()
    verified_files: tuple[Path, ...] = ()

    @property
    def ok(self) -> bool:
        return (
            len(self.hits) == 0
            and len(self.read_errors) == 0
            and len(self.decompress_errors) == 0
        )


def is_secret_env_key(key: str) -> bool:
    """Return True if ``key`` names a secret/credential/token/key in `.env`."""
    clean = (key or "").strip()
    if not clean:
        return False
    upper = clean.upper()
    if upper in KNOWN_SECRET_ENV_KEYS:
        return True
    if upper.endswith("_KEY_PREFIX"):
        return False
    return bool(_SECRET_ENV_KEY_RE.search(upper))


def extract_secrets_from_env_map(
    env_map: Mapping[str, str],
    *,
    min_secret_len: int = 8,
    source_name: str = ".env",
) -> list[tuple[str, str]]:
    """Extract all secret ``(key, value)`` pairs from a parsed `.env` mapping."""
    out: list[tuple[str, str]] = []
    failures: list[SourceParseFailure] = []
    for key, raw_val in env_map.items():
        val = (raw_val or "").strip()
        if not val or val.lower() in _NON_SECRET_LITERAL_VALUES:
            continue
        if is_secret_env_key(key) and len(val) >= min_secret_len:
            out.append((key, val))
        if key.upper() in _URL_SECRET_KEYS and "://" in val:
            try:
                parsed = urlsplit(val)
            except ValueError:
                failures.append(SourceParseFailure(file=source_name, key=key))
                continue
            if parsed.password:
                pwd = unquote(parsed.password).strip()
                if len(pwd) >= min_secret_len and pwd.lower() not in _NON_SECRET_LITERAL_VALUES:
                    out.append((f"{key}:password", pwd))
    if failures:
        raise SecretSourceParseError(failures)
    return out


def parse_env_file_for_secrets(
    env_path: Path,
    *,
    min_secret_len: int = 8,
) -> list[tuple[str, str]]:
    """Read ``env_path`` via ``python-dotenv`` (interpolated) and extract all secret key values.

    Raises :class:`SecretSourceParseError` (filename & key name only, never values) if the
    file exists yet cannot be parsed cleanly.
    """
    if not env_path.exists():
        return []
    if not env_path.is_file():
        raise SecretSourceParseError([SourceParseFailure(file=env_path.name, key="<file>")])
    try:
        env_map = parse_dotenv_file(env_path)
    except DotenvParseError as exc:
        key_label = exc.key or "<dotenv>"
        raise SecretSourceParseError(
            [SourceParseFailure(file=env_path.name, key=key_label)]
        ) from exc
    return extract_secrets_from_env_map(
        env_map,
        min_secret_len=min_secret_len,
        source_name=env_path.name,
    )


def _extract_safe_runtime_label(raw_line: str) -> str:
    """Best-effort extract a safe key/label name from a malformed runtime-secrets line."""
    stripped = raw_line.strip()
    if stripped.startswith("{"):
        m = _JSON_LABEL_EXTRACT_RE.search(stripped)
        if m:
            return m.group(1)
        return "<jsonl>"
    if "=" in stripped:
        cand = stripped.split("=", 1)[0].strip()
        if _ENV_KEY_RE.fullmatch(cand):
            return cand
    return "<runtime_secrets>"


def load_runtime_secrets_file(
    secrets_path: Path,
    *,
    min_secret_len: int = 8,
) -> list[tuple[str, str]]:
    """Load runtime-generated one-time tokens from JSONL (``{label, value}``) or ``KEY=VAL`` lines.

    Raises :class:`SecretSourceParseError` (filename & key name only, never values) if the
    file exists yet contains unparseable lines.
    """
    if not secrets_path.exists():
        return []
    if not secrets_path.is_file():
        raise SecretSourceParseError([SourceParseFailure(file=secrets_path.name, key="<file>")])
    try:
        raw_bytes = secrets_path.read_bytes()
    except OSError as exc:
        raise SecretSourceParseError(
            [SourceParseFailure(file=secrets_path.name, key="<read>")]
        ) from exc
    if b"\x00" in raw_bytes:
        raise SecretSourceParseError(
            [SourceParseFailure(file=secrets_path.name, key="<binary>")]
        )
    try:
        text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise SecretSourceParseError(
            [SourceParseFailure(file=secrets_path.name, key="<encoding>")]
        ) from exc

    loaded: list[tuple[str, str]] = []
    failures: list[SourceParseFailure] = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("{"):
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                failures.append(
                    SourceParseFailure(
                        file=secrets_path.name,
                        key=_extract_safe_runtime_label(line),
                    )
                )
                continue
            if not isinstance(obj, dict):
                failures.append(SourceParseFailure(file=secrets_path.name, key="<jsonl>"))
                continue
            raw_label = obj.get("label")
            raw_val = obj.get("value")
            if not isinstance(raw_label, str) or not isinstance(raw_val, str):
                safe_k = (
                    raw_label.strip()
                    if isinstance(raw_label, str) and _SAFE_LABEL_RE.fullmatch(raw_label.strip())
                    else "<jsonl>"
                )
                failures.append(SourceParseFailure(file=secrets_path.name, key=safe_k))
                continue
            label = raw_label.strip()
            val = raw_val.strip()
            if not label:
                failures.append(SourceParseFailure(file=secrets_path.name, key="<jsonl>"))
                continue
            if len(val) >= min_secret_len:
                loaded.append((label, val))
            continue
        if "=" in line:
            k, v = line.split("=", 1)
            label = k.strip()
            if not _ENV_KEY_RE.fullmatch(label):
                failures.append(
                    SourceParseFailure(file=secrets_path.name, key="<runtime_secrets>")
                )
                continue
            val = v.strip()
            if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
                val = val[1:-1]
            if len(val) >= min_secret_len:
                loaded.append((label, val))
            continue
        failures.append(
            SourceParseFailure(file=secrets_path.name, key=_extract_safe_runtime_label(line))
        )

    if failures:
        raise SecretSourceParseError(failures)
    return loaded


def collect_secrets(
    *,
    env_files: Sequence[Path] = (),
    runtime_secrets_files: Sequence[Path] = (),
    extra_secrets: Sequence[tuple[str, str]] = (),
    min_secret_len: int = 8,
) -> list[tuple[str, str]]:
    """Collect deduplicated ``(key_label, secret_pattern)`` pairs across all sources.

    Raises :class:`SecretSourceParseError` if ANY existing source file fails to parse.
    """
    raw_entries: list[tuple[str, str]] = []
    parse_failures: list[SourceParseFailure] = []
    for env_path in env_files:
        try:
            raw_entries.extend(parse_env_file_for_secrets(env_path, min_secret_len=min_secret_len))
        except SecretSourceParseError as exc:
            parse_failures.extend(exc.failures)
    for rt_path in runtime_secrets_files:
        try:
            raw_entries.extend(load_runtime_secrets_file(rt_path, min_secret_len=min_secret_len))
        except SecretSourceParseError as exc:
            parse_failures.extend(exc.failures)
    if parse_failures:
        raise SecretSourceParseError(parse_failures)

    for label, val in extra_secrets:
        clean_label = (label or "").strip()
        clean_val = (val or "").strip()
        if clean_label and len(clean_val) >= min_secret_len:
            raw_entries.append((clean_label, clean_val))

    deduped: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for label, val in raw_entries:
        if (label, val) not in seen:
            seen.add((label, val))
            deduped.append((label, val))
        encoded = quote(val, safe="")
        if encoded != val and len(encoded) >= min_secret_len and (label, encoded) not in seen:
            seen.add((label, encoded))
            deduped.append((label, encoded))
    return deduped


def _matches_any_glob(rel_path: str, name: str, globs: Sequence[str]) -> bool:
    for pat in globs:
        if fnmatch.fnmatch(rel_path, pat) or fnmatch.fnmatch(name, pat):
            return True
    return False


def _is_skipped_file_type(path: Path) -> bool:
    return path.suffix.lower() in _BINARY_SKIP_SUFFIXES


def _decode_scannable_bytes(path: Path, raw: bytes) -> str | None:
    if _is_skipped_file_type(path):
        return None
    data = raw
    if path.suffix.lower() == ".gz" or data.startswith(b"\x1f\x8b"):
        if not data:
            # A zero-byte .gz has no gzip header (the writer failed before
            # emitting it); gzip.decompress(b"") would return b"" and pass.
            raise GzipDecompressError(path.name or str(path))
        try:
            data = gzip.decompress(data)
        except (OSError, EOFError, zlib.error) as exc:
            raise GzipDecompressError(path.name or str(path)) from exc
    return data.decode("utf-8", errors="replace")


def _read_scannable_text(path: Path) -> str | None:
    if _is_skipped_file_type(path):
        return None
    raw = path.read_bytes()
    return _decode_scannable_bytes(path, raw)


def _safe_stage_relpath(display_name: str, index: int) -> Path:
    parts = [p for p in Path(display_name).parts if p not in ("", ".", "..", "/")]
    if not parts:
        return Path(f"artifact-{index}.log")
    return Path(*parts)


def load_file_list(list_path: Path) -> list[Path]:
    """Read newline-delimited file paths from a shared scan/upload manifest."""
    raw = list_path.read_text(encoding="utf-8")
    out: list[Path] = []
    for raw_line in raw.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        out.append(Path(line))
    return out


def scan_paths_for_secrets(
    targets: Sequence[Path],
    secrets: Sequence[tuple[str, str]],
    *,
    exclude_globs: Sequence[str] = ("*.dump",),
    skip_paths: Iterable[Path] = (),
    file_list: Sequence[Path] = (),
    stage_dir: Path | None = None,
) -> ScanResult:
    """Scan all files in ``targets`` and ``file_list`` for ``secrets``.

    Fail-closed on unreadable files and corrupt gzip payloads:
    - Any ``OSError`` while enumerating or reading an upload-eligible file is recorded in
      ``read_errors`` (filename only) and causes ``result.ok`` to be ``False``.
    - Any gzip decompression error is recorded in ``decompress_errors`` (filename only,
      without falling back to scanning compressed bytes) and causes ``result.ok`` to be ``False``.
    - Skipped binary file types (``_BINARY_SKIP_SUFFIXES``) are recorded in ``skipped_files``
      and explicitly excluded from ``verified_files`` / ``stage_dir``.
    - Only files that successfully completed content inspection with zero leaks are staged
      into ``stage_dir`` and returned in ``verified_files``.
    Returns :class:`ScanResult` containing only filenames and key labels (never values).
    """
    skip_resolved: set[Path] = set()
    for sp in skip_paths:
        try:
            skip_resolved.add(sp.resolve())
        except OSError:
            pass

    files_to_scan: list[tuple[str, Path]] = []
    seen_files: set[Path] = set()
    read_errors: list[str] = []
    seen_read_errors: set[str] = set()
    decompress_errors: list[str] = []
    seen_decompress_errors: set[str] = set()
    skipped_files: list[str] = []
    seen_skipped_files: set[str] = set()

    def _record_read_error(label: str) -> None:
        clean = str(label or "").strip() or "<unknown>"
        if clean not in seen_read_errors:
            seen_read_errors.add(clean)
            read_errors.append(clean)

    def _record_decompress_error(label: str) -> None:
        clean = str(label or "").strip() or "<unknown>"
        if clean not in seen_decompress_errors:
            seen_decompress_errors.add(clean)
            decompress_errors.append(clean)

    def _record_skipped_file(label: str) -> None:
        clean = str(label or "").strip() or "<unknown>"
        if clean not in seen_skipped_files:
            seen_skipped_files.add(clean)
            skipped_files.append(clean)

    def _add_candidate(display_name: str, path: Path) -> None:
        if _matches_any_glob(display_name, path.name, exclude_globs):
            return
        if _is_skipped_file_type(path):
            _record_skipped_file(display_name)
            return
        try:
            resolved = path.resolve()
        except OSError:
            _record_read_error(display_name)
            return
        if resolved in skip_resolved or resolved in seen_files:
            return
        seen_files.add(resolved)
        files_to_scan.append((display_name, path))

    for listed_path in file_list:
        display_name = listed_path.name or str(listed_path)
        if _matches_any_glob(display_name, listed_path.name, exclude_globs):
            continue
        if _is_skipped_file_type(listed_path):
            _record_skipped_file(display_name)
            continue
        try:
            is_dir = listed_path.is_dir()
        except OSError:
            _record_read_error(display_name)
            continue
        if is_dir:
            _record_read_error(display_name)
            continue
        _add_candidate(display_name, listed_path)

    for target in targets:
        try:
            is_dir = target.is_dir()
            is_file = target.is_file()
            exists = target.exists() or target.is_symlink()
        except OSError:
            _record_read_error(target.name or str(target))
            continue

        if is_file:
            _add_candidate(target.name, target)
        elif is_dir:
            def _on_walk_error(exc: OSError, _base: Path = target) -> None:
                raw_fn = getattr(exc, "filename", None)
                if raw_fn:
                    p = Path(str(raw_fn))
                    try:
                        rel_err = p.relative_to(_base).as_posix()
                    except ValueError:
                        rel_err = p.name or str(p)
                    _record_read_error(rel_err)
                else:
                    _record_read_error(_base.name or str(_base))

            for dirpath, dirnames, filenames in os.walk(target, onerror=_on_walk_error):
                dirnames.sort()
                filenames.sort()
                dir_p = Path(dirpath)
                for fname in filenames:
                    fpath = dir_p / fname
                    rel = fpath.relative_to(target).as_posix()
                    if _matches_any_glob(rel, fname, exclude_globs):
                        continue
                    try:
                        if fpath.is_dir():
                            continue
                    except OSError:
                        _record_read_error(rel)
                        continue
                    _add_candidate(rel, fpath)
        elif exists:
            # Broken symlink or unreadable special path inside explicit targets
            _record_read_error(target.name or str(target))

    hits: list[LeakHit] = []
    seen_hits: set[tuple[str, str]] = set()
    scanned_count = 0
    verified_payloads: list[tuple[str, Path, bytes]] = []

    for display_name, fpath in files_to_scan:
        if _is_skipped_file_type(fpath):
            _record_skipped_file(display_name)
            continue
        try:
            raw = fpath.read_bytes()
        except OSError:
            _record_read_error(display_name)
            continue
        try:
            content = _decode_scannable_bytes(fpath, raw)
        except (GzipDecompressError, OSError, EOFError, zlib.error):
            _record_decompress_error(display_name)
            continue
        if content is None:
            _record_skipped_file(display_name)
            continue
        scanned_count += 1
        file_has_hit = False
        for key_label, secret_val in secrets:
            if secret_val in content:
                file_has_hit = True
                if (display_name, key_label) not in seen_hits:
                    seen_hits.add((display_name, key_label))
                    hits.append(LeakHit(file=display_name, key=key_label))
        if not file_has_hit:
            verified_payloads.append((display_name, fpath, raw))

    hits.sort(key=lambda h: (h.file, h.key))
    read_errors.sort()
    decompress_errors.sort()
    skipped_files.sort()

    verified_files: list[Path] = []
    if not hits and not read_errors and not decompress_errors:
        if stage_dir is not None:
            if stage_dir.exists():
                shutil.rmtree(stage_dir)
            stage_dir.mkdir(parents=True, exist_ok=True)
            for idx, (display_name, _src_path, raw) in enumerate(verified_payloads):
                dest = stage_dir / _safe_stage_relpath(display_name, idx)
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(raw)
                verified_files.append(dest.resolve())
        else:
            verified_files = [src_path.resolve() for _, src_path, _ in verified_payloads]
    elif stage_dir is not None and stage_dir.exists():
        shutil.rmtree(stage_dir)

    return ScanResult(
        files_scanned=scanned_count,
        secrets_checked=len(secrets),
        hits=tuple(hits),
        read_errors=tuple(read_errors),
        decompress_errors=tuple(decompress_errors),
        skipped_files=tuple(skipped_files),
        verified_files=tuple(verified_files),
    )


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Scan CI artifacts and logs for leaked .env secrets and runtime-generated "
            "one-time tokens before upload (prints filenames and key names only)."
        )
    )
    parser.add_argument(
        "--artifacts-dir",
        action="append",
        default=[],
        help="Artifact directory to scan recursively (repeatable).",
    )
    parser.add_argument(
        "--log-file",
        action="append",
        default=[],
        help="Individual log file to scan (repeatable).",
    )
    parser.add_argument(
        "--file-list",
        action="append",
        default=[],
        help="Path to a newline-delimited list of files to scan (repeatable).",
    )
    parser.add_argument(
        "--env-file",
        action="append",
        default=[],
        help="Path to a .env file whose secret values must not appear in scanned files (repeatable).",
    )
    parser.add_argument(
        "--runtime-secrets-file",
        action="append",
        default=[],
        help="Path to a runtime one-time tokens JSONL/KEY=VAL file (repeatable).",
    )
    parser.add_argument(
        "--exclude-glob",
        action="append",
        default=[],
        help="Glob pattern for files excluded from upload/scanning (default: '*.dump').",
    )
    parser.add_argument(
        "--min-secret-len",
        type=int,
        default=8,
        help="Minimum length of secret values to match (default: 8).",
    )
    parser.add_argument(
        "--require-secrets",
        action="store_true",
        help="Fail with exit 2 if any secret source file exists yet 0 secrets were loaded.",
    )
    parser.add_argument(
        "--manifest-out",
        default="",
        help=(
            "Write the verified newline-delimited upload file list here ONLY when the scan passes "
            "(shared between scanning and uploading)."
        ),
    )
    parser.add_argument(
        "--stage-dir",
        default="",
        help=(
            "When set and the scan passes, write the exact scanned bytes into this directory "
            "and list the staged paths in --manifest-out."
        ),
    )
    return parser


def _clear_output_manifest(manifest_out: Path | None) -> None:
    if manifest_out is not None:
        try:
            manifest_out.unlink(missing_ok=True)
        except OSError:
            pass


def main(argv: Sequence[str] | None = None) -> int:
    args = build_arg_parser().parse_args(argv)
    targets: list[Path] = [Path(p) for p in args.artifacts_dir] + [Path(p) for p in args.log_file]
    env_files = [Path(p) for p in args.env_file]
    rt_files = [Path(p) for p in args.runtime_secrets_file]
    exclude_globs = tuple(args.exclude_glob) if args.exclude_glob else ("*.dump",)
    manifest_out = Path(args.manifest_out) if str(args.manifest_out or "").strip() else None
    stage_dir = Path(args.stage_dir) if str(args.stage_dir or "").strip() else None

    _clear_output_manifest(manifest_out)

    listed_files: list[Path] = []
    list_read_errors: list[str] = []
    for fl_raw in args.file_list:
        fl_path = Path(fl_raw)
        try:
            listed_files.extend(load_file_list(fl_path))
        except OSError:
            list_read_errors.append(fl_path.name or str(fl_path))
    if list_read_errors:
        print(
            "ERROR: Failed to read scan file list(s) (upload blocked):",
            file=sys.stderr,
        )
        for fname in sorted(set(list_read_errors)):
            print(f"  - {fname}", file=sys.stderr)
        return 2

    existing_secret_sources = [p for p in (*env_files, *rt_files) if p.exists()]
    try:
        secrets = collect_secrets(
            env_files=env_files,
            runtime_secrets_files=rt_files,
            min_secret_len=int(args.min_secret_len),
        )
    except SecretSourceParseError as exc:
        print(
            "ERROR: Failed to parse credential source file(s) (upload blocked):",
            file=sys.stderr,
        )
        seen_failures: set[tuple[str, str]] = set()
        for failure in exc.failures:
            pair = (failure.file, failure.key)
            if pair not in seen_failures:
                seen_failures.add(pair)
                print(f"  - {failure.file}: {failure.key}", file=sys.stderr)
        return 2

    if args.require_secrets and existing_secret_sources and not secrets:
        print(
            "ERROR: Secret source files exist but 0 secret values were loaded; refusing upload.",
            file=sys.stderr,
        )
        return 2

    skip_paths: list[Path] = [*env_files, *rt_files]
    if manifest_out is not None:
        skip_paths.append(manifest_out)

    result = scan_paths_for_secrets(
        targets,
        secrets,
        exclude_globs=exclude_globs,
        skip_paths=skip_paths,
        file_list=listed_files,
        stage_dir=stage_dir,
    )
    if result.hits:
        print(
            "ERROR: Leaked secrets detected in CI logs/artifacts (upload blocked):",
            file=sys.stderr,
        )
        for hit in result.hits:
            print(f"  - {hit.file}: {hit.key}", file=sys.stderr)
        if result.read_errors:
            print(
                "ERROR: Failed to read log/artifact file(s) during secret scan (upload blocked):",
                file=sys.stderr,
            )
            for fname in result.read_errors:
                print(f"  - {fname}", file=sys.stderr)
        if result.decompress_errors:
            print(
                "ERROR: Failed to decompress gzip log/artifact file(s) during secret scan (upload blocked):",
                file=sys.stderr,
            )
            for fname in result.decompress_errors:
                print(f"  - {fname}", file=sys.stderr)
        return 1

    if result.read_errors or result.decompress_errors:
        if result.read_errors:
            print(
                "ERROR: Failed to read log/artifact file(s) during secret scan (upload blocked):",
                file=sys.stderr,
            )
            for fname in result.read_errors:
                print(f"  - {fname}", file=sys.stderr)
        if result.decompress_errors:
            print(
                "ERROR: Failed to decompress gzip log/artifact file(s) during secret scan (upload blocked):",
                file=sys.stderr,
            )
            for fname in result.decompress_errors:
                print(f"  - {fname}", file=sys.stderr)
        return 2

    if manifest_out is not None:
        manifest_out.parent.mkdir(parents=True, exist_ok=True)
        manifest_text = "\n".join(str(p) for p in result.verified_files)
        if manifest_text:
            manifest_text += "\n"
        manifest_out.write_text(manifest_text, encoding="utf-8")

    print(
        f"[ci-secret-scan] OK: scanned {result.files_scanned} file(s) against "
        f"{result.secrets_checked} secret pattern(s); 0 leaks found."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
