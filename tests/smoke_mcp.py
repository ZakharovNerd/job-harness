"""Прогон через настоящий MCP-протокол (stdio) в офлайн-режиме. Запуск: python tests/smoke_mcp.py"""
import asyncio
import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tests"))

from fixtures import write_fixture  # noqa: E402
from mcp import ClientSession, StdioServerParameters  # noqa: E402
from mcp.client.stdio import stdio_client  # noqa: E402

EXPECTED = {"get_state", "save_profile", "sample_role", "search_jobs", "get_job_details", "rate_job", "show_job", "next_job", "read_url", "export_data", "set_digest"}


def payload(res):
    return json.loads(res.content[0].text)


async def main():
    tmp = Path(tempfile.mkdtemp())
    env = {**os.environ, "HARNESS_EMBEDDER": "hash", "HARNESS_DATA_DIR": str(tmp / "data"), "HARNESS_FIXTURE": str(write_fixture(tmp / "jobs.json"))}
    params = StdioServerParameters(command=sys.executable, args=[str(ROOT / "server.py")], env=env)
    async with stdio_client(params) as (r, w):
        async with ClientSession(r, w) as s:
            init = await s.initialize()
            assert init.instructions and "get_state" in init.instructions
            tools = {t.name for t in (await s.list_tools()).tools}
            assert tools == EXPECTED, tools
            assert "start" in {p.name for p in (await s.list_prompts()).prompts}

            st = payload(await s.call_tool("get_state", {}))
            assert st["onboarding_complete"] is False and "playbook" in st

            sv = payload(await s.call_tool("save_profile", {"updates": {
                "summary": "Оценка качества LLM", "queries": ["llm evaluation"], "work_from_country": "Portugal",
                "seniority": ["Mid-level"], "avoid_keywords": ["on-call"]}}))
            assert sv["profile"]["queries"] == ["llm evaluation"]

            sr = payload(await s.call_tool("sample_role", {"role": "LLM Evaluation Engineer", "n": 3}))
            assert sr["samples"]

            found = payload(await s.call_tool("search_jobs", {"limit": 5}))
            top = [j for j in found["jobs"] if j["title"] == "LLM Evaluation Engineer"]
            assert top, [j["title"] for j in found["jobs"]]
            jid = top[0]["id"]

            det = payload(await s.call_tool("get_job_details", {"job_id": jid}))
            assert det["description"]

            rt = payload(await s.call_tool("rate_job", {"job_id": jid, "rating": "dislike", "reason": "слишком общий"}))
            assert rt["totals"]["dislikes"] == 1

            bad = payload(await s.call_tool("rate_job", {"job_id": "nope", "rating": "like"}))
            assert "error" in bad

            st = payload(await s.call_tool("get_state", {}))
            assert st["onboarding_complete"] is True and st["counts"]["dislikes"] == 1
            assert st["digest"]["configured"] is False                      # про расписание ещё не спрашивали
            dg = payload(await s.call_tool("set_digest", {"frequency": "biweekly", "weekday": "пятница", "time": "10:30", "count": 7}))
            assert dg["enabled"] and dg["count"] == 7 and "раз в две недели" in dg["text"] and "10:30" in dg["text"]
            assert "error" in payload(await s.call_tool("set_digest", {"count": 99}))
            assert payload(await s.call_tool("get_state", {}))["digest"]["configured"] is True

            # карточка с UI: инструмент несёт ссылку на ресурс, ресурс отдаётся с нужным MIME
            tl = {t.name: t for t in (await s.list_tools()).tools}
            assert (tl["show_job"].meta or {}).get("ui", {}).get("resourceUri") == "ui://job-harness/job-card"
            res = await s.read_resource("ui://job-harness/job-card")
            assert res.contents[0].mimeType == "text/html;profile=mcp-app" and "tools/call" in res.contents[0].text
            card = payload(await s.call_tool("show_job", {"job_id": jid, "why": "тест", "risk": ""}))
            assert card["title"] == "LLM Evaluation Engineer" and card["why"] == "тест"

            ex = payload(await s.call_tool("export_data", {}))
            md = Path(ex["markdown"]).read_text(encoding="utf-8")
            assert ex["counts"]["ratings"] == 1 and "слишком общий" in md and "Qualtrics" not in md
            assert json.loads(Path(ex["json"]).read_text(encoding="utf-8"))["profile"]["work_from_country"] == "Portugal"
    print("MCP smoke test: ok (11 инструментов, карточка с кнопками, экспорт, prompt start, инструкции доставлены)")


asyncio.run(main())
