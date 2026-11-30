import json
from datetime import datetime, timedelta

import pytest
from factories import FakeEmbedder, at, issue
from typer.testing import CliRunner

from cbrd_dup import cli, feedback
from cbrd_dup.cli import app
from cbrd_dup.index import Index

runner = CliRunner()


@pytest.fixture
def embedder(monkeypatch):
    fake = FakeEmbedder()
    monkeypatch.setattr(cli, "make_embedder", lambda index, threads: fake)
    return fake


def build_index(path, issues, fake_embedder):
    with Index(path) as index:
        index.apply(issues, at(200), [], replace_all=True)
        index.embed_pending(fake_embedder)
        fake_embedder.calls.clear()
        return index


def test_feedback_add_supports_draft_title_key_url_and_idempotent_upsert(tmp_path, embedder):
    idx_dir = tmp_path / "index"
    build_index(
        idx_dir,
        [
            issue("CBRD-10", at(0), "heap vacuum crash", "ER_HEAP_UNKNOWN_OBJECT"),
            issue("CBRD-20", at(100), "vacuum heap crash", "same bug in heap_file.c"),
        ],
        embedder,
    )
    draft = tmp_path / "sub" / "my-draft.md"
    draft.parent.mkdir(parents=True)
    draft.write_text("# Heap vacuum crash\n\nER_HEAP_UNKNOWN_OBJECT in heap_file.c\n", encoding="utf-8")

    res1 = runner.invoke(
        app,
        [
            "feedback",
            "add",
            str(draft),
            "--match",
            "https://jira.cubrid.org/browse/cbrd-10?focusedCommentId=1",
            "--verdict",
            "duplicate",
            "--rank",
            "1",
            "--note",
            "caught before filing",
            "--at",
            "2024-03-05 15:00",
            "--index-dir",
            str(idx_dir),
            "--json",
        ],
    )
    assert res1.exit_code == 0, res1.stderr
    saved1 = json.loads(res1.stdout)
    assert saved1["created"] is True
    assert saved1["candidate_key"] == "CBRD-10"
    assert saved1["draft_path"] == "my-draft.md"
    assert saved1["verdict"] == "duplicate"
    assert saved1["observed_rank"] == 1
    assert saved1["note"] == "caught before filing"

    # Re-recording the exact same draft + match updates in place instead of creating a duplicate entry.
    res_upsert = runner.invoke(
        app,
        [
            "feedback",
            "add",
            str(draft),
            "--match",
            "CBRD-10",
            "--verdict",
            "related",
            "--note",
            "actually related",
            "--index-dir",
            str(idx_dir),
            "--json",
        ],
    )
    assert res_upsert.exit_code == 0, res_upsert.stderr
    saved_upsert = json.loads(res_upsert.stdout)
    assert saved_upsert["created"] is False
    assert saved_upsert["id"] == saved1["id"]
    assert saved_upsert["verdict"] == "related"

    # Title + stdin
    res_title = runner.invoke(
        app,
        [
            "feedback",
            "add",
            "--title",
            "loaddb slow",
            "--match",
            "CBRD-10",
            "--verdict",
            "unrelated",
            "--index-dir",
            str(idx_dir),
            "--json",
        ],
        input="takes too long\n",
    )
    assert res_title.exit_code == 0, res_title.stderr
    assert json.loads(res_title.stdout)["source_kind"] == "title"

    # Key / browse URL source reads summary/description and created timestamp from the index.
    res_key = runner.invoke(
        app,
        [
            "feedback",
            "add",
            "https://jira.cubrid.org/browse/CBRD-20",
            "--match",
            "CBRD-10",
            "--verdict",
            "missed",
            "--index-dir",
            str(idx_dir),
            "--json",
        ],
    )
    assert res_key.exit_code == 0, res_key.stderr
    saved_key = json.loads(res_key.stdout)
    assert saved_key["source_kind"] == "key"
    assert saved_key["source_key"] == "CBRD-20"
    assert saved_key["recorded_at"] == at(100).isoformat()

    entries = feedback.load_entries(idx_dir / "feedback.jsonl")
    assert len(entries) == 3


@pytest.mark.parametrize(
    ("args", "expected_code", "message"),
    [
        (["--match", "CUBRIDQA-10"], 2, "CUBRIDQA-10 belongs to project CUBRIDQA"),
        (["--match", "https://jira.cubrid.org/browse/CUBRIDQA-10"], 2, "CUBRIDQA"),
        (["--match", "not-a-key"], 2, "neither a CBRD issue key"),
        (["--match", "CBRD-10", "--verdict", "bogus"], 2, "unknown verdict"),
        (["--match", "CBRD-10", "--rank", "0"], 2, "--rank"),
        (["--match", "CBRD-10", "--at", "not-a-date"], 2, "invalid timestamp"),
    ],
)
def test_feedback_add_validation_errors(tmp_path, args, expected_code, message):
    res = runner.invoke(
        app,
        ["feedback", "add", "--title", "t", *args, "--index-dir", str(tmp_path / "idx")],
        input="body",
    )
    assert res.exit_code == expected_code
    assert message in res.stderr or message in res.output


def test_feedback_add_rejects_self_match_and_missing_key(tmp_path, embedder):
    idx_dir = tmp_path / "index"
    build_index(idx_dir, [issue("CBRD-10", at(0), "heap crash")], embedder)

    self_match = runner.invoke(
        app, ["feedback", "add", "CBRD-10", "--match", "CBRD-10", "--index-dir", str(idx_dir)]
    )
    assert self_match.exit_code == 2
    assert "cannot both be CBRD-10" in self_match.stderr

    missing = runner.invoke(
        app, ["feedback", "add", "CBRD-404", "--match", "CBRD-10", "--index-dir", str(idx_dir)]
    )
    assert missing.exit_code == 2
    assert "CBRD-404 is not in the index" in missing.stderr


def test_feedback_list_and_remove_by_prefix(tmp_path):
    fb_file = tmp_path / "feedback.jsonl"
    empty = runner.invoke(app, ["feedback", "list", "--file", str(fb_file)])
    assert empty.exit_code == 0
    assert "No feedback entries" in empty.stdout

    e1 = feedback.make_entry(
        source=None,
        title="heap crash",
        stdin=lambda: "heap_file.c",
        max_chars=1000,
        match="CBRD-1",
        verdict="duplicate",
        clock=lambda: at(50),
    )
    e2 = feedback.make_entry(
        source=None,
        title="loaddb slow",
        stdin=lambda: "slow",
        max_chars=1000,
        match="CBRD-2",
        verdict="unrelated",
        clock=lambda: at(60),
    )
    # Force an identical prefix in an ambiguity check separately; here remove e1 by prefix.
    feedback.upsert_entry(fb_file, e1)
    feedback.upsert_entry(fb_file, e2)

    filtered = runner.invoke(app, ["feedback", "list", "--verdict", "duplicate", "--file", str(fb_file), "--json"])
    assert filtered.exit_code == 0
    rows = json.loads(filtered.stdout)
    assert [r["id"] for r in rows] == [e1.id]

    removed = runner.invoke(app, ["feedback", "remove", e1.id[:6], "--file", str(fb_file)])
    assert removed.exit_code == 0
    assert f"Removed feedback {e1.id}" in removed.stdout
    assert [e.id for e in feedback.load_entries(fb_file)] == [e2.id]

    missing = runner.invoke(app, ["feedback", "remove", "deadbeef", "--file", str(fb_file)])
    assert missing.exit_code == 2
    assert "no feedback entry matching" in missing.stderr

    # Ambiguous prefix
    dup_prefix = e2.model_copy(update={"id": e2.id[:6] + "ffffff", "candidate_key": "CBRD-3"})
    feedback.upsert_entry(fb_file, dup_prefix)
    ambig = runner.invoke(app, ["feedback", "remove", e2.id[:6], "--file", str(fb_file)])
    assert ambig.exit_code == 2
    assert "ambiguous id prefix" in ambig.stderr


def test_eval_feedback_enforces_cutoff_masks_detects_regressions_and_writes_out(tmp_path, embedder):
    idx_dir = tmp_path / "index"
    issues = [
        issue("CBRD-1", at(0), "heap_update crash in vacuum", "ER_HEAP_UNKNOWN_OBJECT in heap_file.c"),
        issue("CBRD-2", at(10), "loaddb slow", "loaddb takes an hour"),
        issue("CBRD-3", at(20), "csql help typo", "typo in csql --help"),
        issue("CBRD-4", at(200), "future duplicate issue", "heap_update crash in vacuum"),
    ]
    build_index(idx_dir, issues, embedder)
    fb_file = tmp_path / "feedback.jsonl"

    # 1. Caught duplicate (should rank #1 -> OK)
    e_dup = feedback.make_entry(
        source=None,
        title="Crash in heap_update during vacuum (CBRD-1)",
        stdin=lambda: "ER_HEAP_UNKNOWN_OBJECT in heap_file.c",
        max_chars=1000,
        match="CBRD-1",
        verdict="duplicate",
        clock=lambda: at(100),
    )
    # 2. Missed duplicate that IS found when searched (recovered)
    e_missed = feedback.make_entry(
        source=None,
        title="loaddb hangs forever",
        stdin=lambda: "loaddb takes an hour",
        max_chars=1000,
        match="CBRD-2",
        verdict="missed",
        clock=lambda: at(100),
    )
    # 3. Unrelated false positive present in top 10
    e_unrel = feedback.make_entry(
        source=None,
        title="csql help typo",
        stdin=lambda: "typo in csql --help",
        max_chars=1000,
        match="CBRD-3",
        verdict="unrelated",
        clock=lambda: at(100),
    )
    # 4. Skipped: candidate created after recorded_at
    e_future = feedback.make_entry(
        source=None,
        title="heap_update crash",
        stdin=lambda: "vacuum",
        max_chars=1000,
        match="CBRD-4",
        verdict="duplicate",
        clock=lambda: at(100),
    )
    # 5. Skipped: candidate not in index
    e_missing = feedback.make_entry(
        source=None,
        title="ghost issue",
        stdin=lambda: "ghost",
        max_chars=1000,
        match="CBRD-999",
        verdict="related",
        clock=lambda: at(100),
    )
    for item in (e_dup, e_missed, e_unrel, e_future, e_missing):
        feedback.upsert_entry(fb_file, item)

    out_json = tmp_path / "feedback-eval.json"
    res = runner.invoke(
        app,
        [
            "eval",
            "feedback",
            "--file",
            str(fb_file),
            "--index-dir",
            str(idx_dir),
            "--strict",
            "--out",
            str(out_json),
        ],
    )
    assert res.exit_code == 0, res.stdout + res.stderr
    assert "duplicate` (regression guard): top-10 1/1, top-20 1/1 (skipped 1, regressions 0)" in res.stdout
    assert "missed` (recovery): top-10 1/1, top-20 1/1" in res.stdout
    assert "unrelated` (false positives): in top-10 1/1" in res.stdout
    assert "FP@10" in res.stdout
    assert "SKIP (candidate created at or after recorded_at)" in res.stdout
    assert "SKIP (candidate not in index)" in res.stdout

    doc = json.loads(out_json.read_text(encoding="utf-8"))
    assert doc["schema"] == feedback.SCHEMA
    assert doc["summary"]["duplicate"]["regressions"] == []
    # Confirm CBRD-4 (at(200)) never leaked into results evaluated at at(100).
    assert doc["entries"][0]["rank"] == 1

    # Now add a duplicate entry whose match has no lexical overlap -> under --method bm25 --strict exits 1!
    e_reg = feedback.make_entry(
        source=None,
        title="completely unrelated words alpha beta gamma",
        stdin=lambda: "delta epsilon zeta",
        max_chars=1000,
        match="CBRD-3",
        verdict="duplicate",
        clock=lambda: at(100),
    )
    feedback.upsert_entry(fb_file, e_reg)
    strict_fail = runner.invoke(
        app,
        [
            "eval",
            "feedback",
            "--file",
            str(fb_file),
            "--index-dir",
            str(idx_dir),
            "--method",
            "bm25",
            "--strict",
            "--no-recency",
        ],
    )
    assert strict_fail.exit_code == 1
    assert "REGRESSION" in strict_fail.stdout
    assert "regressions 1" in strict_fail.stdout


def test_eval_feedback_respects_recency_flag(tmp_path, embedder):
    now = at(0) + timedelta(days=400)
    idx_dir = tmp_path / "index"
    issues = [
        issue("CBRD-1", now - timedelta(days=365), "exact heap vacuum crash", "heap_update crash"),
        issue("CBRD-2", now - timedelta(hours=1), "exact heap", "unrelated"),
    ]
    build_index(idx_dir, issues, embedder)
    fb_file = tmp_path / "feedback.jsonl"
    entry = feedback.make_entry(
        source=None,
        title="exact heap vacuum crash",
        stdin=lambda: "heap_update crash",
        max_chars=1000,
        match="CBRD-1",
        verdict="duplicate",
        clock=lambda: now,
    )
    feedback.upsert_entry(fb_file, entry)
    out = tmp_path / "out.json"
    res = runner.invoke(
        app,
        [
            "eval",
            "feedback",
            "--file",
            str(fb_file),
            "--index-dir",
            str(idx_dir),
            "--no-recency",
            "--out",
            str(out),
        ],
    )
    assert res.exit_code == 0, res.stderr
    doc = json.loads(out.read_text(encoding="utf-8"))
    assert doc["method"]["config"]["recency"] == 0.0
    assert doc["entries"][0]["rank"] == 1


def test_eval_feedback_handles_empty_or_missing_explicit_file(tmp_path):
    default_missing = runner.invoke(app, ["eval", "feedback", "--index-dir", str(tmp_path / "idx")])
    assert default_missing.exit_code == 0
    assert "No feedback entries" in default_missing.stdout

    explicit_missing = runner.invoke(
        app, ["eval", "feedback", "--file", str(tmp_path / "nope.jsonl"), "--index-dir", str(tmp_path / "idx")]
    )
    assert explicit_missing.exit_code == 1
    assert "not found" in explicit_missing.stderr


def test_entry_naive_datetime_defaults_to_kst():
    naive = datetime(2026, 11, 28, 12, 0)
    entry = feedback.make_entry(
        source=None,
        title="t",
        stdin=lambda: "b",
        max_chars=100,
        match="CBRD-1",
        verdict="duplicate",
        at=naive,
    )
    assert entry.recorded_at.utcoffset() == timedelta(hours=9)
