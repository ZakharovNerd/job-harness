"""Сборка метрик: шаги из журнала и восстановленные из истории не задваиваются."""
import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _history(ids):
    h = []
    for i in ids:
        h.append({"role": "assistant", "content": [{"type": "tool_use", "id": i, "name": "search_jobs", "input": {}}]})
        h.append({"role": "user", "content": [{"type": "tool_result", "tool_use_id": i, "content": '{"jobs": []}'}]})
    return h


def test_journal_and_history_are_not_double_counted(tmp_path):
    u = tmp_path / "users" / "1"
    u.mkdir(parents=True)
    (u / "seen.json").write_text(json.dumps({"j1": 100.0}))
    (u / "feedback.json").write_text("[]")
    (u / "chat_history.json").write_text(json.dumps(_history(["old", "new"])))
    # «new» уже есть в журнале, причём с временем раньше последней подборки: отсечка по времени его бы пропустила
    (u / "events.jsonl").write_text(json.dumps({"ts": 50.0, "trace_id": "t", "task": "search", "stage": "tool:search_jobs",
                                                "status": "ok", "duration_ms": 10, "tool_use_id": "new"}) + "\n")
    out = tmp_path / "out"
    subprocess.run([sys.executable, str(ROOT / "scripts" / "build_metrics.py"), "--data", str(tmp_path), "--out", str(out)],
                   check=True, capture_output=True, env={"HARNESS_EMBEDDER": "hash", "HARNESS_DATA_DIR": str(tmp_path / "d"),
                                                         "PATH": "/usr/bin:/bin"})
    rows = (out / "events.csv").read_text().splitlines()[1:]
    assert len(rows) == 2                                   # old из истории + new из журнала, без дубля
    assert sum("журнал" in r for r in rows) == 1
