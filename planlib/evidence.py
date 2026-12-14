"""Доказательство приёмки в репозитории: вердикт — свойство дерева, не машины.

Closeout `Done`-задачи хранит два коротких скаляра: ``set`` (ключ набора
``file_dep``) и ``tree`` (дайджест отпечатков этого набора). Сам набор лежит в
``<state>/evidence/<set>.json`` и коммитится, поэтому свежий clone, CI и второй
worktree дают тот же вердикт, что и машина, где приёмка прогонялась (#21).

Отпечаток — git blob id (``git hash-object --stdin-paths``, один процесс на
набор): он применяет чистые фильтры, поэтому CRLF-чекаут на Windows и LF-чекаут
в CI дают один и тот же id. Вне git — sha256 байт: машинно-зависимо, но честно.

Почему набор, а не задача: один и тот же ``GATE_INPUTS`` у всех шардов хранится
одним файлом, а не копией на 75 задач. Почему в closeout два скаляра, а не
ссылка на общий снапшот: иначе ``s2``, доказанный позже, перезаписал бы снапшот
набора и сделал бы ``s1`` ложно зелёным.
"""

from __future__ import annotations

import hashlib
import json
import os
import pathlib
import subprocess
import sys

from .acceptance import task_record
from .config import Layout
from .model import Task

EVIDENCE_DIR = "evidence"
VERSION = 1
DEFAULT_MAX_LISTED = 10

_FINGERPRINTS: dict[tuple[str, tuple[str, ...]], dict[str, str] | None] = {}
_MISSING: dict[tuple[str, tuple[str, ...]], list[str]] = {}
_TREES: dict[tuple[str, tuple[str, ...]], str] = {}
_DEFINITION: dict[tuple[str, int, int], str] = {}
_LOADED: dict[tuple[str, str, int], dict | None] = {}


def clear_cache() -> None:
    """Забыть посчитанные отпечатки (вызов команды и долгоживущие процессы)."""
    _FINGERPRINTS.clear()
    _MISSING.clear()
    _TREES.clear()
    _DEFINITION.clear()
    _LOADED.clear()


def index_path(layout: Layout, key: str) -> pathlib.Path:
    return layout.state / EVIDENCE_DIR / f"{key}.json"


def _rel(layout: Layout, path: pathlib.Path) -> str:
    try:
        return path.resolve().relative_to(layout.root.resolve()).as_posix()
    except (ValueError, OSError):
        return path.as_posix()


def _abs(layout: Layout, rel: str) -> pathlib.Path:
    path = pathlib.Path(rel)
    return path if path.is_absolute() else layout.root / path


def _inside(path: pathlib.Path, parent: pathlib.Path) -> bool:
    try:
        path.relative_to(parent)
        return True
    except ValueError:
        return False


def _excluded(layout: Layout, path: pathlib.Path) -> bool:
    """Своё состояние не входит в отпечаток: иначе closeout инвалидирует сам себя."""
    resolved = path.resolve()
    if _inside(resolved, layout.tasks) or _inside(resolved, layout.state / EVIDENCE_DIR):
        return True
    if resolved.name.startswith(layout.db.name) and resolved.parent == layout.db.parent:
        return True
    return ".git" in resolved.parts


def _max_listed() -> int:
    try:
        return max(1, int(os.environ.get("PLAN_LEDGER_MAX_LISTED", DEFAULT_MAX_LISTED)))
    except ValueError:
        return DEFAULT_MAX_LISTED


def _paths_detail(label: str, paths: list[str]) -> str:
    limit = _max_listed()
    shown = ", ".join(paths[:limit])
    if len(paths) > limit:
        shown += f" … and {len(paths) - limit} more"
    return f"{label}: {shown}"


def _sha256_file(path: pathlib.Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _git_ids(root: pathlib.Path, paths: list[pathlib.Path]) -> list[str] | None:
    """Blob id каждого файла за один процесс; None — git недоступен/не репозиторий."""
    try:
        result = subprocess.run(
            ["git", "-C", str(root), "hash-object", "--stdin-paths"],
            input="\n".join(str(path) for path in paths) + "\n",
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=120,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    ids = (result.stdout or "").split()
    return ids if len(ids) == len(paths) else None


def fingerprints(layout: Layout, rels: list[str]) -> dict[str, str] | None:
    """{path: git:<id>|sha256:<hex>}; None — файла нет или не читается."""
    cache_key = (str(layout.root), tuple(rels))
    if cache_key in _FINGERPRINTS:
        return _FINGERPRINTS[cache_key]
    _FINGERPRINTS[cache_key] = _fingerprints(layout, rels)
    return _FINGERPRINTS[cache_key]


def _fingerprints(layout: Layout, rels: list[str]) -> dict[str, str] | None:
    paths = [_abs(layout, rel) for rel in rels]
    if any(not path.is_file() for path in paths):
        return None
    ids = _git_ids(layout.root, paths)
    if ids is not None:
        return {rel: f"git:{value}" for rel, value in zip(rels, ids)}
    digests: dict[str, str] = {}
    for rel, path in zip(rels, paths):
        try:
            digests[rel] = "sha256:" + _sha256_file(path)
        except OSError:
            return None
    return digests


def tree_digest(ids: dict[str, str]) -> str:
    parts = [f"{path}\0{value}" for path, value in sorted(ids.items())]
    return "sha256:" + hashlib.sha256("\n".join(parts).encode("utf-8")).hexdigest()


def _missing(layout: Layout, rels: list[str]) -> list[str]:
    cache_key = (str(layout.root), tuple(rels))
    if cache_key not in _MISSING:
        _MISSING[cache_key] = [
            rel for rel in rels if not _abs(layout, rel).is_file()
        ]
    return _MISSING[cache_key]


def _tree_for(layout: Layout, rels: list[str], ids: dict[str, str]) -> str:
    cache_key = (str(layout.root), tuple(rels))
    if cache_key not in _TREES:
        _TREES[cache_key] = tree_digest(ids)
    return _TREES[cache_key]


def set_key(rels: list[str]) -> str:
    text = "\n".join(sorted(rels))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def _definition_files(layout: Layout) -> list[pathlib.Path]:
    """dodo.py плюс соседние модули, когда dodo лежит в каталоге состояния.

    Стадии потребителей живут рядом с dodo (``.planlib/stages*.py``) и меняют
    `file_dep`; их правка обязана инвалидировать доказательство. В корне кода
    соседние скрипты к определению приёмки отношения не имеют.
    """
    files = [layout.dodo]
    if layout.dodo.parent != layout.root:
        files.extend(
            sorted(path for path in layout.dodo.parent.glob("*.py") if path != layout.dodo)
        )
    return [path for path in files if path.is_file()]


def definition_digest(layout: Layout) -> str:
    files = _definition_files(layout)
    if not files:
        return ""
    stamp = max(path.stat().st_mtime_ns for path in files)
    cache_key = (str(layout.dodo), stamp, len(files))
    if cache_key not in _DEFINITION:
        _DEFINITION[cache_key] = _definition_digest(layout, files)
    return _DEFINITION[cache_key]


def _definition_digest(layout: Layout, files: list[pathlib.Path]) -> str:
    ids = _git_ids(layout.root, files)
    if ids is None:
        ids = ["sha256:" + _sha256_file(path) for path in files]
    parts = [f"{_rel(layout, path)}\0{value}" for path, value in zip(files, ids)]
    return "sha256:" + hashlib.sha256("\n".join(sorted(parts)).encode("utf-8")).hexdigest()


def head_at_close(layout: Layout) -> str | None:
    """Короткий HEAD для evidence; без git или вне репозитория — None."""
    try:
        result = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=layout.root,
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    value = (result.stdout or "").strip()
    return value if result.returncode == 0 and value else None


def pointer(task: Task) -> tuple[str, str] | None:
    """(set, tree) из closeout; None — задача закрыта до 0.6 или без приёмки."""
    if task.closeout is None:
        return None
    evidence = task.closeout.evidence
    key = evidence.get("set")
    tree = evidence.get("tree")
    if not key or not tree:
        return None
    return key, tree


def load(layout: Layout, key: str) -> dict | None:
    path = index_path(layout, key)
    try:
        stamp = path.stat().st_mtime_ns
    except OSError:
        stamp = 0
    cache_key = (str(path), key, stamp)
    if cache_key in _LOADED:
        return _LOADED[cache_key]
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        _LOADED[cache_key] = None
        return None
    if not isinstance(record, dict) or record.get("version") != VERSION:
        _LOADED[cache_key] = None
        return None
    if not isinstance(record.get("paths"), list) or not isinstance(record.get("ids"), dict):
        _LOADED[cache_key] = None
        return None
    _LOADED[cache_key] = record
    return record


def capture(layout: Layout, shard: str) -> dict[str, str]:
    """Записать набор `file_dep` шарда в индекс; {} — доказательства нет.

    Источник списка — запись doit-БД (`deps:`), то есть ровно то, что doit
    считал входами приёмки: без второго запуска и без разбора `dodo.py`.
    """
    record = task_record(layout, shard)
    if not record:
        return {}
    rels: list[str] = []
    dropped: list[str] = []
    for item in record.get("deps:") or []:
        path = pathlib.Path(item)
        path = path if path.is_absolute() else layout.root / path
        if _excluded(layout, path):
            dropped.append(_rel(layout, path))
            continue
        rels.append(_rel(layout, path))
    if dropped:
        print(
            "warning: file_dep includes the plan's own state; excluded from evidence: "
            + ", ".join(sorted(dropped)[:5]),
            file=sys.stderr,
        )
    rels = sorted(set(rels))
    if not rels:
        return {}
    ids = fingerprints(layout, rels)
    if ids is None:
        return {}
    payload = {
        "version": VERSION,
        "dodo": definition_digest(layout),
        "paths": rels,
        "ids": ids,
    }
    path = index_path(layout, set_key(rels))
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".json.tmp")
    temporary.write_text(
        json.dumps(payload, ensure_ascii=False, indent=1, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    temporary.replace(path)
    return {"set": set_key(rels), "tree": tree_digest(ids)}


def closeout_evidence(
    layout: Layout, task: Task, acceptance: str, head: str | None = None
) -> dict[str, str]:
    """{shard, result, head_at_close} плюс {set, tree}, когда приёмка доказана."""
    data: dict[str, str] = {}
    if task.shard:
        data["shard"] = task.shard
        data["result"] = acceptance
        if acceptance == "up-to-date":
            data.update(capture(layout, task.shard))
        elif task.closeout is not None:
            # Записанное ранее доказательство не стираем: на изменившемся дереве
            # гейт покажет «changed: …» вместо менее полезного «нет отпечатка».
            for key in ("set", "tree"):
                previous = task.closeout.evidence.get(key)
                if previous:
                    data[key] = previous
    commit = head if head is not None else head_at_close(layout)
    if commit:
        data["head_at_close"] = commit
    return data


def check(layout: Layout, task: Task) -> tuple[str, str, str]:
    """(состояние, detail, источник) по коммитнутому индексу; требует pointer()."""
    found = pointer(task)
    if found is None:  # pragma: no cover - вызывается только после pointer()
        return "no-evidence", "", "none"
    key, tree = found
    record = load(layout, key)
    if record is None:
        shown = _rel(layout, index_path(layout, key))
        return (
            "no-evidence",
            f"no recorded evidence: {shown} is missing (run plan-run {task.shard})",
            "none",
        )
    if record.get("dodo") != definition_digest(layout):
        return (
            "no-evidence",
            "no recorded evidence: the acceptance definition changed since the proof "
            f"(run plan-run {task.shard})",
            "none",
        )
    rels = [str(item) for item in record["paths"]]
    current = fingerprints(layout, rels)
    if current is None:
        missing = _missing(layout, rels)
        if missing:
            return "error", _paths_detail("missing file_dep", missing), "index"
        return "error", "cannot fingerprint the recorded file_dep", "index"
    if _tree_for(layout, rels, current) == tree:
        return "up-to-date", "", "index"
    stored = record["ids"]
    changed = [rel for rel in rels if stored.get(rel) != current.get(rel)]
    return "run", _paths_detail("changed", changed), "index"
