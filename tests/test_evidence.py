"""#21: доказательство приёмки лежит в репозитории, а не в локальной doit-БД.

Вердикт `Done`-задачи считается по коммитнутому индексу отпечатков `file_dep`,
поэтому свежий clone, CI и второй worktree видят то же состояние, что и машина,
где приёмка прогонялась.
"""

from __future__ import annotations

import json
import pathlib
import subprocess

from planlib import Layout, model
from planlib.cli import gate
from planlib.cli import run as plan_run
from planlib.cli import task as plan_task

CONFIG = """[plan-ledger]
root = "."
state = ".planlib"
tasks = "backlog/tasks"
tasks_base = "state"
dodo = ".planlib/dodo.py"
db = ".doit.db"
"""


def dodo_text(deps: list[str]) -> str:
    return (
        '"""acceptance"""\n'
        "import sys\n"
        "\n"
        "\n"
        "def task_s1():\n"
        "    return {\n"
        "        'actions': [[sys.executable, '-c', \"print('ok')\"]],\n"
        f"        'file_dep': {deps!r},\n"
        "        'verbosity': 2,\n"
        "    }\n"
    )


def build(tmp_path: pathlib.Path, deps: list[str] | None = None) -> Layout:
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    state = tmp_path / ".planlib"
    tasks = state / "backlog" / "tasks"
    tasks.mkdir(parents=True)
    (tmp_path / "plan-ledger.toml").write_text(CONFIG, encoding="utf-8")
    (state / "dodo.py").write_text(
        dodo_text(deps if deps is not None else [str(tmp_path / "src" / "app.py")]),
        encoding="utf-8",
    )
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    return Layout(
        root=tmp_path,
        state=state,
        tasks=tasks,
        dodo=state / "dodo.py",
        db=state / ".doit.db",
    )


def start_task(layout: Layout, shard: str = "s1") -> None:
    model.create(
        layout.tasks,
        title=f"{shard}: acceptance sample",
        slug="task-1",
        labels=[f"shard:{shard}"],
        acceptance=["acceptance passes"],
    )
    created = model.find(layout.tasks, "TASK-1")
    created.check(1)
    model.save(created, layout.tasks)


def prove(layout: Layout, shard: str = "s1") -> None:
    assert plan_run.main([shard, "--quiet"]) == 0
    assert (
        plan_task.main(
            ["set", "TASK-1", "--status", "Done", "--check-ac", "1", "--outcome", "proved"]
        )
        == 0
    )


def proved_task(layout: Layout, shard: str = "s1") -> None:
    start_task(layout, shard)
    prove(layout, shard)


def index_files(layout: Layout) -> list[pathlib.Path]:
    return sorted((layout.state / "evidence").glob("*.json"))


def drop_db(layout: Layout) -> None:
    for path in layout.state.glob(".doit.db*"):
        path.unlink()


def test_gate_is_green_without_the_doit_db(tmp_path, monkeypatch, capsys):
    layout = build(tmp_path)
    monkeypatch.chdir(tmp_path)
    proved_task(layout)
    assert len(index_files(layout)) == 1, "один набор file_dep — один файл индекса"
    capsys.readouterr()

    drop_db(layout)
    assert gate.main([]) == 0, "версия в репозитории не зависит от локальной БД"
    output = capsys.readouterr().out
    assert "up-to-date" in output
    assert not list(layout.state.glob(".doit.db*")), "приёмка из индекса не зовёт doit"

    assert gate.main(["--json"]) == 0
    row = json.loads(capsys.readouterr().out)["rows"][0]
    assert row["acceptance"] == "up-to-date"
    assert row["evidence"] == "index"


def test_changed_file_is_reported_without_doit(tmp_path, monkeypatch, capsys):
    layout = build(tmp_path)
    monkeypatch.chdir(tmp_path)
    proved_task(layout)
    drop_db(layout)
    capsys.readouterr()

    (tmp_path / "src" / "app.py").write_text("VALUE = 2\n", encoding="utf-8")
    assert gate.main([]) == 1
    output = capsys.readouterr().out
    assert "changed: src/app.py" in output


def test_missing_file_dep_is_error(tmp_path, monkeypatch, capsys):
    layout = build(tmp_path)
    monkeypatch.chdir(tmp_path)
    proved_task(layout)
    drop_db(layout)
    capsys.readouterr()

    (tmp_path / "src" / "app.py").unlink()
    assert gate.main(["--json"]) == 1
    row = json.loads(capsys.readouterr().out)["rows"][0]
    assert row["acceptance"] == "error"
    assert row["detail"].startswith("missing file_dep:")


def test_definition_change_voids_the_proof(tmp_path, monkeypatch, capsys):
    layout = build(tmp_path)
    monkeypatch.chdir(tmp_path)
    proved_task(layout)
    drop_db(layout)
    capsys.readouterr()

    layout.dodo.write_text(
        layout.dodo.read_text(encoding="utf-8") + "\n# deps changed\n", encoding="utf-8"
    )
    assert gate.main(["--json"]) == 1
    row = json.loads(capsys.readouterr().out)["rows"][0]
    assert row["acceptance"] == "no-evidence"
    assert "definition changed" in row["detail"]


def test_missing_index_is_no_evidence(tmp_path, monkeypatch, capsys):
    layout = build(tmp_path)
    monkeypatch.chdir(tmp_path)
    proved_task(layout)
    drop_db(layout)
    for path in index_files(layout):
        path.unlink()
    capsys.readouterr()

    assert gate.main(["--json"]) == 1
    row = json.loads(capsys.readouterr().out)["rows"][0]
    assert row["acceptance"] == "no-evidence"
    assert "is missing" in row["detail"]


def test_plan_run_done_backfills_a_pre_06_closeout(tmp_path, monkeypatch, capsys):
    layout = build(tmp_path)
    monkeypatch.chdir(tmp_path)
    proved_task(layout)

    # closeout 0.5.x: outcome есть, отпечатка нет
    task = model.find(layout.tasks, "TASK-1")
    task.closeout.evidence = {
        key: value for key, value in task.closeout.evidence.items() if key not in {"set", "tree"}
    }
    model.save(task, layout.tasks)
    for path in index_files(layout):
        path.unlink()
    drop_db(layout)
    capsys.readouterr()
    assert gate.main([]) == 1, "без отпечатка и без БД доказательства нет"

    capsys.readouterr()
    assert plan_run.main(["--done"]) == 0
    assert "evidence refreshed for 1 Done task(s)" in capsys.readouterr().out
    refreshed = model.find(layout.tasks, "TASK-1")
    assert refreshed.closeout.evidence.get("set")
    assert refreshed.closeout.evidence.get("tree")

    drop_db(layout)
    assert gate.main([]) == 0, "после бэкфилла вердикт снова из репозитория"


def test_crlf_checkout_shares_the_fingerprint(tmp_path, monkeypatch):
    layout = build(tmp_path)
    subprocess.run(["git", "-C", str(tmp_path), "config", "core.autocrlf", "true"], check=True)
    monkeypatch.chdir(tmp_path)
    proved_task(layout)
    recorded = json.loads(index_files(layout)[0].read_text(encoding="utf-8"))["ids"]
    assert next(iter(recorded.values())).startswith("git:")

    # тот же коммит, но CRLF-чекаут (Windows) вместо LF (CI): blob id тот же
    (tmp_path / "src" / "app.py").write_bytes(b"VALUE = 1\r\n")
    drop_db(layout)
    assert gate.main([]) == 0


def test_the_plan_state_is_excluded_from_the_fingerprint(tmp_path, monkeypatch, capsys):
    layout = build(tmp_path)
    monkeypatch.chdir(tmp_path)
    start_task(layout)
    task_file = tmp_path / ".planlib" / "backlog" / "tasks" / "task-1.md"
    layout.dodo.write_text(
        dodo_text([str(tmp_path / "src" / "app.py"), str(task_file)]), encoding="utf-8"
    )
    prove(layout)
    captured = capsys.readouterr()
    assert "excluded from evidence" in captured.err
    payload = json.loads(index_files(layout)[0].read_text(encoding="utf-8"))
    assert payload["paths"] == ["src/app.py"], "план не инвалидирует собственное доказательство"

    # правка задачи переписывает её .md, но вердикт протухнуть не должен
    assert plan_task.main(["set", "TASK-1", "--note", "touched"]) == 0
    drop_db(layout)
    assert gate.main([]) == 0


def test_refresh_on_a_changed_tree_keeps_the_old_proof_for_diagnosis(
    tmp_path, monkeypatch, capsys
):
    layout = build(tmp_path)
    monkeypatch.chdir(tmp_path)
    proved_task(layout)
    capsys.readouterr()

    (tmp_path / "src" / "app.py").write_text("VALUE = 2\n", encoding="utf-8")
    assert plan_task.main(["set", "TASK-1", "--refresh-evidence"]) == 0
    refreshed = model.find(layout.tasks, "TASK-1")
    assert refreshed.closeout.evidence["result"] == "run"
    assert refreshed.closeout.evidence.get("set"), "старый отпечаток остаётся для диагностики"

    drop_db(layout)
    capsys.readouterr()
    assert gate.main([]) == 1
    assert "changed: src/app.py" in capsys.readouterr().out


def test_refresh_after_a_new_run_repoints_the_proof(tmp_path, monkeypatch, capsys):
    layout = build(tmp_path)
    monkeypatch.chdir(tmp_path)
    proved_task(layout)
    capsys.readouterr()

    (tmp_path / "src" / "app.py").write_text("VALUE = 2\n", encoding="utf-8")
    assert plan_run.main(["s1", "--quiet"]) == 0
    assert plan_task.main(["set", "TASK-1", "--refresh-evidence"]) == 0
    drop_db(layout)
    capsys.readouterr()
    assert gate.main([]) == 0
    assert "up-to-date" in capsys.readouterr().out


def test_refresh_evidence_closes_the_gap_for_a_task_without_closeout(
    tmp_path, monkeypatch, capsys
):
    layout = build(tmp_path)
    monkeypatch.chdir(tmp_path)
    start_task(layout)
    assert plan_run.main(["s1", "--quiet"]) == 0
    task = model.find(layout.tasks, "TASK-1")
    task.status = "Done"
    task.closed = "2026-01-01 00:00"
    model.save(task, layout.tasks)
    capsys.readouterr()

    assert plan_task.main(["set", "TASK-1", "--refresh-evidence"]) == 0
    saved = model.find(layout.tasks, "TASK-1")
    assert saved.closeout is not None
    assert saved.closeout.outcome == "", "outcome не выдумывается"
    assert "outcome" not in saved.closeout.to_dict()
    assert saved.closeout.evidence.get("set")
    assert saved.closeout.evidence.get("tree")

    drop_db(layout)
    capsys.readouterr()
    assert gate.main([]) == 0, "доказательство теперь в репозитории"
    output = capsys.readouterr().out
    assert "up-to-date" in output
    assert "no-closeout" in output, "амнистия 0.4.x остаётся видимой"
    assert gate.main(["--strict"]) == 2


def test_plan_run_done_backfills_a_task_without_closeout(tmp_path, monkeypatch, capsys):
    layout = build(tmp_path)
    monkeypatch.chdir(tmp_path)
    start_task(layout)
    assert plan_run.main(["s1", "--quiet"]) == 0
    task = model.find(layout.tasks, "TASK-1")
    task.status = "Done"
    task.closed = "2026-01-01 00:00"
    model.save(task, layout.tasks)
    capsys.readouterr()

    assert plan_run.main(["--done"]) == 0
    output = capsys.readouterr().out
    assert "evidence refreshed for 1 Done task(s)" in output
    assert "no closeout: evidence recorded" in output
    assert "plan-task set TASK-1 --outcome" in output
    saved = model.find(layout.tasks, "TASK-1")
    assert saved.closeout.evidence.get("tree")

    drop_db(layout)
    assert gate.main([]) == 0


def test_plan_run_done_reports_skipped_tasks(tmp_path, monkeypatch, capsys):
    layout = build(tmp_path)
    monkeypatch.chdir(tmp_path)
    proved_task(layout)
    capsys.readouterr()
    monkeypatch.setattr(
        "planlib.cli.run.acceptance_state", lambda layout_arg, shard: "run"
    )

    assert plan_run.main(["--done"]) == 0
    output = capsys.readouterr().out
    assert "skipped Done task(s) without an up-to-date acceptance" in output
    assert "TASK-1" in output


def test_refresh_evidence_refuses_an_open_task_without_closeout(tmp_path, monkeypatch, capsys):
    layout = build(tmp_path)
    monkeypatch.chdir(tmp_path)
    start_task(layout)
    capsys.readouterr()
    assert plan_task.main(["set", "TASK-1", "--refresh-evidence"]) == 1
    output = capsys.readouterr().out
    assert "has no closeout" in output and "not Done" in output
