"""
数据问题样例回归：eval/data_questions.js
onl 的参考 SQL 全部通过只读拦截且结果与期望一致。"""

from __future__ import annotations

import json
from pathlib import Path

from app.services.sql_guard import run_readonly_sql

QUESTIONS_PATH = Path(__file__).resolve().parents[1] / "eval" / "data_questions.jsonl"


def _load_questions() -> list[dict]:
    text = QUESTIONS_PATH.read_text(encoding="utf-8")
    return [json.loads(line) for line in text.splitlines() if line.strip()]


def test_data_questions_file_is_valid():
    questions = _load_questions()
    assert len(questions) == 12
    ids = [q["id"] for q in questions]
    assert len(set(ids)) == len(ids)
    for q in questions:
        assert q["question"] and q["reference_sql"] and q["expected_rows"]


def test_reference_sql_matches_expected_rows(test_db_path):
    for q in _load_questions():
        result = run_readonly_sql(q["reference_sql"], db_path=test_db_path)
        assert result.query_id.startswith("Q"), q["id"]
        assert result.rows == q["expected_rows"], q["id"]
