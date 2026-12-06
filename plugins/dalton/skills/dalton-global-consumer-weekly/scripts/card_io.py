"""Load the shared Card Schema 2.0 builder and write one card file.

The builder is ``markdown_to_card_elements`` from the bull/bear tracker skill.
This module does not reimplement rendering. It only checks the workspace path,
rejects recipient markers and local paths, and writes Card Schema 2.0 JSON.
"""

from __future__ import annotations

import importlib.util
import inspect
import json
import os
import sys
import tempfile
from pathlib import Path
from typing import Any

_FORBIDDEN_KEYS = frozenset(
    {
        "chat" + "_id",
        "open_id",
        "receive_id",
        "union_id",
        "user_id",
        "email",
    }
)
_NEEDLES = (
    "o" + "c_",
    "disc" + "ord:user",
    "/Users" + "/",
    "file:" + "//",
)


def find_renderer() -> Path:
    """Return the shared ``render_card.py``. Raises ``FileNotFoundError`` if it is absent."""
    here = Path(__file__).resolve()
    skill_rel = Path("dalton-bullbear-tracker") / "scripts" / "render_card.py"
    candidates = [here.parents[2] / skill_rel]
    for parent in here.parents:
        candidates.append(parent / "plugins" / "dalton" / "skills" / skill_rel)
        candidates.append(parent / "skills" / skill_rel)
    seen: set[Path] = set()
    for candidate in candidates:
        if candidate in seen:
            continue
        seen.add(candidate)
        if candidate.is_file() and not candidate.is_symlink():
            return candidate
    raise FileNotFoundError("shared card renderer is not available")


def load_renderer_module() -> Any:
    path = find_renderer()
    name = "dalton_markdown_card_" + Path(__file__).resolve().parents[1].name.replace("-", "_")
    cached = sys.modules.get(name)
    if cached is not None and getattr(cached, "__file__", None) == str(path):
        return cached
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise FileNotFoundError("shared card renderer is not available")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def workspace_file(workspace: Path, relative: str) -> Path:
    """Resolve a workspace-relative file and reject links and path escape."""
    raw = Path(relative)
    if raw.is_absolute() or not raw.parts or any(part in ("", ".", "..") for part in raw.parts):
        raise ValueError("path must stay inside the workspace")
    path = workspace.joinpath(*raw.parts)
    if path.is_symlink():
        raise ValueError("refusing symlink")
    parent = path.parent.resolve()
    root = workspace.resolve()
    if parent != root and root not in parent.parents:
        raise ValueError("path must stay inside the workspace")
    return path


def _write_all(fd: int, payload: bytes) -> None:
    view = memoryview(payload)
    while view:
        written = os.write(fd, view)
        if written <= 0:
            raise OSError("incomplete write")
        view = view[written:]


def write_bytes_exclusive(path: Path, payload: bytes) -> None:
    """Replace ``path`` via a new temp file so an existing symlink is not followed."""
    if path.is_symlink():
        raise ValueError("refusing symlink")
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        try:
            _write_all(fd, payload)
        finally:
            os.close(fd)
        os.replace(name, path)
    except OSError:
        try:
            os.unlink(name)
        except OSError:
            pass
        raise


def _scan(value: Any) -> None:
    if isinstance(value, str):
        for needle in _NEEDLES:
            if needle in value:
                raise ValueError("card failed content check")
        return
    if isinstance(value, dict):
        for key, item in value.items():
            if not isinstance(key, str):
                raise TypeError("card failed content check")
            if key.casefold() in _FORBIDDEN_KEYS:
                raise ValueError("card failed content check")
            _scan(item)
        return
    if isinstance(value, list):
        for item in value:
            _scan(item)
        return
    if value is None or isinstance(value, (bool, int, float)):
        return
    raise TypeError("card failed content check")


_TEMP_CARD_DIRS = frozenset({"global-consumer-weekly", "dalton-global-consumer-weekly"})


def _is_temp_card_json(relative: str) -> bool:
    parts = Path(relative).parts
    return (
        len(parts) == 3
        and parts[0] == "temp"
        and parts[1] in _TEMP_CARD_DIRS
        and parts[2].endswith("-card.json")
    )


def render_markdown(
    *,
    workspace: Path,
    markdown_rel: str,
    output_rel: str,
    title: str,
    subtitle: str = "",
    header_template: str = "indigo",
) -> dict[str, Any]:
    """Write a Card Schema 2.0 list file. Identical bytes are reused; only temp card JSON regenerates."""
    if not title.strip():
        raise ValueError("title is empty")
    source = workspace_file(workspace, markdown_rel)
    output = workspace_file(workspace, output_rel)
    if source == output:
        raise ValueError("card output must differ from the markdown file")
    if not source.is_file():
        raise ValueError("markdown file not found")
    markdown = source.read_text(encoding="utf-8")
    module = load_renderer_module()
    if hasattr(module, "card_markdown"):
        markdown = module.card_markdown(markdown)
    builder = getattr(module, "markdown_to_card_chunks", None)
    if builder is None:
        builder = module.markdown_to_card_elements
    kwargs: dict[str, Any] = {"markdown": markdown, "title": title}
    parameters = inspect.signature(builder).parameters
    if "subtitle" in parameters:
        kwargs["subtitle"] = subtitle
    if "header_template" in parameters:
        kwargs["header_template"] = header_template
    built = builder(**kwargs)
    cards = built if isinstance(built, list) else [built]
    if not cards:
        raise ValueError("card body is empty")
    for card in cards:
        if not isinstance(card, dict):
            raise TypeError("card schema is not 2.0")
        if card.get("schema") != "2.0":
            raise ValueError("card schema is not 2.0")
        elements = (card.get("body") or {}).get("elements") if isinstance(card.get("body"), dict) else None
        if not isinstance(elements, list):
            raise TypeError("card body is empty")
        if not elements:
            raise ValueError("card body is empty")
        _scan(card)
    if hasattr(module, "dump_card"):
        text = module.dump_card(cards)
    else:
        text = json.dumps(cards, ensure_ascii=False, indent=2) + "\n"
    encoded = text.encode("utf-8")
    reused = False
    if output.exists():
        if output.is_symlink():
            raise ValueError("refusing symlink")
        if output.read_bytes() == encoded:
            reused = True
        elif _is_temp_card_json(output_rel) and output.resolve().parent == workspace.resolve() / "temp" / Path(output_rel).parts[1]:
            write_bytes_exclusive(output, encoded)
        else:
            return {
                "ok": False,
                "error": "card_conflict",
                "hint": "existing file differs outside temp card json; left unchanged",
                "path": output_rel,
            }
    else:
        write_bytes_exclusive(output, encoded)
    res: dict[str, Any] = {
        "ok": True,
        "reused": reused,
        "path": output_rel,
        "cards": cards,
        "chunk_count": len(cards),
    }
    if len(cards) == 1:
        res["card"] = cards[0]
    return res
