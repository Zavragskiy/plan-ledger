"""Plan gate: Done must be proven by acceptance, closed by criteria and a closeout.

Exit codes: 0 clean, 1 stale/incomplete, 2 --strict with unverified Done or a
missing closeout, 3 config error or empty plan.
"""

from __future__ import annotations

import argparse
import json
import sys

from planlib import (
    acceptance_detail,
    acceptance_state,
    clear_cache,
    evidence_state,
    load_tasks,
)
from planlib.config import (
    Layout,
    LayoutError,
    layout_arguments_parent,
    layout_from_args,
)
from planlib.console import enable_utf8
from planlib.evidence import check as evidence_check
from planlib.evidence import pointer as evidence_pointer
from planlib.model import sort_key
from planlib.verdicts import classify, detail_for, needs_detail


def collect(layout: Layout, tasks, with_detail: bool = False) -> list[dict]:
    """Вердикты задач; тот же ``classify``/``detail_for``, что у plan-status."""
    rows: list[dict] = []
    for task in sorted(tasks, key=sort_key):
        if not task.shard:
            state, verdict, detail = "no-acceptance", classify(task, "no-acceptance"), ""
            source = "none"
        elif evidence_pointer(task):
            state, detail, source = evidence_check(layout, task)
            verdict = classify(task, state)
            detail = detail_for(task, state, detail, verdict, with_detail)
        else:
            state = acceptance_state(layout, task.shard)
            verdict = classify(task, state)
            detail = ""
            if needs_detail(task, state, verdict, with_detail):
                detail = acceptance_detail(layout, task.shard)
            detail = detail_for(task, state, detail, verdict, with_detail)
            source = evidence_state(layout, task.shard)
        rows.append(
            {
                "id": task.id,
                "title": task.title,
                "status": task.status,
                "shard": task.shard,
                "acceptance": state,
                "evidence": source,
                "detail": detail,
                "verdict": verdict,
                "criteria": task.criteria,
            }
        )
    return rows


def _empty_message(layout: Layout) -> str:
    if not layout.tasks_exist:
        return (
            f"no tasks directory: {layout.tasks}\n"
            "Run `plan-init --with-placeholder` (or --allow-empty) "
            "or pass --project/--config."
        )
    return (
        f"the plan has no tasks: {layout.tasks}\n"
        "This is not a green result: no tasks were found. "
        "Run `plan-init --with-placeholder`, `plan-check --allow-empty` "
        "or check the config (--project/--config)."
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, parents=[layout_arguments_parent()])
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--strict", action="store_true", help="also fail on unverified Done tasks")
    parser.add_argument(
        "--with-detail",
        action="store_true",
        help="print the full acceptance detail instead of the first three paths",
    )
    parser.add_argument("--allow-empty", action="store_true", help="an empty plan is not an error")
    enable_utf8()
    args = parser.parse_args(argv)
    clear_cache()  # кэш живёт один вызов команды, а не процесс целиком

    try:
        layout = layout_from_args(args)
    except LayoutError as error:
        print(f"config error: {error}")
        return 3

    tasks = load_tasks(layout.tasks)
    if not tasks and not args.allow_empty:
        print(_empty_message(layout))
        return 3
    if not tasks:
        print(
            "warning: the empty plan was accepted because of --allow-empty — "
            "this is not proof of work, only a bootstrap escape hatch.",
            file=sys.stderr,
        )

    rows = collect(layout, tasks, args.with_detail)
    # ``stale`` в summary — счётчик вердикта (no-evidence входит в него), а
    # секции ниже разведены: у «нет доказательства» своя причина и свой текст.
    no_evidence = [row for row in rows if row["acceptance"] == "no-evidence"]
    stale = [
        row
        for row in rows
        if row["verdict"] == "stale" and row["acceptance"] != "no-evidence"
    ]
    incomplete = [row for row in rows if row["verdict"] == "incomplete"]
    unverified = [row for row in rows if row["verdict"] == "unverified"]
    no_closeout = [row for row in rows if row["verdict"] == "no-closeout"]
    summary = {
        "tasks": len(rows),
        "ok": sum(row["verdict"] == "ok" for row in rows),
        "stale": sum(row["verdict"] == "stale" for row in rows),
        "no_evidence": len(no_evidence),
        "incomplete": len(incomplete),
        "unverified": len(unverified),
        "no_closeout": len(no_closeout),
        "open": sum(row["verdict"] == "open" for row in rows),
    }

    if args.json:
        print(
            json.dumps(
                {"layout": layout.as_dict(), "rows": rows, "summary": summary},
                ensure_ascii=False,
                indent=2,
            )
        )
    else:
        print(f"Plan: {layout.describe()}")
        print(f"{'task':8} {'status':12} {'AC':6} {'shard':9} {'acceptance':13} verdict")
        for row in rows:
            shard = row["shard"] or "-"
            criteria = row["criteria"]
            ac = f"{criteria['checked']}/{criteria['total']}" if criteria["total"] else "-"
            print(
                f"{row['id']:8} {row['status']:12} {ac:6} {shard:9} "
                f"{row['acceptance']:13} {row['verdict']}"
            )
            if (
                row["verdict"] in {"stale", "incomplete"}
                and row["detail"]
                and row["acceptance"] != "no-evidence"
            ):
                print(f"{'':8} └─ {row['detail']}")
        if no_evidence:
            print("\nNO EVIDENCE (no doit record in this checkout, not a tree diff):")
            for row in no_evidence:
                print(
                    f" - {row['id']}: acceptance {row['shard']} has no record here "
                    f"(run plan-run {row['shard']})"
                )
        if stale:
            print("\nSTALE:")
            for row in stale:
                print(f" - {row['id']}: Done, but acceptance {row['shard']} is not confirmed")
        if incomplete:
            print("\nINCOMPLETE (Done with unchecked criteria):")
            for row in incomplete:
                print(f" - {row['id']}: {row['detail']}")
        if unverified:
            print("\nUNVERIFIED (historical, not blocking without --strict):")
            for row in unverified:
                print(f" - {row['id']}: {row['title'][:60]}")
        if no_closeout:
            print("\nNO CLOSEOUT (historical, not blocking without --strict):")
            for row in no_closeout:
                print(f" - {row['id']}: {row['title'][:60]}")

    if stale or no_evidence or incomplete:
        return 1
    if args.strict and (unverified or no_closeout):
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
