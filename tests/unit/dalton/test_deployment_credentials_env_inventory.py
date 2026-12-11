"""Static reconciliation test for the repository-wide environment variable inventory (§1, §1.6, §7, §5).

Scans:
- ``.env.core.example``, ``.env.example``, ``web/.env.dalton``
- ``scripts/standalone/*.sh`` and ``scripts/dalton/ops/**/*.sh``
- Python ``src/`` (``os.getenv`` / ``os.environ``) and frontend ``web/src/`` (``import.meta.env.VITE_*``)

and asserts that every configuration environment variable is accounted for in
``docs/dalton/features/deployment-credentials.md`` (§1 four-category tables,
§1.6 internal runtime/test exemptions, or §7 Batch 2-4 review families).
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

from src.dalton.deployment_credentials.catalog import (
    BATCH1_FIELD_SPECS,
    BATCH2_FIELD_SPECS,
    BATCH3_FIELD_SPECS,
    BATCH4_ENV_LOCK_ALIASES,
    BATCH4_FIELD_SPECS,
    CREDENTIAL_GROUP_SPECS,
    iter_active_llm_field_specs,
    iter_all_catalog_llm_field_specs,
    iter_credential_group_specs,
)

REPO_ROOT = Path(__file__).resolve().parents[3]
DESIGN_DOC = REPO_ROOT / "docs" / "dalton" / "features" / "deployment-credentials.md"

_ENV_NAME_RE = re.compile(r"^[A-Z][A-Z0-9_]{2,}$")
_TABLE_KEY_RE = re.compile(r"^\|\s*`([A-Z][A-Z0-9_]+)`\s*\|", re.MULTILINE)
_INLINE_TOKEN_RE = re.compile(r"`([A-Z][A-Z0-9_]+(?:\*|_2…N)?)`")
_ENV_LINE_RE = re.compile(r"^\s*#?\s*(?:export\s+)?([A-Z][A-Z0-9_]{2,})\s*=")
_STANDALONE_HELPER_RE = re.compile(
    r"(?:get_env_value(?:_any)?|write_env_key|set_env_if_empty|set_env_maybe_override|"
    r"remove_env_key(?:_all)?|append_env_key_unique|count_env_key_assignments)\s+"
    r"(?:\"\$[^\"]+\"\s+)?\"([A-Z][A-Z0-9_]{2,})\""
)
# Match every shell parameter default expansion `${ENV_KEY:-...}` across standalone and ops scripts
# (including renamed assignments such as `EDGE_COMPOSE_TIMEOUT="${DALTON_EDGE_COMPOSE_TIMEOUT:-120}"`).
_SHELL_OVERRIDE_RE = re.compile(
    r"\$\{((?:DALTON|VITE|DB|REDIS|MINIO|STORAGE|S3|AWS|R2|OSS|PUBLIC|SERVER|DOMAIN|"
    r"APP_ENV|HOST_MODE|BRAND|BYOK|JWT|BOOTSTRAP|INTERNAL|EGRESS|SANDBOX|SEC|EDGAR|"
    r"FMP|TAVILY|SERPER|EXA|FIRECRAWL|OPENAI|ANTHROPIC|GEMINI|GOOGLE|FEISHU|DISCORD|"
    r"WEIXIN|SENTRY|APNS|SUPABASE|CHANNEL)[A-Z0-9_]*):-",
)

# Local temporary shell variables unconditionally initialized inside scripts (never external env inputs).
_SHELL_LOCAL_TEMP_VARS: frozenset[str] = frozenset(
    {
        "MINIO_MANIFEST_TMP",
    }
)

# Standard POSIX / OS / toolchain environment variables (never application config).
_POSIX_AND_TOOL_VARS: frozenset[str] = frozenset(
    {
        "PATH",
        "HOME",
        "USER",
        "SHELL",
        "PWD",
        "OLDPWD",
        "TMPDIR",
        "TMP",
        "TEMP",
        "TERM",
        "LANG",
        "LC_ALL",
        "LC_CTYPE",
        "TZ",
        "UID",
        "EUID",
        "HOSTNAME",
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "NO_PROXY",
        "SSL_CERT_FILE",
        "SSL_CERT_DIR",
        "REQUESTS_CA_BUNDLE",
        "CURL_CA_BUNDLE",
        "PYTHONPATH",
        "PYTHONUNBUFFERED",
        "VIRTUAL_ENV",
        "UV_CACHE_DIR",
        "NODE_ENV",
        "CI",
        "GITHUB_ACTIONS",
        "GITHUB_SHA",
        "GITHUB_REF",
        "DOCKER_HOST",
        "DOCKER_BUILDKIT",
        "COLIMA_HOME",
        "COLIMA_PROFILE",
        "COMPOSE_PROJECT_NAME",
        "COMPOSE_FILE",
        "COMPOSE_PROFILES",
        "XDG_CONFIG_HOME",
        "XDG_DATA_HOME",
        "XDG_CACHE_HOME",
        "XDG_RUNTIME_DIR",
        "SSH_AUTH_SOCK",
        "SSH_CLIENT",
        "SSH_CONNECTION",
        "SSH_TTY",
        "DISPLAY",
        "PGPASSWORD",
        "PGUSER",
        "PGHOST",
        "PGPORT",
        "PGDATABASE",
        "PGSSLMODE",
        "LAUNCHCTL_BIN",
        "PSQL_BIN",
        "AWS_DEFAULT_REGION",
        "AWS_SESSION_TOKEN",
        "AWS_PROFILE",
        "AWS_SHARED_CREDENTIALS_FILE",
    }
)


def _extract_inline_env_keys(section_text: str) -> set[str]:
    return {
        tok
        for tok in _INLINE_TOKEN_RE.findall(section_text)
        if _ENV_NAME_RE.match(tok) and tok not in _POSIX_AND_TOOL_VARS
    }


def _parse_design_inventory() -> dict[str, set[str]]:
    doc = DESIGN_DOC.read_text(encoding="utf-8")
    idx_a = doc.index("### 1.2 ")
    idx_b = doc.index("### 1.3 ")
    idx_c = doc.index("### 1.4 ")
    idx_d = doc.index("### 1.5 ")
    idx_16 = doc.index("### 1.6 ")
    idx_17 = doc.index("### 1.7 ")
    idx_172 = doc.index("#### 1.7.2 ")
    idx_173 = doc.index("#### 1.7.3 ")
    idx_2 = doc.index("## 2. ")
    idx_7 = doc.index("## 7. ")
    idx_8 = doc.index("## 8. ")

    idx_b1 = doc.index("#### B1. ")
    idx_b2 = doc.index("#### B2. ")
    idx_b5 = doc.index("#### B5. ")
    idx_b6 = doc.index("#### B6. ")

    sec_172 = doc[idx_172:idx_173]
    idx_172_c3 = sec_172.index("2. **Everflow")
    keys_172_a6 = _extract_inline_env_keys(sec_172[:idx_172_c3])
    keys_172_c3 = _extract_inline_env_keys(sec_172[idx_172_c3:])
    # §1.7.3 table: only parse the second column (变量名清单) so non-key tokens in column 3 (e.g. FRED/CSV) stay out.
    keys_173: set[str] = set()
    for line in doc[idx_173:idx_2].splitlines():
        if not line.startswith("|"):
            continue
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if len(cells) >= 2 and cells[0].startswith("**"):
            keys_173.update(_extract_inline_env_keys(cells[1]))

    keys_17 = keys_172_a6 | keys_172_c3 | keys_173

    return {
        "A": set(_TABLE_KEY_RE.findall(doc[idx_a:idx_b])),
        "B": set(_TABLE_KEY_RE.findall(doc[idx_b:idx_c])),
        "B1": set(_TABLE_KEY_RE.findall(doc[idx_b1:idx_b2])),
        "B2_B4": set(_TABLE_KEY_RE.findall(doc[idx_b2:idx_b5])),
        "B5": set(_TABLE_KEY_RE.findall(doc[idx_b5:idx_b6])),
        "B6": set(_TABLE_KEY_RE.findall(doc[idx_b6:idx_c])),
        "C": set(_TABLE_KEY_RE.findall(doc[idx_c:idx_d])),
        "D": set(_TABLE_KEY_RE.findall(doc[idx_d:idx_16])),
        "exempt_16": set(_INLINE_TOKEN_RE.findall(doc[idx_16:idx_17])),
        "1_7_2_a6": keys_172_a6,
        "1_7_2_c3": keys_172_c3,
        "1_7_3": keys_173,
        "1_7": keys_17,
        "pending_7": set(_INLINE_TOKEN_RE.findall(doc[idx_7:idx_8])),
    }


def _is_in_inventory(key: str, inv: dict[str, set[str]]) -> bool:
    all_tables = inv["A"] | inv["B"] | inv["C"] | inv["D"] | inv["1_7"]
    if key in all_tables or key in inv["exempt_16"] or key in inv["pending_7"]:
        return True
    for token in inv["exempt_16"] | inv["pending_7"]:
        if token.endswith("*") and key.startswith(token[:-1]):
            return True
    if re.match(r"^FIRECRAWL_API_KEY_\d+$", key):
        return True
    return False


def _parse_env_example(path: Path) -> set[str]:
    keys: set[str] = set()
    for line in path.read_text(encoding="utf-8").splitlines():
        match = _ENV_LINE_RE.match(line)
        if match:
            keys.add(match.group(1))
    return keys


def _expr_references_os_environ(node: ast.AST) -> bool:
    for sub in ast.walk(node):
        if (
            isinstance(sub, ast.Attribute)
            and sub.attr == "environ"
            and isinstance(sub.value, ast.Name)
            and sub.value.id == "os"
        ):
            return True
    return False


def _scan_python_paths_env_keys(
    py_paths: list[Path],
    *,
    track_aliases: bool = False,
) -> dict[str, list[str]]:
    found: dict[str, list[str]] = {}
    for py_path in sorted(py_paths):
        if not py_path.is_file():
            continue
        try:
            tree = ast.parse(py_path.read_text(encoding="utf-8", errors="ignore"))
        except SyntaxError:
            continue
        rel = str(py_path.relative_to(REPO_ROOT))

        # Optionally collect local variable aliases assigned from os.environ (e.g. `em = os.environ if env is None else env`).
        env_aliases: set[str] = set()
        if track_aliases:
            for node in ast.walk(tree):
                if isinstance(node, ast.Assign) and _expr_references_os_environ(node.value):
                    for tgt in node.targets:
                        if isinstance(tgt, ast.Name):
                            env_aliases.add(tgt.id)
                elif (
                    isinstance(node, ast.AnnAssign)
                    and node.value is not None
                    and isinstance(node.target, ast.Name)
                    and _expr_references_os_environ(node.value)
                ):
                    env_aliases.add(node.target.id)

        for node in ast.walk(tree):
            key: str | None = None
            if isinstance(node, ast.Call):
                fn = node.func
                if (
                    isinstance(fn, ast.Attribute)
                    and fn.attr == "getenv"
                    and isinstance(fn.value, ast.Name)
                    and fn.value.id == "os"
                    and node.args
                    and isinstance(node.args[0], ast.Constant)
                    and isinstance(node.args[0].value, str)
                ):
                    key = node.args[0].value
                elif (
                    isinstance(fn, ast.Attribute)
                    and fn.attr in ("get", "pop")
                    and (
                        (isinstance(fn.value, ast.Attribute) and fn.value.attr == "environ")
                        or (track_aliases and isinstance(fn.value, ast.Name) and fn.value.id in env_aliases)
                    )
                    and node.args
                    and isinstance(node.args[0], ast.Constant)
                    and isinstance(node.args[0].value, str)
                ):
                    key = node.args[0].value
            elif (
                isinstance(node, ast.Subscript)
                and isinstance(node.ctx, ast.Load)
                and (
                    (isinstance(node.value, ast.Attribute) and node.value.attr == "environ")
                    or (track_aliases and isinstance(node.value, ast.Name) and node.value.id in env_aliases)
                )
                and isinstance(node.slice, ast.Constant)
                and isinstance(node.slice.value, str)
            ):
                key = node.slice.value
            if key and _ENV_NAME_RE.match(key) and key not in _POSIX_AND_TOOL_VARS:
                found.setdefault(key, []).append(rel)
    return found


def _scan_python_src_env_keys() -> dict[str, list[str]]:
    return _scan_python_paths_env_keys(list((REPO_ROOT / "src").rglob("*.py")), track_aliases=True)


def _scan_scripts_python_env_keys() -> dict[str, list[str]]:
    """Scan Python scripts under ``scripts/standalone/`` (recursive) and core ops backup/status Python entrypoints."""
    paths = list((REPO_ROOT / "scripts" / "standalone").rglob("*.py"))
    paths.extend(
        [
            REPO_ROOT / "scripts" / "dalton" / "ops" / "backup_lib.py",
            REPO_ROOT / "scripts" / "dalton" / "ops" / "prod" / "export_ops_status.py",
            REPO_ROOT / "scripts" / "dalton" / "ops" / "prod" / "local_backup_set.py",
            REPO_ROOT / "scripts" / "dalton" / "ops" / "prod" / "offsite_sync.py",
        ]
    )
    return _scan_python_paths_env_keys(paths, track_aliases=True)


def _scan_web_src_vite_keys() -> dict[str, list[str]]:
    found: dict[str, list[str]] = {}
    vite_builtins = frozenset({"MODE", "DEV", "PROD", "SSR", "BASE_URL"})
    for ts_path in sorted((REPO_ROOT / "web" / "src").rglob("*")):
        if not ts_path.is_file() or ts_path.suffix not in (".ts", ".tsx"):
            continue
        if "__tests__" in ts_path.parts:
            continue
        rel = str(ts_path.relative_to(REPO_ROOT))
        text = ts_path.read_text(encoding="utf-8", errors="ignore")
        for match in re.finditer(r"import\.meta\.env\.([A-Z][A-Z0-9_]+)", text):
            key = match.group(1)
            if key not in vite_builtins:
                found.setdefault(key, []).append(rel)
    return found


def _scan_shell_env_keys() -> tuple[set[str], set[str]]:
    """Return ``(standalone_env_file_keys, ops_and_standalone_override_keys)``."""
    standalone_env_keys: set[str] = set()
    override_keys: set[str] = set()

    standalone_scripts = sorted((REPO_ROOT / "scripts" / "standalone").glob("*.sh"))
    ops_scripts = sorted((REPO_ROOT / "scripts" / "dalton" / "ops").rglob("*.sh"))

    for sh_path in standalone_scripts:
        text = sh_path.read_text(encoding="utf-8", errors="ignore")
        for match in _STANDALONE_HELPER_RE.finditer(text):
            key = match.group(1)
            if key not in _POSIX_AND_TOOL_VARS:
                standalone_env_keys.add(key)
        for match in _SHELL_OVERRIDE_RE.finditer(text):
            key = match.group(1)
            if key not in _POSIX_AND_TOOL_VARS and key not in _SHELL_LOCAL_TEMP_VARS:
                override_keys.add(key)

    for sh_path in ops_scripts:
        text = sh_path.read_text(encoding="utf-8", errors="ignore")
        for match in _SHELL_OVERRIDE_RE.finditer(text):
            key = match.group(1)
            if key not in _POSIX_AND_TOOL_VARS and key not in _SHELL_LOCAL_TEMP_VARS:
                override_keys.add(key)

    return standalone_env_keys, override_keys


def _scan_channel_gateway_env_keys() -> dict[str, list[str]]:
    """Scan ``integrations/dalton-channel-gateway/src/**/*.ts`` for ``env.<KEY>`` / ``mergedEnv.<KEY>`` reads."""
    found: dict[str, list[str]] = {}
    gw_src = REPO_ROOT / "integrations" / "dalton-channel-gateway" / "src"
    if not gw_src.is_dir():
        return found
    pattern = re.compile(r"\b(?:process\.env|mergedEnv|env)\.([A-Z][A-Z0-9_]{2,})\b")
    for ts_path in sorted(gw_src.rglob("*.ts")):
        if not ts_path.is_file():
            continue
        rel = str(ts_path.relative_to(REPO_ROOT))
        text = ts_path.read_text(encoding="utf-8", errors="ignore")
        for match in pattern.finditer(text):
            key = match.group(1)
            if _ENV_NAME_RE.match(key) and key not in _POSIX_AND_TOOL_VARS:
                found.setdefault(key, []).append(rel)
    return found


def test_design_doc_four_categories_are_disjoint_and_cover_all_b1_and_b2_fields() -> None:
    inv = _parse_design_inventory()
    categories = ("A", "B", "C", "D")
    for idx, left in enumerate(categories):
        for right in categories[idx + 1 :]:
            overlap = inv[left] & inv[right]
            assert overlap == set(), f"Categories {left} and {right} overlap: {sorted(overlap)}"

    baseline_total = sum(len(inv[c]) for c in categories)  # lane 492 dropped DALTON_COVERAGE_UNITS_ENABLED, DALTON_DATA_JOBS_ENABLED, DALTON_PROBLEM_REPORTS_ENABLED
    assert baseline_total == 458, f"Expected 458 baseline env keys across A/B/C/D, got {baseline_total}"

    # §1.7 incremental ledger: 29 standalone A6 + 180 ops C3 (lane 484 dropped 4 keys from deleted usage_collector_switch.sh / generate_minio_inline_fixture.sh) + 63 src/gateway/plugin additions = 272
    assert len(inv["1_7_2_a6"]) == 29, f"Expected 29 §1.7.2 A6 keys, got {len(inv['1_7_2_a6'])}"
    assert len(inv["1_7_2_c3"]) == 180, f"Expected 180 §1.7.2 C3 keys, got {len(inv['1_7_2_c3'])}"
    assert len(inv["1_7_3"]) == 63, f"Expected 63 §1.7.3 src/gateway/plugin keys, got {len(inv['1_7_3'])}"
    assert inv["1_7_2_a6"] & inv["1_7_2_c3"] == set()
    assert (inv["1_7_2_a6"] | inv["1_7_2_c3"]) & inv["1_7_3"] == set()
    assert len(inv["1_7"]) == 272, f"Expected 272 §1.7 archived keys, got {len(inv['1_7'])}"

    baseline_all = inv["A"] | inv["B"] | inv["C"] | inv["D"]
    overlap_17 = baseline_all & inv["1_7"]
    assert overlap_17 == set(), f"§1.7 overlaps §1.2-§1.5 baseline: {sorted(overlap_17)}"
    assert len(baseline_all | inv["1_7"]) == 730

    b1_catalog_names = {spec.name for spec in BATCH1_FIELD_SPECS}
    assert len(b1_catalog_names) == 10
    assert b1_catalog_names == inv["B1"], (
        f"B1 catalog keys {sorted(b1_catalog_names)} differ from design §1.3 B1 {sorted(inv['B1'])}"
    )

    b2_catalog_names = {spec.name for spec in BATCH2_FIELD_SPECS}
    assert len(b2_catalog_names) == 26
    assert b2_catalog_names.issubset(inv["B2_B4"]), (
        f"Batch 2 catalog keys missing from §1.3 B2-B4: {sorted(b2_catalog_names - inv['B2_B4'])}"
    )

    b3_catalog_names = {spec.name for spec in BATCH3_FIELD_SPECS}
    assert len(b3_catalog_names) == 13
    b5_env_kept = frozenset(
        {
            "DALTON_WEIXIN_API_BASE_URL",
            "DALTON_WEIXIN_CDN_BASE_URL",
            "DALTON_FEISHU_ENABLED",
            "DALTON_DISCORD_ENABLED",
            "DALTON_WEIXIN_ENABLED",
        }
    )
    assert len(inv["B5"]) == 18
    assert b3_catalog_names | b5_env_kept == inv["B5"], (
        f"Batch 3 catalog + 5 gateway-env-only keys differ from §1.3 B5: "
        f"extra={sorted((b3_catalog_names | b5_env_kept) - inv['B5'])}, "
        f"missing={sorted(inv['B5'] - (b3_catalog_names | b5_env_kept))}"
    )

    # Step 4c': Batch 4 static specs hold the 14 non-LLM fields (archive toggle + 8 embedding +
    # transcription toggle + 4 whisper; DALTON_EMBEDDING_BASE_URL and DALTON_WHISPER_API_BASE_URL
    # stay in A6 .env), while the 22 LLM keys are derived dynamically from read-only
    # providers.json + native_overlay.json (13 active in the default catalog).
    b4_static_names = {spec.name for spec in BATCH4_FIELD_SPECS}
    assert len(b4_static_names) == 14
    assert "DALTON_EMBEDDING_BASE_URL" not in b4_static_names
    assert "DALTON_WHISPER_API_BASE_URL" not in b4_static_names
    assert {"DALTON_EMBEDDING_BASE_URL", "DALTON_WHISPER_API_BASE_URL"}.issubset(inv["A"])
    assert not any(k.endswith("_llm") for k in CREDENTIAL_GROUP_SPECS)

    all_llm_specs = iter_all_catalog_llm_field_specs()
    b4_llm_names = {spec.name for spec in all_llm_specs}
    assert len(b4_llm_names) == 22
    assert len(iter_active_llm_field_specs(env_view={})) == 13
    assert b4_static_names & b4_llm_names == set()

    b4_catalog_names = b4_static_names | b4_llm_names
    assert len(b4_catalog_names) == 36
    b4_aliases = set(BATCH4_ENV_LOCK_ALIASES)
    assert b4_aliases == {
        "GOOGLE_API_KEY",
        "DALTON_TRANSCRIPTION_ENABLED",
    }
    assert b4_catalog_names & b4_aliases == set()
    b4_group_names = {
        *(spec.credential_group for spec in BATCH4_FIELD_SPECS if spec.credential_group),
        *(spec.credential_group for spec in all_llm_specs if spec.credential_group),
    }
    b4_group_lock_keys = {
        key
        for group_name, grp in iter_credential_group_specs().items()
        if group_name in b4_group_names
        for key in grp.lock_keys
    }
    assert b4_aliases.issubset(b4_group_lock_keys), (
        f"Batch 4 aliases missing from batch-4 group lock_keys: "
        f"{sorted(b4_aliases - b4_group_lock_keys)}"
    )
    assert len(inv["B6"]) == 38
    assert b4_catalog_names | b4_aliases == inv["B6"], (
        f"Batch 4 catalog + 2 compat aliases differ from §1.3 B6: "
        f"extra={sorted((b4_catalog_names | b4_aliases) - inv['B6'])}, "
        f"missing={sorted(inv['B6'] - (b4_catalog_names | b4_aliases))}"
    )


def test_env_example_files_are_100_percent_reconciled_with_design_inventory() -> None:
    inv = _parse_design_inventory()
    for rel in (".env.core.example", ".env.example", "web/.env.dalton"):
        keys = _parse_env_example(REPO_ROOT / rel)
        assert len(keys) > 0, f"Expected non-empty env keys in {rel}"
        missing = sorted(k for k in keys if not _is_in_inventory(k, inv))
        assert missing == [], f"Unclassified env keys in {rel}: {missing}"


def test_source_and_shell_env_reads_are_reconciled_with_design_inventory() -> None:
    inv = _parse_design_inventory()

    # 1. Frontend Vite env reads in web/src
    web_keys = _scan_web_src_vite_keys()
    assert len(web_keys) >= 15
    missing_web = sorted(k for k in web_keys if not _is_in_inventory(k, inv))
    assert missing_web == [], f"Unclassified web/src import.meta.env keys: {missing_web}"

    # 2. Python src/ env reads (100% reconciled across §1.2-§1.7 / §7)
    py_keys = _scan_python_src_env_keys()
    assert len(py_keys) >= 200
    missing_py = sorted(k for k in py_keys if not _is_in_inventory(k, inv))
    assert missing_py == [], (
        "Unclassified Python src/ env keys (add to §1/§1.6/§1.7/§7): "
        + ", ".join(f"{k} ({py_keys[k][0]})" for k in missing_py)
    )

    # 3. Standalone shell script .env manipulations (must be 100% in §1/§1.6/§1.7/§7)
    standalone_env_keys, override_keys = _scan_shell_env_keys()
    assert len(standalone_env_keys) >= 30
    missing_standalone = sorted(k for k in standalone_env_keys if not _is_in_inventory(k, inv))
    assert missing_standalone == [], (
        f"Unclassified scripts/standalone/*.sh .env keys: {missing_standalone}"
    )

    # 4. Top-level shell overrides across scripts/standalone and scripts/dalton/ops (100% in §1.2-§1.7)
    missing_overrides = sorted(k for k in override_keys if not _is_in_inventory(k, inv))
    assert missing_overrides == [], (
        f"Unclassified shell override env keys outside §1.2-§1.7/§7: {missing_overrides}"
    )

    # 5. Python env reads in scripts/standalone/*.py and ops backup/status scripts (100% in §1.2-§1.7)
    script_py_keys = _scan_scripts_python_env_keys()
    assert len(script_py_keys) >= 20
    missing_script_py = sorted(k for k in script_py_keys if not _is_in_inventory(k, inv))
    assert missing_script_py == [], (
        "Unclassified scripts/ Python env keys (add to §1/§1.6/§1.7/§7): "
        + ", ".join(f"{k} ({script_py_keys[k][0]})" for k in missing_script_py)
    )

    # 6. Channel gateway TypeScript env reads (100% in §1.2-§1.7)
    gw_keys = _scan_channel_gateway_env_keys()
    assert len(gw_keys) >= 20
    missing_gw = sorted(k for k in gw_keys if not _is_in_inventory(k, inv))
    assert missing_gw == [], (
        "Unclassified channel-gateway src/ env keys (add to §1/§1.6/§1.7/§7): "
        + ", ".join(f"{k} ({gw_keys[k][0]})" for k in missing_gw)
    )
