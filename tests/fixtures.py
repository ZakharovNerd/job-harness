"""Фейковые вакансии в формате Himalayas API. Только для тестов: компаний и вакансий не существует."""
import json
import time
from pathlib import Path

DAY = 86400


def raw(title, company, seniority, cats, excerpt, locs=(), lo=None, hi=None, age=3,
        etype="Full Time", expires_in=30):
    now = time.time()
    slug = title.lower().replace(" ", "-")
    guid = f"https://example.test/{company.lower()}/{slug}"
    return {
        "title": title, "excerpt": excerpt, "companyName": company, "companySlug": company.lower(),
        "employmentType": etype, "minSalary": lo, "maxSalary": hi, "salaryPeriod": "annual",
        "seniority": list(seniority), "currency": "USD", "locationRestrictions": list(locs),
        "timezoneRestrictions": [], "categories": list(cats), "parentCategories": ["Developer"],
        "description": f"<p>{excerpt}</p><ul><li>Python</li><li>Evaluation</li></ul>",
        "pubDate": int(now - age * DAY), "expiryDate": int(now + expires_in * DAY),
        "applicationLink": guid, "guid": guid,
    }


def make_jobs():
    mid, entry = ["Mid-level"], ["Entry-level"]
    return [
        raw("LLM Evaluation Engineer", "Acme", mid, ["LLM-Evaluation", "AI-Engineer"],
            "Build evals for AI products: AI evals engineer role with golden sets.", lo=90000, hi=120000, age=2),
        raw("AI Solutions Architect", "Beta", mid, ["Solutions-Architect", "AI"],
            "Design AI solutions together with customers.", age=5),
        raw("Senior ML Platform Engineer", "Gamma", ["Senior"], ["ML-Platform"],
            "AI platform team for senior engineers."),
        raw("LLM Evals Scientist", "Delta", entry, ["LLM-Evaluation"],
            "Research on LLM evaluation.", locs=["United States", "Canada"]),
        raw("AI Engineer On-Call Rotation", "Epsilon", mid, ["AI-Engineer"],
            "AI engineer who owns production incidents."),
        raw("AI Product Manager", "Zeta", mid, ["Product-Management", "AI"],
            "Own the AI roadmap.", lo=20000, hi=30000),
        raw("LLM Application Engineer", "Eta", mid, ["LLM", "AI-Engineer"],
            "Ship LLM features. Includes weekly on-call rotation.", locs=["Portugal", "Spain"], lo=90000, hi=110000),
        raw("Data Scientist LLM Evaluation", "Theta", mid, ["Data-Science", "LLM-Evaluation"],
            "Evaluate LLM outputs.", age=40),
        raw("Sales Engineer AI", "Iota", mid, ["Sales-Engineer", "AI"],
            "Pre-sales for AI products, carries a sales quota."),
        raw("Backend Developer", "Kappa", mid, ["Backend"], "Backend work at an AI startup."),
        raw("AI Evaluation Analyst", "Lambda", entry, ["AI-Evaluation", "Analyst"],
            "Analyze AI evaluation results.", lo=40000, hi=50000),
        raw("AI Solutions Architect Closed", "Mu", mid, ["Solutions-Architect"],
            "AI solutions, listing already closed.", expires_in=-1),
        raw("LLM Evaluation Specialist Part-time", "Nu", mid, ["LLM-Evaluation"],
            "Part-time LLM evaluation.", etype="Part Time"),
    ]


def write_fixture(path):
    path = Path(path)
    path.write_text(json.dumps(make_jobs()), encoding="utf-8")
    return path
