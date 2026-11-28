import json
import sqlite3
from datetime import datetime, timedelta

import httpx
import pytest
from factories import FakeEmbedder, at, issue, raw_issue
from typer.testing import CliRunner

from cbrd_dup import cli, sweep
from cbrd_dup.cli import app
from cbrd_dup.embed import EmbedError
from cbrd_dup.find import InputError
from cbrd_dup.index import Index
from cbrd_dup.jira import KST, JiraClient

runner = CliRunner()

PAIR_FIELDS = {
    "pair_id",
    "query_key",
    "candidate_key",
    "query_created",
    "candidate_created",
    "query_summary",
    "candidate_summary",
    "rank",
    "url_query",
    "url_candidate",
    "signals",
}


@pytest.fixture
def embedder(monkeypatch):
    fake = FakeEmbedder()
    monkeypatch.setattr(cli, "make_embedder", lambda index, threads: fake)
    return fake


def build_index(path, issues, fake_embedder):
    index = Index(path)
    index.apply(issues, at(200), [], replace_all=True)
    index.embed_pending(fake_embedder)
    fake_embedder.calls.clear()
    return index


def use_jira(monkeypatch, handler):
    requests = []

    def record(request):
        requests.append(request)
        return handler(request)

    def client(cache_dir):
        return JiraClient(cache_dir, refresh=True, min_interval=0, transport=httpx.MockTransport(record))

    monkeypatch.setattr(cli, "jira_client", client)
    return requests


def run_sweep(index_dir, *args):
    return runner.invoke(app, ["sweep", *args, "--index-dir", str(index_dir)])


def table_names(db_path):
    with sqlite3.connect(db_path) as conn:
        return {row[0] for row in conn.execute("select name from sqlite_master where type = 'table'")}


def test_sweep_help_documents_options_and_checkpoint_semantics():
    result = runner.invoke(app, ["sweep", "--help"])
    assert result.exit_code == 0
    flags = ("--since", "--until", "-k", "--json", "--out", "--no-sync", "--dry-run", "--no-recency", "--index-dir")
    for flag in flags:
        assert flag in result.output


def test_first_run_without_since_exits_2_and_skips_search(tmp_path, embedder):
    index = build_index(tmp_path / "index", [issue("CBRD-1", at(0), "heap crash")], embedder)
    result = run_sweep(index.root, "--no-sync", "--json")
    assert result.exit_code == 2
    assert "no previous sweep checkpoint" in result.stderr
    assert result.stdout == ""
    assert embedder.calls == []


@pytest.mark.parametrize(
    "args",
    [
        ["--since", "not-a-timestamp"],
        ["--since", "2024-03-05T15:00:00+09:00", "--until", "2024-03-05T15:00:00+09:00"],
        ["--since", "2024-03-05T16:00:00+09:00", "--until", "2024-03-05T15:00:00+09:00"],
    ],
)
def test_invalid_timestamps_or_empty_window_exit_2_before_sync_or_embed(tmp_path, embedder, monkeypatch, args):
    index = build_index(tmp_path / "index", [issue("CBRD-1", at(0), "heap crash")], embedder)
    requests = use_jira(monkeypatch, lambda request: httpx.Response(200, json={"total": 0, "issues": []}))
    result = run_sweep(index.root, *args, "--json")
    assert result.exit_code == 2
    assert result.stdout == ""
    assert requests == []
    assert embedder.calls == []


def test_parse_timestamp_formats_default_naive_to_kst():
    assert sweep.parse_timestamp("2024-03-05") == datetime(2024, 3, 5, 0, 0, tzinfo=KST)
    assert sweep.parse_timestamp("2024-03-05 14:23") == datetime(2024, 3, 5, 14, 23, tzinfo=KST)
    assert sweep.parse_timestamp("2024-03-05T14:23:11+09:00") == datetime(2024, 3, 5, 14, 23, 11, tzinfo=KST)
    assert sweep.parse_timestamp("2024-03-05T05:23:11Z").utcoffset() == timedelta(0)
    with pytest.raises(InputError):
        sweep.parse_timestamp("   ")


def test_subsequent_run_uses_stored_checkpoint_automatically(tmp_path, embedder, monkeypatch):
    t_start = at(0)
    t_mid = at(100)
    t_end = at(200)
    use_jira(
        monkeypatch,
        lambda request: httpx.Response(
            200,
            json={
                "total": 2,
                "issues": [
                    raw_issue("CBRD-1", at(10), summary="heap vacuum crash"),
                    raw_issue("CBRD-2", at(150), summary="loaddb hangs"),
                ],
            },
        ),
    )

    index_dir = tmp_path / "index"
    r1 = run_sweep(index_dir, "--since", t_start.isoformat(), "--until", t_mid.isoformat(), "--json")
    assert r1.exit_code == 0, r1.stderr
    d1 = json.loads(r1.stdout)
    assert d1["checkpoint"] == {"previous": None, "next": t_mid.isoformat(), "advanced": True}
    assert d1["targets"]["keys"] == ["CBRD-1"]

    monkeypatch.setattr(cli, "now_clock", lambda: t_end)
    r2 = run_sweep(index_dir, "--json")
    assert r2.exit_code == 0, r2.stderr
    d2 = json.loads(r2.stdout)
    assert d2["window"] == {"start": t_mid.isoformat(), "end": t_end.isoformat()}
    assert d2["checkpoint"] == {"previous": t_mid.isoformat(), "next": t_end.isoformat(), "advanced": True}
    assert d2["targets"]["keys"] == ["CBRD-2"]


def test_window_boundaries_are_half_open_inclusive_start_exclusive_end(tmp_path, embedder):
    t_start = at(100)
    t_end = at(200)
    issues = [
        issue("CBRD-1", at(99), "before start"),
        issue("CBRD-2", at(100), "exact start"),
        issue("CBRD-3", at(199), "just before end"),
        issue("CBRD-4", at(200), "exact end"),
    ]
    index = build_index(tmp_path / "index", issues, embedder)
    result = run_sweep(
        index.root, "--since", t_start.isoformat(), "--until", t_end.isoformat(), "--no-sync", "--json"
    )
    assert result.exit_code == 0, result.stderr
    doc = json.loads(result.stdout)
    assert doc["targets"]["keys"] == ["CBRD-2", "CBRD-3"]


def test_same_minute_and_same_second_sibling_issues_find_each_other_excluding_self(tmp_path, embedder):
    # T0 is 14:23:11+09:00; +5s and +20s share the same minute, and CBRD-11/CBRD-12 share the exact second.
    issues = [
        issue("CBRD-1", at(-3600), "unrelated baseline topic"),
        issue("CBRD-10", at(5), "heap_update crash in vacuum", "ER_HEAP_UNKNOWN_OBJECT"),
        issue("CBRD-11", at(20), "heap_update crash during vacuum", "ER_HEAP_UNKNOWN_OBJECT"),
        issue("CBRD-12", at(20), "vacuum crash in heap_update", "ER_HEAP_UNKNOWN_OBJECT"),
    ]
    index = build_index(tmp_path / "index", issues, embedder)
    result = run_sweep(
        index.root, "--since", at(0).isoformat(), "--until", at(60).isoformat(), "--no-sync", "--json"
    )
    assert result.exit_code == 0, result.stderr
    doc = json.loads(result.stdout)
    pair_ids = {p["pair_id"] for p in doc["pairs"]}
    assert "CBRD-10:CBRD-11" in pair_ids
    assert "CBRD-10:CBRD-12" in pair_ids
    assert "CBRD-11:CBRD-12" in pair_ids
    for p in doc["pairs"]:
        assert p["query_key"] != p["candidate_key"]
        assert set(p) == PAIR_FIELDS


def test_undirected_pair_deduplication_within_and_across_runs(tmp_path, embedder, monkeypatch):
    issues = [
        issue("CBRD-10", at(10), "heap_update crash in vacuum", "ER_HEAP_UNKNOWN_OBJECT"),
        issue("CBRD-11", at(20), "heap_update crash in vacuum", "ER_HEAP_UNKNOWN_OBJECT"),
    ]
    index = build_index(tmp_path / "index", issues, embedder)
    use_jira(monkeypatch, lambda request: httpx.Response(200, json={"total": 0, "issues": []}))

    r1 = run_sweep(index.root, "--since", at(0).isoformat(), "--until", at(30).isoformat(), "--json")
    assert r1.exit_code == 0, r1.stderr
    d1 = json.loads(r1.stdout)
    assert len(d1["pairs"]) == 1
    p = d1["pairs"][0]
    assert p["pair_id"] == "CBRD-10:CBRD-11"
    assert p["query_key"] == "CBRD-10"
    assert p["candidate_key"] == "CBRD-11"
    assert p["query_created"] == at(10).isoformat()
    assert p["candidate_created"] == at(20).isoformat()
    assert d1["suppressed_reported"] == 0

    r2 = run_sweep(index.root, "--since", at(0).isoformat(), "--until", at(30).isoformat(), "--json")
    assert r2.exit_code == 0, r2.stderr
    d2 = json.loads(r2.stdout)
    assert d2["pairs"] == []
    assert d2["suppressed_reported"] == 1


def test_replay_determinism_on_same_snapshot_and_window(tmp_path, embedder):
    issues = [
        issue("CBRD-1", at(-100), "loaddb slow performance", "loaddb takes hours"),
        issue("CBRD-10", at(10), "heap_update crash", "ER_HEAP_UNKNOWN_OBJECT"),
        issue("CBRD-11", at(20), "vacuum heap_update crash", "ER_HEAP_UNKNOWN_OBJECT"),
        issue("CBRD-12", at(25), "loaddb performance regression", "loaddb takes hours"),
    ]
    index = build_index(tmp_path / "index", issues, embedder)
    args = ["--since", at(0).isoformat(), "--until", at(60).isoformat(), "--no-sync", "--dry-run", "--json"]
    d1 = json.loads(run_sweep(index.root, *args).stdout)
    d2 = json.loads(run_sweep(index.root, *args).stdout)
    assert d1["targets"] == d2["targets"]
    assert d1["pairs"] == d2["pairs"]


def test_failed_and_incomplete_sync_searches_existing_index_exits_2_and_does_not_advance_checkpoint(
    tmp_path, embedder, monkeypatch
):
    issues = [
        issue("CBRD-1", at(0), "heap_update crash"),
        issue("CBRD-2", at(10), "heap_update crash again"),
    ]
    index = build_index(tmp_path / "index", issues, embedder)

    # HTTP 403 sync failure
    use_jira(monkeypatch, lambda request: httpx.Response(403, json={}))
    r_fail = run_sweep(index.root, "--since", at(5).isoformat(), "--until", at(20).isoformat(), "--json")
    assert r_fail.exit_code == 2
    d_fail = json.loads(r_fail.stdout)
    assert d_fail["complete"] is False
    assert "sync failed" in d_fail["errors"][0]
    assert d_fail["checkpoint"] == {"previous": None, "next": None, "advanced": False}
    assert len(d_fail["pairs"]) == 1
    assert sweep.get_checkpoint(index) is None
    assert sweep.get_reported_pairs(index) == set()

    # Incomplete sync (comment count mismatch)
    page = {"total": 1, "issues": [raw_issue("CBRD-3", at(15), summary="heap_update crash 3", total=4)]}
    use_jira(monkeypatch, lambda request: httpx.Response(200, json=page))
    r_inc = run_sweep(index.root, "--since", at(5).isoformat(), "--until", at(20).isoformat(), "--json")
    assert r_inc.exit_code == 2
    d_inc = json.loads(r_inc.stdout)
    assert d_inc["complete"] is False
    assert d_inc["checkpoint"]["advanced"] is False
    assert sweep.get_checkpoint(index) is None
    assert sweep.get_reported_pairs(index) == set()


def test_no_sync_and_dry_run_never_advance_checkpoint_and_dry_run_leaves_db_untouched(
    tmp_path, embedder, monkeypatch
):
    issues = [
        issue("CBRD-1", at(0), "heap_update crash"),
        issue("CBRD-2", at(10), "heap_update crash again"),
    ]
    index = build_index(tmp_path / "index", issues, embedder)

    requests = use_jira(monkeypatch, lambda request: httpx.Response(200, json={"total": 0, "issues": []}))

    # --dry-run with sync OK must not create sweep tables or touch checkpoint
    r_dry = run_sweep(index.root, "--since", at(5).isoformat(), "--until", at(20).isoformat(), "--dry-run", "--json")
    assert r_dry.exit_code == 0, r_dry.stderr
    d_dry = json.loads(r_dry.stdout)
    assert d_dry["dry_run"] is True
    assert d_dry["checkpoint"] == {"previous": None, "next": None, "advanced": False}
    assert len(d_dry["pairs"]) == 1
    assert len(requests) == 1
    tables = table_names(index.path)
    assert "sweep_reported" not in tables
    assert "sweep_retry" not in tables
    assert sweep.get_checkpoint(index) is None

    # --no-sync must not call JIRA and must not advance checkpoint
    r_nosync = run_sweep(index.root, "--since", at(5).isoformat(), "--until", at(20).isoformat(), "--no-sync", "--json")
    assert r_nosync.exit_code == 0, r_nosync.stderr
    d_nosync = json.loads(r_nosync.stdout)
    assert d_nosync["checkpoint"] == {"previous": None, "next": None, "advanced": False}
    assert len(requests) == 1  # no new JIRA call
    assert sweep.get_checkpoint(index) is None


def test_over_100_target_issues_processed_without_truncation_and_single_model_load(tmp_path, monkeypatch):
    fake = FakeEmbedder()
    embedder_loads = 0

    def tracked_make_embedder(index, threads):
        nonlocal embedder_loads
        embedder_loads += 1
        return fake

    monkeypatch.setattr(cli, "make_embedder", tracked_make_embedder)

    arrays_calls = 0
    orig_arrays = Index.arrays

    def tracked_arrays(self):
        nonlocal arrays_calls
        arrays_calls += 1
        return orig_arrays(self)

    monkeypatch.setattr(Index, "arrays", tracked_arrays)

    issues = [issue("CBRD-1", at(-100), "baseline heap_update topic")]
    issues.extend(issue(f"CBRD-{10 + n}", at(n), f"issue {n} heap_update crash") for n in range(105))
    index = build_index(tmp_path / "index", issues, fake)
    embedder_loads = 0
    arrays_calls = 0

    result = run_sweep(
        index.root, "--since", at(0).isoformat(), "--until", at(200).isoformat(), "--no-sync", "--json"
    )
    assert result.exit_code == 0, result.stderr
    doc = json.loads(result.stdout)
    assert doc["targets"]["count"] == 105
    assert len(doc["targets"]["keys"]) == 105
    assert embedder_loads == 1
    assert arrays_calls == 1


def test_retry_queue_persists_failed_target_and_retries_on_next_run(tmp_path, monkeypatch):
    class FlakyEmbedder(FakeEmbedder):
        def __init__(self, fail_substring: str | None):
            super().__init__()
            self.fail_substring = fail_substring

        def embed(self, texts):
            if self.fail_substring and any(self.fail_substring in t for t in texts):
                raise EmbedError("transient failure on target")
            return super().embed(texts)

    issues = [
        issue("CBRD-1", at(0), "heap_update crash"),
        issue("CBRD-2", at(10), "heap_update crash again"),
        issue("CBRD-3", at(20), "special broken target text"),
        issue("CBRD-4", at(50), "another heap_update issue"),
    ]
    setup_embedder = FakeEmbedder()
    index = build_index(tmp_path / "index", issues, setup_embedder)

    use_jira(monkeypatch, lambda request: httpx.Response(200, json={"total": 0, "issues": []}))

    # Run 1: CBRD-3 fails during ranking; CBRD-2 succeeds.
    monkeypatch.setattr(cli, "make_embedder", lambda idx, threads: FlakyEmbedder("special broken target"))
    r1 = run_sweep(index.root, "--since", at(5).isoformat(), "--until", at(30).isoformat(), "--json")
    assert r1.exit_code == 2
    d1 = json.loads(r1.stdout)
    assert d1["complete"] is False
    assert d1["retry_queued"] == ["CBRD-3"]
    assert d1["checkpoint"]["advanced"] is False
    assert sweep.get_checkpoint(index) is None
    assert sweep.get_retry_keys(index) == ["CBRD-3"]
    assert "CBRD-1:CBRD-2" in sweep.get_reported_pairs(index)

    # Run 2: fixed embedder, window moved past CBRD-3 [40, 60); CBRD-3 is still retried and cleared.
    monkeypatch.setattr(cli, "make_embedder", lambda idx, threads: FakeEmbedder())
    r2 = run_sweep(index.root, "--since", at(40).isoformat(), "--until", at(60).isoformat(), "--json")
    assert r2.exit_code == 0, r2.stderr
    d2 = json.loads(r2.stdout)
    assert d2["complete"] is True
    assert d2["targets"]["retried_keys"] == ["CBRD-3"]
    assert d2["targets"]["keys"] == ["CBRD-3", "CBRD-4"]
    assert d2["retry_queued"] == []
    assert d2["checkpoint"] == {"previous": None, "next": at(60).isoformat(), "advanced": True}
    assert sweep.get_retry_keys(index) == []
    assert sweep.get_checkpoint(index) == at(60)


def test_no_recency_sets_zero_recency_weight(tmp_path, embedder):
    issues = [
        issue("CBRD-1", at(0), "heap_update crash"),
        issue("CBRD-2", at(10), "heap_update crash"),
    ]
    index = build_index(tmp_path / "index", issues, embedder)
    result = run_sweep(
        index.root,
        "--since",
        at(5).isoformat(),
        "--until",
        at(20).isoformat(),
        "--no-sync",
        "--no-recency",
        "--json",
    )
    assert result.exit_code == 0, result.stderr
    doc = json.loads(result.stdout)
    assert doc["method"]["config"]["recency"] == 0.0


def test_out_writes_atomic_json_and_text_reports_and_reports_before_checkpoint(tmp_path, embedder, monkeypatch):
    issues = [
        issue("CBRD-1", at(0), "heap_update crash"),
        issue("CBRD-2", at(10), "heap_update crash again"),
    ]
    index = build_index(tmp_path / "index", issues, embedder)
    use_jira(monkeypatch, lambda request: httpx.Response(200, json={"total": 0, "issues": []}))

    json_out = tmp_path / "reports" / "sweep.json"
    r_json = run_sweep(
        index.root,
        "--since",
        at(5).isoformat(),
        "--until",
        at(20).isoformat(),
        "--dry-run",
        "--json",
        "--out",
        str(json_out),
    )
    assert r_json.exit_code == 0, r_json.stderr
    assert json_out.read_text(encoding="utf-8") == r_json.stdout
    assert not json_out.with_name(json_out.name + ".tmp").exists()

    text_out = tmp_path / "reports" / "sweep.txt"
    r_text = run_sweep(
        index.root,
        "--since",
        at(5).isoformat(),
        "--until",
        at(20).isoformat(),
        "--dry-run",
        "--out",
        str(text_out),
    )
    assert r_text.exit_code == 0, r_text.stderr
    assert text_out.read_text(encoding="utf-8") == r_text.stdout
    assert "Sweep [" in r_text.stdout
    assert "[CBRD-1:CBRD-2]" in r_text.stdout
    assert not text_out.with_name(text_out.name + ".tmp").exists()


def test_out_write_failure_does_not_advance_checkpoint(tmp_path, embedder, monkeypatch):
    issues = [
        issue("CBRD-1", at(0), "heap_update crash"),
        issue("CBRD-2", at(10), "heap_update crash again"),
    ]
    index = build_index(tmp_path / "index", issues, embedder)
    use_jira(monkeypatch, lambda request: httpx.Response(200, json={"total": 0, "issues": []}))

    def fail_write(path, text):
        raise OSError("disk full")

    monkeypatch.setattr(cli, "write_text_atomic", fail_write)
    r = run_sweep(
        index.root,
        "--since",
        at(5).isoformat(),
        "--until",
        at(20).isoformat(),
        "--json",
        "--out",
        str(tmp_path / "fail.json"),
    )
    assert r.exit_code != 0
    assert sweep.get_checkpoint(index) is None
    assert sweep.get_reported_pairs(index) == set()
