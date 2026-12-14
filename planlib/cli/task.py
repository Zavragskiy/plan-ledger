"""`plan-task`: create and edit plan tasks without an external tracker.

The layout comes from the config (plan-ledger.toml / pyproject) or --project.
Examples:
  plan-task list
  plan-task new "s4: spectrum cache" --ac "pytest tests/test_cache.py" --shard s4
  plan-task new "Remove complexity exclusions" --id QUALITY-GATE --slug quality-gate --shard gate
  plan-task set TASK-4 --status "In Progress" --if-status "To Do"
  plan-task set quality-gate --slug quality-gate-v2        # rename the file
  plan-task list --project .planlib
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import re
import subprocess

from planlib import acceptance_state, clear_cache, model
from planlib.config import (
    Layout,
    LayoutError,
    layout_arguments_parent,
    layout_from_args,
)
from planlib.console import enable_utf8
from planlib.evidence import closeout_evidence


SHARD = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


def _now() -> str:
    return dt.datetime.now().strftime("%Y-%m-%d %H:%M")


def _git_commit(layout: Layout) -> str | None:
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


def _evidence(layout: Layout, task: model.Task) -> dict[str, str]:
    """{shard, result, head_at_close} плюс {set, tree}, когда приёмка доказана.

    ``set``/``tree`` — ссылка на коммитнутый индекс отпечатков (#21): вердикт
    перестаёт зависеть от локальной doit-БД. Пишутся только при ``up-to-date``,
    иначе «закрыл без прогона» стал бы зелёным.
    """
    state = acceptance_state(layout, task.shard) if task.shard else ""
    return closeout_evidence(layout, task, state, head=_git_commit(layout))


def _closeout(layout: Layout, task: model.Task, args: argparse.Namespace) -> model.Closeout:
    """Собрать closeout из флагов одного вызова; пустые значения — отказ."""
    outcome = (args.outcome or "").strip()
    if not outcome:
        raise ValueError("closeout: --outcome is required when closeout flags are used")
    lists = {
        "decisions": list(args.decision),
        "followups": list(args.followup),
        "files": list(args.files),
        "tests": list(args.tests),
    }
    for name, values in lists.items():
        for value in values:
            if not value.strip():
                raise ValueError(f"closeout: empty value in --{name[:-1]}")
    return model.Closeout(
        outcome=outcome,
        decisions=[value.strip() for value in lists["decisions"]],
        followups=[value.strip() for value in lists["followups"]],
        files=[value.strip() for value in lists["files"]],
        tests=[value.strip() for value in lists["tests"]],
        evidence=_evidence(layout, task),
    )


def _with_shard(labels: list[str], value: str) -> list[str]:
    name = value.strip()
    if not SHARD.fullmatch(name):
        raise ValueError(
            f"shard {value!r}: one token of ASCII letters, digits, '.', '_' and '-'"
        )
    rest = [label for label in labels if not label.startswith("shard:")]
    return rest + [f"shard:{name}"]


def _indices(values: list[str]) -> list[int]:
    """Индексы критериев: `--check-ac 1 --check-ac 2` или `--check-ac 1,2`."""
    result: list[int] = []
    for value in values:
        for part in str(value).split(","):
            part = part.strip()
            if not part:
                continue
            try:
                result.append(int(part))
            except ValueError as error:
                raise SystemExit(f"not a number: {part!r}") from error
    return result


def _print_task(task: model.Task, layout: Layout) -> None:
    print(f"{task.id} [{task.status}] {task.title}")
    if task.labels:
        print(f"  labels: {', '.join(task.labels)}")
    if task.dependencies:
        print(f"  deps:   {', '.join(task.dependencies)}")
    if task.closed:
        print(f"  closed: {task.closed}")
    if task.closeout and task.closeout.present:
        print(f"  outcome: {task.closeout.outcome}")
        for label, values in (
            ("decision", task.closeout.decisions),
            ("followup", task.closeout.followups),
            ("file", task.closeout.files),
            ("test", task.closeout.tests),
        ):
            for value in values:
                print(f"  {label}: {value}")
        if task.closeout.evidence:
            evidence = ", ".join(f"{key}={value}" for key, value in task.closeout.evidence.items())
            print(f"  evidence: {evidence}")
    for number, (done, text) in enumerate(task.acceptance, 1):
        print(f"  AC #{number} [{'x' if done else ' '}] {text}")
    if getattr(task, "path", None):
        try:
            shown = task.path.relative_to(layout.root).as_posix()
        except ValueError:
            shown = str(task.path)
        print(f"  file:   {shown}")


def main(argv: list[str] | None = None) -> int:
    top = layout_arguments_parent()
    sub_flags = layout_arguments_parent(suppress_defaults=True)
    parser = argparse.ArgumentParser(prog="plan-task", description=__doc__, parents=[top])
    sub = parser.add_subparsers(dest="command", required=True)

    listing = sub.add_parser("list", parents=[sub_flags], help="list tasks")
    listing.add_argument("--status")
    listing.add_argument("--json", action="store_true")

    new = sub.add_parser("new", parents=[sub_flags], help="create a task")
    new.add_argument("title")
    new.add_argument("-d", "--description", default="")
    new.add_argument("--ac", action="append", default=[], help="acceptance criterion (repeatable)")
    new.add_argument("-l", "--label", action="append", default=[])
    new.add_argument("--shard", help="shard:<name> label; same as -l shard:<name>")
    new.add_argument("--dep", action="append", default=[])
    new.add_argument("--priority", choices=["high", "medium", "low"])
    new.add_argument("--status", default=model.STATUSES[0], choices=model.STATUSES)
    new.add_argument("--owner")
    new.add_argument("--id", dest="task_id", help="explicit id instead of TASK-N (e.g. QUALITY-GATE)")
    new.add_argument(
        "--slug",
        help="file stem without .md instead of transliterating the title "
        "(ASCII letters, digits, '.', '_', '-')",
    )

    edit = sub.add_parser("set", parents=[sub_flags], help="edit a task (CAS via --if-status)")
    edit.add_argument("task_id")
    edit.add_argument("--status", choices=model.STATUSES)
    edit.add_argument("--if-status", help="change only if the current status is exactly this")
    edit.add_argument("--owner")
    edit.add_argument("--priority", choices=["high", "medium", "low"])
    edit.add_argument("--label", action="append", default=[])
    edit.add_argument("--shard", help="replace the shard:<name> label (other labels stay)")
    edit.add_argument("--slug", help="rename the task file; an empty string clears the slug")
    edit.add_argument("--dep", action="append", default=[])
    edit.add_argument("--note", action="append", default=[])
    edit.add_argument("--check-ac", action="append", default=[], metavar="N",
                      help="check criterion N; repeat or use a comma list: 1,2,3")
    edit.add_argument("--uncheck-ac", action="append", default=[], metavar="N",
                      help="uncheck criterion N; repeat or use a comma list")
    edit.add_argument("--description")
    edit.add_argument("--outcome",
                      help="closeout: one or two lines on what changed (required at Done)")
    edit.add_argument("--decision", action="append", default=[],
                      help="closeout: why this approach / what was rejected (repeatable)")
    edit.add_argument("--followup", action="append", default=[],
                      help="closeout: remaining work (repeatable)")
    edit.add_argument("--files", action="append", default=[],
                      help="closeout: changed files (repeatable)")
    edit.add_argument("--tests", action="append", default=[],
                      help="closeout: acceptance commands or results (repeatable)")
    edit.add_argument("--refresh-evidence", action="store_true",
                      help="recompute evidence {shard, result, head_at_close} of an existing closeout")
    edit.add_argument("--ac-text", action="append", nargs=2, default=[], metavar=("N", "TEXT"),
                      help="replace the text of criterion N, keeping its checked state")
    edit.add_argument("--ac-replace", action="append", nargs=2, default=[], metavar=("OLD", "NEW"),
                      help="substring replacement across all criteria (repeatable)")
    edit.add_argument("--force", action="store_true",
                      help="allow Done without a closeout or with unchecked criteria")

    show = sub.add_parser("show", parents=[sub_flags], help="show a task")
    show.add_argument("task_id")
    show.add_argument("--json", action="store_true")

    enable_utf8()
    args = parser.parse_args(argv)
    clear_cache()  # кэш приёмки живёт один вызов команды, а не процесс целиком
    try:
        layout = layout_from_args(args)
    except LayoutError as error:
        print(f"config error: {error}")
        return 3
    tasks = layout.tasks

    if args.command == "list":
        items = model.load_tasks(tasks)
        if args.status:
            items = [task for task in items if task.status == args.status]
        items = sorted(items, key=model.sort_key)
        if args.json:
            print(
                json.dumps(
                    [
                        {
                            "id": task.id,
                            "title": task.title,
                            "slug": task.slug,
                            "status": task.status,
                            "labels": task.labels,
                            "dependencies": task.dependencies,
                            "outcome": task.closeout.outcome if task.closeout and task.closeout.present else None,
                            "closed_date": task.closed or None,
                            "acceptance": [
                                {"done": done, "text": text} for done, text in task.acceptance
                            ],
                        }
                        for task in items
                    ],
                    ensure_ascii=False,
                    indent=2,
                )
            )
            return 0
        for task in items:
            print(f"{task.id} [{task.status}] {task.title}")
        return 0

    if args.command == "new":
        labels = list(args.label)
        try:
            if args.shard:
                labels = _with_shard(labels, args.shard)
            task = model.create(
                tasks,
                title=args.title,
                description=args.description,
                status=args.status,
                labels=labels,
                dependencies=args.dep,
                acceptance=args.ac,
                priority=args.priority,
                owner=args.owner,
                task_id=args.task_id,
                slug=args.slug,
            )
        except ValueError as error:
            print(f"refused: {error}")
            return 1
        _print_task(task, layout)
        return 0

    if args.command == "show":
        task = model.find(tasks, args.task_id)
        if args.json:
            print(
                json.dumps(
                    {
                        "id": task.id,
                        "title": task.title,
                        "slug": task.slug,
                        "status": task.status,
                        "labels": task.labels,
                        "dependencies": task.dependencies,
                        "owner": task.owner,
                        "closed_date": task.closed or None,
                        "closeout": task.closeout.to_dict() if task.closeout and task.closeout.meaningful else None,
                        "acceptance": [
                            {"done": done, "text": text} for done, text in task.acceptance
                        ],
                        "notes": task.notes,
                        "notes_text": task.notes_body or None,
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
        else:
            _print_task(task, layout)
        return 0

    task = model.find(tasks, args.task_id)
    previous_status = task.status
    if args.if_status and task.status != args.if_status:
        print(f"refused: {task.id} is in status '{task.status}', expected '{args.if_status}'")
        return 1
    if args.status:
        task.status = args.status
    if args.owner is not None:
        task.owner = args.owner
    if args.priority:
        task.priority = args.priority
    if args.description is not None:
        task.description = args.description
    for label in args.label:
        if label not in task.labels:
            task.labels.append(label)
    if args.shard:
        try:
            task.labels = _with_shard(task.labels, args.shard)
        except ValueError as error:
            print(f"refused: {error}")
            return 1
    if args.slug is not None:
        slug = args.slug.strip() or None
        try:
            if slug:
                model.validate_slug(slug)
        except ValueError as error:
            print(f"refused: {error}")
            return 1
        task.slug = slug
    for dependency in args.dep:
        if dependency not in task.dependencies:
            task.dependencies.append(dependency)
    for note in args.note:
        task.notes.append(note)
    for number, text in args.ac_text:
        if not text.strip():
            print("refused: --ac-text needs non-empty text")
            return 1
        try:
            index = int(number)
        except ValueError:
            print(f"refused: --ac-text {number!r}: not a number")
            return 1
        if not 1 <= index <= len(task.acceptance):
            print(f"refused: acceptance criterion #{index} does not exist")
            return 1
        checked = task.acceptance[index - 1][0]
        task.acceptance[index - 1] = (checked, text.strip())
    replaced = 0
    for old, new in args.ac_replace:
        if not old.strip():
            print("refused: --ac-replace needs a non-empty search string")
            return 1
        for position, (checked, text) in enumerate(task.acceptance):
            if old in text:
                replaced += text.count(old)
                task.acceptance[position] = (checked, text.replace(old, new))
    check_indices = _indices(args.check_ac)
    uncheck_indices = _indices(args.uncheck_ac)
    for index in check_indices:
        try:
            task.check(index)
        except ValueError as error:
            print(f"refused: {error}")
            return 1
    for index in uncheck_indices:
        try:
            task.uncheck(index)
        except ValueError as error:
            print(f"refused: {error}")
            return 1
    if args.status == "Done" and not args.force and task.unchecked():
        numbers = ", ".join(str(number) for number in task.unchecked())
        print(
            f"refused: {task.id} has unchecked criteria {numbers} "
            "(use --force to record Done anyway)"
        )
        return 1
    provided_closeout = bool(
        args.outcome is not None or args.decision or args.followup or args.files or args.tests
    )
    if provided_closeout:
        try:
            task.closeout = _closeout(layout, task, args)
        except ValueError as error:
            print(f"refused: {error}")
            return 1
    if task.status == "Done" and previous_status != "Done":
        if not provided_closeout and not args.force:
            print(
                f"refused: {task.id} moves to Done without a closeout; "
                'pass --outcome "..." (or --force)'
            )
            return 1
        task.closed = _now()
    if args.refresh_evidence:
        if task.closeout is None:
            if task.status != "Done":
                print(
                    f"refused: {task.id} has no closeout to refresh and is not Done; "
                    "evidence is recorded for closed tasks"
                )
                return 1
            # 0.4.x закрывал задачи без closeout: отпечаток пишем в конверт без
            # outcome, чтобы амнистия no-closeout осталась видимой (#22).
            evidence = _evidence(layout, task)
            if not evidence:
                print(f"refused: {task.id} has no shard and no git HEAD to record")
                return 1
            task.closeout = model.Closeout(evidence=evidence)
        else:
            task.closeout.evidence = _evidence(layout, task)
    try:
        path = model.save(task, tasks)
    except ValueError as error:
        print(f"refused: {error}")
        return 1
    try:
        shown = path.relative_to(layout.root).as_posix()
    except ValueError:
        shown = str(path)
    print(f"{task.id} saved ({task.status}) → {shown}")
    if args.ac_replace:
        print(f"{task.id}: replaced {replaced} occurrence(s)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
