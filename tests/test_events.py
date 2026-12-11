"""Журнал событий: запись, классификация ошибок, связка шагов через trace_id."""
import json
import tempfile
from pathlib import Path

from job_harness import core, events


def test_log_writes_and_classifies(monkeypatch):
    d = Path(tempfile.mkdtemp())
    monkeypatch.setattr(core, "DATA_DIR", d)
    t = events.new_trace()
    events.log("search", "tool:search_jobs", "ok", 1234.4, n_results=8)
    events.log("search", "tool:search_jobs", "error", 10,
               "ToolError: Storage folder x/qdrant is already accessed by another instance of Qdrant client")
    rows = [json.loads(x) for x in (d / "events.jsonl").read_text().splitlines()]
    assert [r["status"] for r in rows] == ["ok", "error"]
    assert all(r["trace_id"] == t for r in rows)
    assert rows[0]["duration_ms"] == 1234 and rows[0]["n_results"] == 8
    assert rows[1]["error_type"] == "storage_locked" and rows[1]["needs_human"] is True


def test_cost():
    assert events.cost_usd(1_000_000, 0) == 3.0 and events.cost_usd(0, 1000) == 0.015


def test_billing_error_needs_human():
    kind, human = events.classify("BadRequestError: Error code: 400 - Your credit balance is too low to access the Anthropic API")
    assert kind == "billing" and human is True
