"""#20: нет записи в doit-БД — это ``no-evidence``, а не список изменившихся файлов.

Проверка ведётся до первого вызова doit: вопрос «есть ли доказательство»
read-only, он не должен ни создавать БД, ни превращаться в ложный diff.
"""

from __future__ import annotations

import json
import pathlib

from planlib import Layout, evidence_state, model
from planlib.acceptance import (
    acceptance_detail,
    acceptance_state,
    acceptance_states,
    clear_cache,
)
from planlib.cli import gate, run as plan_run
from planlib.cli import status as plan_status
from planlib.doit_cli import run as run_doit

DODO = '''"""acceptance for the no-evidence test"""

import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parent
DB = ROOT / ".doit.db"
DOIT_CONFIG = {"verbosity": 0, "dep_file": str(DB)}


def _accept():
    return {
        "actions": [[sys.executable, "-c", "print('ok')"]],
        "file_dep": [str(ROOT / "src" / "app.py")],
    }


def task_s1():
    return _accept()


def task_s2():
    return _accept()
'''

CONFIG = """[plan-ledger]
root = "."
state = "."
tasks = "backlog/tasks"
dodo = "dodo.py"
db = ".doit.db"
"""


def build(tmp_path: pathlib.Path) -> Layout:
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    (tmp_path / "backlog" / "tasks").mkdir(parents=True)
    (tmp_path / "plan-ledger.toml").write_text(CONFIG, encoding="utf-8")
    (tmp_path / "dodo.py").write_text(DODO, encoding="utf-8")
    return Layout(
        root=tmp_path,
        state=tmp_path,
        tasks=tmp_path / "backlog" / "tasks",
        dodo=tmp_path / "dodo.py",
        db=tmp_path / ".doit.db",
    )


def done_task(layout: Layout, shards: tuple[str, ...] = ("s1",)) -> None:
    for index, shard in enumerate(shards, start=1):
        model.create(
            layout.tasks,
            title=f"{shard}: acceptance sample",
            labels=[f"shard:{shard}"],
            acceptance=["acceptance passes"],
            status="Done",
        )
        created = model.find(layout.tasks, f"TASK-{index}")
        created.check(1)
        model.save(created, layout.tasks)


def db_files(layout: Layout) -> list[pathlib.Path]:
    return sorted(layout.state.glob(".doit.db*"))


def test_missing_db_decides_without_a_doit_call(tmp_path, monkeypatch):
    layout = build(tmp_path)

    def boom(*args, **kwargs):  # pragma: no cover - вызывается только при регрессе
        raise AssertionError("doit must not run when there is no evidence")

    monkeypatch.setattr("planlib.doit_cli.subprocess.run", boom)
    assert evidence_state(layout, "s1") == "none"
    assert acceptance_state(layout, "s1") == "no-evidence"
    assert acceptance_states(layout) is None, "батч тоже не должен создавать БД"
    detail = acceptance_detail(layout, "s1")
    assert detail.startswith("no acceptance in this environment:")
    assert "changed" not in detail


def test_a_db_created_by_doit_list_status_still_has_no_record(tmp_path):
    """Пустая БД, оставленная прежним `plan-check`/`doit list --status`."""
    layout = build(tmp_path)
    result = run_doit(layout, "list", "--status")
    assert result.returncode == 0
    assert db_files(layout), "doit сам создаёт файлы БД"
    clear_cache()

    assert evidence_state(layout, "s1") == "none"
    assert acceptance_state(layout, "s1") == "no-evidence"
    assert "changed" not in acceptance_detail(layout, "s1")


def test_shard_without_a_record_is_no_evidence_while_a_proved_one_is_clean(tmp_path):
    layout = build(tmp_path)
    assert plan_run.main(["s2", "--quiet", "--project", str(tmp_path)]) == 0
    clear_cache()

    assert evidence_state(layout, "s2") == "db"
    assert evidence_state(layout, "s1") == "none"
    assert acceptance_state(layout, "s2") == "up-to-date"
    assert acceptance_state(layout, "s1") == "no-evidence"


def test_gate_reports_no_evidence_and_creates_no_db(tmp_path, capsys):
    layout = build(tmp_path)
    done_task(layout)
    assert plan_run.main(["s1", "--quiet", "--project", str(tmp_path)]) == 0
    capsys.readouterr()
    assert gate.main(["--project", str(tmp_path)]) == 0, "приёмка пройдена, closeout не блокирует"

    for path in db_files(layout):
        path.unlink()
    capsys.readouterr()

    assert gate.main(["--project", str(tmp_path)]) == 1
    output = capsys.readouterr().out
    assert "no-evidence" in output
    assert "NO EVIDENCE" in output
    assert "changed" not in output, "дерево не менялось: списка путей быть не должно"
    assert not db_files(layout), "read-only вопрос не должен создавать БД"

    assert gate.main(["--project", str(tmp_path)]) == 1
    assert not db_files(layout), "повторный вызов видит ту же пустую картину"


def test_gate_json_marks_missing_evidence(tmp_path, capsys):
    layout = build(tmp_path)
    done_task(layout)
    assert gate.main(["--project", str(tmp_path), "--json"]) == 1
    data = json.loads(capsys.readouterr().out)
    row = data["rows"][0]
    assert row["acceptance"] == "no-evidence"
    assert row["evidence"] == "none"
    assert row["detail"].startswith("no acceptance in this environment:")
    assert "changed" not in row["detail"]
    assert data["summary"]["no_evidence"] == 1
    assert data["summary"]["stale"] == 1, "вердикт остаётся stale: неподтверждённое не зелёное"


def test_status_carries_evidence_and_counts_no_evidence(tmp_path, capsys):
    layout = build(tmp_path)
    done_task(layout)
    assert plan_status.main(["--project", str(tmp_path), "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["tasks"][0]["evidence"] == "none"
    assert data["summary"]["no_evidence"] == 1

    assert plan_status.main(["--project", str(tmp_path)]) == 0
    output = capsys.readouterr().out
    assert "no evidence 1" in output
    assert "no acceptance in this environment:" in output
