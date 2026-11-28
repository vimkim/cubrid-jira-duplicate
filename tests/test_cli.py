import json
import sqlite3

import httpx
import pytest
from factories import FakeEmbedder, at, comment, issue, pair, raw_issue
from typer.testing import CliRunner

from cbrd_dup import cli
from cbrd_dup.cli import app
from cbrd_dup.embed import EmbedError, FastEmbedder
from cbrd_dup.index import Index
from cbrd_dup.jira import JiraClient, cache_key, search_url
from cbrd_dup.measure import gold
from cbrd_dup.store import DataDir, write_jsonl

runner = CliRunner()


def seed_cache(cache, jql, fields, params, issues):
    url = search_url(jql, fields, 1000, 0, **params)
    cache.mkdir(parents=True, exist_ok=True)
    record = {"url": url, "fetched_at": "x", "status": 200, "response": {"total": len(issues), "issues": issues}}
    (cache / f"{cache_key(url)}.json").write_text(json.dumps(record), encoding="utf-8")


def test_help_lists_measure():
    result = runner.invoke(app, ["--help"])
    assert result.exit_code == 0
    assert "measure" in result.output


@pytest.mark.parametrize("name", ["corpus", "gold", "gold-v2", "probe", "baseline", "gold-stats", "volume"])
def test_every_measure_command_takes_data_dir(name):
    result = runner.invoke(app, ["measure", name, "--help"])
    assert result.exit_code == 0
    assert "--data-dir" in result.output


def test_gold_stats_runs_offline_on_fixture_pairs(gold_pairs, tmp_path):
    write_jsonl(DataDir(tmp_path).gold, gold_pairs)
    result = runner.invoke(app, ["measure", "gold-stats", "--data-dir", str(tmp_path)])
    assert result.exit_code == 0, result.output
    assert "# Gold pair statistics (4 pairs, 3 with a visible candidate)" in result.output
    assert "## Summary language" in result.output


@pytest.mark.parametrize("command", ["gold-stats", "baseline"])
def test_commands_that_need_gold_pairs_say_what_to_run(command, tmp_path):
    result = runner.invoke(app, ["measure", command, "--data-dir", str(tmp_path)])
    assert result.exit_code == 1
    assert "cubrid-jira-dup measure gold" in result.output
    assert not (tmp_path / "raw").exists()


def test_volume_rejects_a_malformed_reference_time(tmp_path):
    result = runner.invoke(app, ["measure", "volume", "--now", "yesterday", "--data-dir", str(tmp_path)])
    assert result.exit_code == 2
    assert not (tmp_path / "raw").exists()


def test_gold_runs_from_the_cache_with_zero_network_requests(gold_issues, tmp_path):
    cache = DataDir(tmp_path).raw
    seed_cache(cache, gold.DUP_JQL, gold.DUP_FIELDS, {}, gold_issues["duplicates"])
    keys = "CBRD-90, CBRD-95, CBRD-150, CBRD-9999"
    seed_cache(
        cache,
        f"key in ({keys}) ORDER BY key ASC",
        gold.CAND_FIELDS,
        {"validateQuery": "false"},
        gold_issues["candidates"],
    )
    result = runner.invoke(app, ["measure", "gold", "--data-dir", str(tmp_path)])
    assert result.exit_code == 0, result.output
    assert "- requests: network 0, cache 2" in result.output
    assert (tmp_path / "gold-pairs.jsonl").read_text(encoding="utf-8").count("\n") == 4


def test_gold_v2_runs_from_the_cache_with_zero_network_requests(gold_issues, tmp_path):
    cache = DataDir(tmp_path).raw
    dups = gold_issues["duplicates"]
    all_issues = [
        *dups,
        *[
            {
                "key": c["key"],
                "fields": c["fields"] | {"status": {"name": "Open"}, "issuelinks": []},
            }
            for c in gold_issues["candidates"]
        ],
        {
            "key": "CBRD-500",
            "fields": {
                "summary": "open orig",
                "created": "2024-07-01T10:00:00.000+0900",
                "issuetype": {"name": "Bug"},
                "status": {"name": "Open"},
                "resolution": None,
                "issuelinks": [
                    {
                        "type": {"name": "Duplicate", "inward": "is duplicated by", "outward": "duplicates"},
                        "inwardIssue": {"key": "CBRD-501"},
                    }
                ],
            },
        },
        {
            "key": "CBRD-501",
            "fields": {
                "summary": "open dup",
                "created": "2024-07-05T10:00:00.000+0900",
                "issuetype": {"name": "Bug"},
                "status": {"name": "Open"},
                "resolution": None,
                "issuelinks": [
                    {
                        "type": {"name": "Duplicate", "inward": "is duplicated by", "outward": "duplicates"},
                        "outwardIssue": {"key": "CBRD-500"},
                    }
                ],
            },
        },
    ]
    seed_cache(cache, gold.DUP_JQL, gold.DUP_FIELDS, {}, dups)
    seed_cache(cache, gold.ALL_LINKS_JQL, gold.LINK_SCAN_FIELDS, {}, all_issues)
    seed_cache(cache, "key in (CBRD-9999) ORDER BY key ASC", gold.CAND_FIELDS, {"validateQuery": "false"}, [])
    result = runner.invoke(app, ["measure", "gold-v2", "--data-dir", str(tmp_path)])
    assert result.exit_code == 0, result.output
    assert "- requests: network 0, cache 3" in result.output
    assert "- total v2 pairs: 5;" in result.output
    assert (tmp_path / "gold-pairs-v2.jsonl").read_text(encoding="utf-8").count("\n") == 5
    assert not (tmp_path / "gold-pairs.jsonl").exists()


@pytest.mark.parametrize("args", [["sync"], ["eval", "candidates"], ["candidate-find"]])
def test_sync_and_eval_candidates_document_the_index_dir(args):
    result = runner.invoke(app, [*args, "--help"])
    assert result.exit_code == 0
    assert "--index-dir" in result.output


@pytest.fixture
def embedder(monkeypatch):
    fake = FakeEmbedder()
    monkeypatch.setattr(cli, "make_embedder", lambda index, threads: fake)
    return fake


def build_index(path, issues, embedder):
    index = Index(path)
    index.apply(issues, at(200), [], replace_all=True)
    index.embed_pending(embedder)
    embedder.calls.clear()
    return index


@pytest.mark.parametrize(("method", "found"), [("bm25", ["CBRD-1"]), ("hybrid", ["CBRD-1", "CBRD-2"])])
def test_eval_candidates_runs_offline_from_an_index_and_writes_json(tmp_path, embedder, method, found):
    issues = [
        issue("CBRD-1", at(0), "heap vacuum crash", "", [comment("1", "zebra", at(5))]),
        issue("CBRD-2", at(1), "apples", ""),
        issue("CBRD-9", at(100), "heap vacuum crash again", "see CBRD-1"),
    ]
    index = build_index(tmp_path / "index", issues, embedder)
    write_jsonl(DataDir(tmp_path / "data").gold, [pair("CBRD-9", "CBRD-1", "2024-03-05T14:24:51.000+0900")])
    out = tmp_path / "eval.json"
    args = ["eval", "candidates", "--index-dir", str(index.root), "--data-dir", str(tmp_path / "data")]
    result = runner.invoke(app, [*args, "--method", method, "--out", str(out)])
    assert result.exit_code == 0, result.output
    assert "## Test split (the gate)" in result.output
    assert "Query mask: identifiers" in result.output
    document = json.loads(out.read_text(encoding="utf-8"))
    assert document["queries"]["CBRD-9"]["ranked"] == found
    assert document["method"] == method
    assert document["split"]["seed"] == 27978


def test_eval_candidates_errors_prints_missed_pairs_table(tmp_path, embedder):
    issues = [
        issue("CBRD-1", at(0), "apples only", ""),
        *[issue(f"CBRD-{n}", at(n), "heap vacuum crash", "") for n in range(2, 14)],
        issue("CBRD-20", at(100), "heap vacuum crash query", "heap vacuum crash"),
    ]
    index = build_index(tmp_path / "index", issues, embedder)
    write_jsonl(DataDir(tmp_path / "data").gold, [pair("CBRD-20", "CBRD-1", "2024-03-05T14:24:51.000+0900")])
    result = runner.invoke(
        app,
        [
            "eval",
            "candidates",
            "--index-dir",
            str(index.root),
            "--data-dir",
            str(tmp_path / "data"),
            "--method",
            "hybrid",
            "--errors",
        ],
    )
    assert result.exit_code == 0, result.output
    assert "## Missed pairs (rank > 10)" in result.output
    assert "| dev | CBRD-20 | CBRD-1 | 13 | duplicate_link |" in result.output
    assert "### Error summary" in result.output


def test_eval_candidates_refuses_an_index_without_vectors(tmp_path, embedder):
    Index(tmp_path / "index").apply([issue("CBRD-1", at(0), "x")], at(200), [], replace_all=True)
    write_jsonl(DataDir(tmp_path).gold, [])
    args = ["eval", "candidates", "--index-dir", str(tmp_path / "index"), "--data-dir", str(tmp_path)]
    result = runner.invoke(app, args)
    assert result.exit_code == 1
    assert "run `cubrid-jira-dup sync`" in result.output


def test_eval_candidates_without_an_index_says_to_sync(tmp_path):
    write_jsonl(DataDir(tmp_path).gold, [])
    result = runner.invoke(
        app, ["eval", "candidates", "--index-dir", str(tmp_path / "none"), "--data-dir", str(tmp_path)]
    )
    assert result.exit_code == 1
    assert "cubrid-jira-dup sync" in result.output


def test_eval_candidates_rejects_an_unknown_method(tmp_path):
    result = runner.invoke(app, ["eval", "candidates", "--method", "nope", "--index-dir", str(tmp_path)])
    assert result.exit_code == 2


ISSUES = [
    issue(
        "CBRD-1",
        at(0),
        "heap_update crash in vacuum",
        "ER_HEAP_UNKNOWN_OBJECT in heap_file.c",
        [comment("1", "heap_update again", at(5))],
        fix_versions=["11.5"],
        parent_key="CBRD-100",
        components=["Engine", "Storage"],
    ),
    issue("CBRD-2", at(10), "loaddb is slow", "loaddb takes an hour"),
    issue("CBRD-3", at(20), "vacuum heap crash", "core dump in heap_update with -1114"),
    issue("CBRD-4", at(30), "csql help typo", "typo in csql --help"),
]
CANDIDATE_FIELDS = {
    "rank",
    "key",
    "url",
    "summary",
    "issuetype",
    "status",
    "resolution",
    "fix_versions",
    "parent_key",
    "components",
    "created",
    "signals",
}
SIGNALS = {"lexical_rank", "semantic_rank", "title_rank", "title_semantic_rank", "stack_rank", "created_days_before"}
SIGNALS |= {"shared_identifiers", "shared_error_codes"}


@pytest.fixture
def index(tmp_path, embedder):
    return build_index(tmp_path / "index", ISSUES, embedder)


def find(index, *args, input=None):
    return runner.invoke(app, ["candidate-find", *args, "--index-dir", str(index.root)], input=input)


def test_a_draft_file_gives_one_json_document_on_stdout(index, tmp_path):
    draft = tmp_path / "draft.md"
    draft.write_text("intro line\n# Crash in heap_update during vacuum\n\nER_HEAP_UNKNOWN_OBJECT, -1114, HEAP_UPDATE\n")
    result = find(index, str(draft), "--no-sync", "--json", "-k", "3")
    assert result.exit_code == 0, result.stderr
    document = json.loads(result.stdout)
    assert document["schema"] == "cubrid-jira-dup/candidates/1"
    query = document["query"]
    assert (query["source"], query["key"], query["title"]) == ("draft", None, "Crash in heap_update during vacuum")
    assert (query["time"], query["time_reference"]) == (document["started_at"], "now")
    assert (document["k"], document["complete"], document["errors"]) == (3, True, [])
    assert document["index"]["issues"] == 4
    assert set(document["timings_ms"]) == {"sync", "load", "model_load", "embed", "search", "total"}
    assert document["method"]["name"] == "hybrid"
    assert document["method"]["config"]["weights"] == {"L": 2, "D": 1, "T": 1, "TD": 1, "S": 4}
    candidates = document["candidates"]
    assert [c["rank"] for c in candidates] == [1, 2, 3]
    assert {c["key"] for c in candidates[:2]} == {"CBRD-1", "CBRD-3"}
    assert all(set(c) == CANDIDATE_FIELDS and set(c["signals"]) == SIGNALS for c in candidates)
    first = next(c for c in candidates if c["key"] == "CBRD-1")
    assert first["url"] == "https://jira.cubrid.org/browse/CBRD-1"
    assert first["fix_versions"] == ["11.5"]
    assert first["parent_key"] == "CBRD-100"
    assert first["components"] == ["Engine", "Storage"]
    assert isinstance(first["signals"]["title_semantic_rank"], int)
    assert first["signals"]["shared_identifiers"] == ["heap_update", "ER_HEAP_UNKNOWN_OBJECT"]
    assert first["signals"]["shared_error_codes"] == ["ER_HEAP_UNKNOWN_OBJECT"]
    assert first["signals"]["stack_rank"] is None
    assert first["signals"]["created_days_before"] > 900


def test_a_title_with_the_body_on_stdin(index):
    result = find(index, "--title", "loaddb is slow", "--no-sync", "--json", input="it takes an hour")
    assert result.exit_code == 0, result.stderr
    document = json.loads(result.stdout)
    assert document["query"]["source"] == "title"
    assert document["candidates"][0]["key"] == "CBRD-2"


def test_an_issue_key_in_any_case_searches_with_its_text_and_excludes_itself(index):
    result = find(index, "cbrd-3", "--no-sync", "--json")
    assert result.exit_code == 0, result.stderr
    document = json.loads(result.stdout)
    query = document["query"]
    assert (query["source"], query["key"], query["title"]) == ("key", "CBRD-3", "vacuum heap crash")
    keys = [c["key"] for c in document["candidates"]]
    assert "CBRD-3" not in keys
    assert keys[0] == "CBRD-1"


def test_an_issue_key_counts_recency_from_when_it_was_filed_in_both_directions(tmp_path, embedder):
    day = 86400
    issues = [
        issue("CBRD-1", at(0), "replication lag"),
        issue("CBRD-2", at(730 * day), "replication lag"),
        issue("CBRD-3", at(-3 * day), "replication lag"),
    ]
    index = build_index(tmp_path / "index", issues, embedder)
    result = find(index, "CBRD-1", "--no-sync", "--json")
    assert result.exit_code == 0, result.stderr
    document = json.loads(result.stdout)
    assert (document["query"]["time"], document["query"]["time_reference"]) == (at(0).isoformat(), "issue created")
    candidates = document["candidates"]
    assert [c["key"] for c in candidates] == ["CBRD-3", "CBRD-2"]
    assert [c["signals"]["created_days_before"] for c in candidates] == [3.0, -730.0]
    assert "730.0 days after" in find(index, "CBRD-1", "--no-sync").stdout


def test_an_issue_filed_minutes_after_the_key_is_after_it_and_never_negative_zero(tmp_path, embedder):
    issues = [
        issue("CBRD-1", at(0), "replication lag"),
        issue("CBRD-2", at(60), "replication lag"),
        issue("CBRD-3", at(-60), "replication lag"),
    ]
    index = build_index(tmp_path / "index", issues, embedder)
    raw = find(index, "CBRD-1", "--no-sync", "--json").stdout
    candidates = json.loads(raw)["candidates"]
    assert sorted(c["key"] for c in candidates) == ["CBRD-2", "CBRD-3"]
    assert [c["signals"]["created_days_before"] for c in candidates] == [0.0, 0.0]
    assert "-0.0" not in raw
    text = find(index, "CBRD-1", "--no-sync").stdout.splitlines()
    after = next(line for line in text if "browse/CBRD-2" in line)
    before = next(line for line in text if "browse/CBRD-3" in line)
    assert "(0.0 days after)" in after
    assert "(0.0 days before)" in before


def test_text_output_lists_the_keys_in_rank_order(index):
    as_json = json.loads(find(index, "CBRD-3", "--no-sync", "--json").stdout)
    result = find(index, "CBRD-3", "--no-sync")
    assert result.exit_code == 0
    listed = [line.split()[1] for line in result.stdout.splitlines() if line[:1].isdigit()]
    assert listed == [c["key"] for c in as_json["candidates"]]
    assert "https://jira.cubrid.org/browse/CBRD-1" in result.stdout
    assert "   fix: 11.5; parent: CBRD-100; components: Engine, Storage" in result.stdout
    assert "signals: lexical" in result.stdout
    assert "title_semantic" in result.stdout


@pytest.mark.parametrize(
    ("args", "message"),
    [
        ([], "exactly one input"),
        (["CBRD-1", "--title", "t"], "exactly one input"),
        (["--title", "   "], "title is empty"),
        (["CBRD-404"], "not in the index"),
        (["no-such-draft.md"], "neither an issue key"),
        (["CUBRIDQA-1693"], "CUBRIDQA-1693 belongs to project CUBRIDQA"),
        (["cubridqa-1693"], "project = CUBRIDQA AND text ~"),
        (["https://jira.cubrid.org/browse/CUBRIDQA-1693"], "CUBRIDQA-1693 belongs to project CUBRIDQA"),
        (
            ["http://jira.cubrid.org/browse/cubridqa-1693?focusedCommentId=1#comment-1"],
            "project = CUBRIDQA AND text ~",
        ),
        (["CBRD-1", "-k", "0"], "-k"),
        (["CBRD-1", "-k", "51"], "-k"),
    ],
)
def test_bad_input_exits_2_with_a_message_and_no_search(index, embedder, args, message):
    result = find(index, *args, "--no-sync", "--json", input="")
    assert result.exit_code == 2
    assert message in result.stderr
    assert result.stdout == ""
    assert embedder.calls == []


def test_a_file_named_like_another_project_key_is_read_as_a_draft(index, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "CUBRIDQA-1693").write_text("# heap page latch\n\nbody", encoding="utf-8")
    result = find(index, "CUBRIDQA-1693", "--no-sync", "--json")
    assert result.exit_code == 0, result.stderr
    assert json.loads(result.stdout)["query"]["source"] == "draft"


def test_a_body_on_stdin_over_200000_characters_is_refused_before_any_search(index, embedder):
    result = find(index, "--title", "big", "--no-sync", "--json", input="a" * 200_001)
    assert result.exit_code == 2
    assert "200,001 characters" in result.stderr
    assert (result.stdout, embedder.calls) == ("", [])


def test_max_chars_bounds_a_draft_file(index, embedder, tmp_path):
    draft = tmp_path / "draft.md"
    draft.write_text("# loaddb is slow\n\nit takes an hour\n")
    size = len(draft.read_text())
    assert find(index, str(draft), "--no-sync", "--max-chars", str(size)).exit_code == 0
    embedder.calls.clear()
    refused = find(index, str(draft), "--no-sync", "--max-chars", str(size - 1))
    assert refused.exit_code == 2
    assert "--max-chars" in refused.stderr
    assert embedder.calls == []


@pytest.mark.parametrize("via", ["draft file", "stdin"])
def test_input_that_is_not_utf8_exits_2_before_any_search(index, embedder, tmp_path, via):
    broken = b"# loaddb is slow \xff\n\nit takes an hour\n"
    if via == "draft file":
        draft = tmp_path / "draft.md"
        draft.write_bytes(broken)
        result = find(index, str(draft), "--no-sync", "--json")
    else:
        result = find(index, "--title", "loaddb is slow", "--no-sync", "--json", input=broken)
    assert result.exit_code == 2
    assert "UTF-8" in result.stderr
    assert result.stdout == ""
    assert embedder.calls == []


def test_a_draft_without_a_title_line_is_refused(index, tmp_path):
    draft = tmp_path / "draft.md"
    draft.write_text("no heading here\n")
    result = find(index, str(draft), "--no-sync")
    assert result.exit_code == 2
    assert "no `# ` title line" in result.stderr


def test_no_index_and_no_sync_exits_2(tmp_path, embedder):
    result = runner.invoke(app, ["candidate-find", "CBRD-1", "--no-sync", "--index-dir", str(tmp_path / "none")])
    assert result.exit_code == 2
    assert "cubrid-jira-dup sync" in result.stderr


def use_jira(monkeypatch, handler):
    requests = []

    def record(request):
        requests.append(request)
        return handler(request)

    def client(cache_dir):
        return JiraClient(cache_dir, refresh=True, min_interval=0, transport=httpx.MockTransport(record))

    monkeypatch.setattr(cli, "jira_client", client)
    return requests


def test_a_sync_runs_first_and_a_complete_search_exits_0(index, monkeypatch):
    page = {"total": 1, "issues": [raw_issue("CBRD-5", at(40), summary="loaddb hangs")]}
    requests = use_jira(monkeypatch, lambda request: httpx.Response(200, json=page))
    result = find(index, "--title", "loaddb", "--json", input="")
    assert result.exit_code == 0, result.stderr
    document = json.loads(result.stdout)
    assert document["complete"]
    assert document["index"]["issues"] == 5
    assert "CBRD-5" in [c["key"] for c in document["candidates"]]
    assert "updated >=" in requests[0].url.params["jql"]


def test_a_failed_sync_searches_the_existing_index_and_exits_2(index, monkeypatch):
    use_jira(monkeypatch, lambda request: httpx.Response(403, json={}))
    result = find(index, "CBRD-3", "--json")
    assert result.exit_code == 2
    document = json.loads(result.stdout)
    assert not document["complete"]
    assert "sync failed" in document["errors"][0]
    assert document["candidates"][0]["key"] == "CBRD-1"
    assert document["index"]["last_sync_attempt"] is not None
    assert document["index"]["synced_at"] == at(200).isoformat()
    assert "sync failed" in result.stderr


def test_an_incomplete_sync_reports_the_last_complete_start_apart_from_the_attempt(index, monkeypatch):
    page = {"total": 1, "issues": [raw_issue("CBRD-5", at(40), summary="loaddb hangs", total=3)]}
    use_jira(monkeypatch, lambda request: httpx.Response(200, json=page))
    result = find(index, "CBRD-3", "--json")
    assert result.exit_code == 2
    document = json.loads(result.stdout)["index"]
    assert document["complete"] is False
    assert document["synced_at"] == at(200).isoformat()
    assert document["last_sync_attempt"] > document["synced_at"]


def test_a_reply_that_is_not_json_searches_the_existing_index_and_exits_2(index, monkeypatch):
    use_jira(monkeypatch, lambda request: httpx.Response(200, text="<html>maintenance</html>"))
    result = find(index, "CBRD-3", "--json")
    assert result.exit_code == 2
    document = json.loads(result.stdout)
    assert document["complete"] is False
    assert "sync failed" in document["errors"][0]
    assert document["candidates"][0]["key"] == "CBRD-1"
    assert document["index"]["last_sync_attempt"] is not None
    assert "sync failed" in result.stderr


def test_the_first_run_builds_the_index_and_embeds_it(tmp_path, embedder, monkeypatch):
    page = {"total": 2, "issues": [raw_issue("CBRD-1", at(0), summary="heap"), raw_issue("CBRD-2", at(1))]}
    use_jira(monkeypatch, lambda request: httpx.Response(200, json=page))
    result = runner.invoke(app, ["candidate-find", "--title", "heap", "--index-dir", str(tmp_path / "new")], input="")
    assert result.exit_code == 0, result.stderr
    assert "first run" in result.stderr
    assert "embedded 4/4" in result.stderr
    assert Index(tmp_path / "new").pending() == 0


MANY = [issue(f"CBRD-{n}", at(n), f"issue {n}") for n in range(10, 30)]


@pytest.mark.parametrize(
    ("issues", "args", "threads", "embedded"),
    [
        (ISSUES, [], [4], [9, 2]),
        (ISSUES + MANY, [], [4, 40], [49, 2]),
        (ISSUES + MANY, ["--threads", "12"], [4, 12], [49, 2]),
        (ISSUES + MANY, ["--threads", "2"], [2, 2], [49, 2]),
    ],
)
def test_many_new_texts_use_the_bulk_threads_and_the_query_at_most_four(
    tmp_path, monkeypatch, issues, args, threads, embedded
):
    monkeypatch.setattr(cli, "default_threads", lambda: 40)
    fake = FakeEmbedder()
    asked = []
    monkeypatch.setattr(cli, "FastEmbedder", lambda models, threads: asked.append(threads) or fake)
    index = Index(tmp_path / "index")
    index.apply(issues, at(200), [], replace_all=True)
    result = runner.invoke(app, ["candidate-find", "CBRD-3", "--no-sync", "--index-dir", str(index.root), *args])
    assert result.exit_code == 0, result.stderr
    assert [len(call) for call in fake.calls] == embedded
    assert asked == threads


class BrokenEmbedder:
    model_id = FakeEmbedder.model_id

    def embed(self, texts):
        raise EmbedError("model download failed")


@pytest.mark.parametrize("pending", [True, False])
@pytest.mark.parametrize("args", [["--json"], []])
def test_an_embedding_failure_exits_2_with_a_message_and_writes_no_output(tmp_path, monkeypatch, pending, args):
    index = Index(tmp_path / "index")
    index.apply(ISSUES, at(200), [], replace_all=True)
    if not pending:
        index.embed_pending(FakeEmbedder())
    monkeypatch.setattr(cli, "make_embedder", lambda index, threads: BrokenEmbedder())
    result = find(index, "--title", "loaddb is slow", "--no-sync", *args, input="it takes an hour")
    assert result.exit_code == 2
    assert "model download failed" in result.stderr
    assert result.stdout == ""


@pytest.mark.parametrize("breaks", ["loading the model", "running it"])
def test_the_real_embedder_reports_any_failure_as_an_embed_error(tmp_path, monkeypatch, breaks):
    embedder = FastEmbedder(tmp_path / "models", threads=1)

    class Dead:
        def embed(self, texts, batch_size):
            raise RuntimeError("onnx session died")

    def load():
        raise OSError("cannot download the model")

    if breaks == "loading the model":
        monkeypatch.setattr(embedder, "_load", load)
    else:
        embedder._model = Dead()
    with pytest.raises(EmbedError, match=r"download|died"):
        embedder.embed(["query: heap"])
    assert embedder.embed([]).shape[0] == 0


def test_find_help_says_the_query_uses_at_most_four_threads():
    result = runner.invoke(app, ["candidate-find", "--help"])
    assert "at most 4" in " ".join(result.output.split())


def test_app_help_has_no_poc_branding():
    result = runner.invoke(app, ["--help"])
    assert result.exit_code == 0
    assert "PoC" not in result.output


def test_sync_and_candidate_find_pass_none_cache_dir(tmp_path, embedder, monkeypatch):
    seen_cache_dirs = []
    page = {"total": 1, "issues": [raw_issue("CBRD-1", at(0), summary="heap crash")]}

    def fake_client(cache_dir=None):
        seen_cache_dirs.append(cache_dir)
        return JiraClient(
            cache_dir,
            refresh=True,
            min_interval=0,
            transport=httpx.MockTransport(lambda req: httpx.Response(200, json=page)),
        )

    monkeypatch.setattr(cli, "jira_client", fake_client)
    idx_dir = tmp_path / "idx"
    sync_res = runner.invoke(app, ["sync", "--index-dir", str(idx_dir)])
    assert sync_res.exit_code == 0, sync_res.stderr
    find_res = runner.invoke(
        app, ["candidate-find", "--title", "heap", "--index-dir", str(idx_dir), "--json"], input=""
    )
    assert find_res.exit_code == 0, find_res.stderr
    assert seen_cache_dirs == [None, None]
    assert not (idx_dir / "raw").exists()


def test_sync_prune_runs_only_without_full_and_exits_2_on_prune_error(tmp_path, embedder, monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        jql = request.url.params["jql"]
        if "updated >=" in jql:
            return httpx.Response(200, json={"total": 0, "issues": []})
        if request.url.params["fields"] == "key":
            return httpx.Response(200, json={"total": 1, "issues": [{"key": "CBRD-2"}]})
        return httpx.Response(200, json={"total": 1, "issues": [raw_issue("CBRD-2", at(1), summary="kept")]})

    use_jira(monkeypatch, handler)
    idx_dir = tmp_path / "idx"
    with Index(idx_dir) as idx:
        idx.apply([issue("CBRD-1", at(0), "gone"), issue("CBRD-2", at(1), "kept")], at(200), [], replace_all=True)

    res = runner.invoke(app, ["sync", "--prune", "--index-dir", str(idx_dir)])
    assert res.exit_code == 0, res.stderr
    assert "pruned: 1" in res.stdout
    with Index(idx_dir) as idx:
        assert [i.key for i in idx.issues()] == ["CBRD-2"]

    # --full ignores --prune (does not issue a separate key-only search or print pruned:).
    full_requests = use_jira(monkeypatch, handler)
    full_res = runner.invoke(app, ["sync", "--prune", "--full", "--index-dir", str(idx_dir)])
    assert full_res.exit_code == 0, full_res.stderr
    assert "pruned:" not in full_res.stdout
    assert all(r.url.params["fields"] != "key" for r in full_requests)

    # Prune error (total mismatch on key scan) exits 2.
    def bad_prune_handler(request: httpx.Request) -> httpx.Response:
        if request.url.params["fields"] == "key":
            items = [{"key": "CBRD-2"}] if request.url.params["startAt"] == "0" else []
            return httpx.Response(200, json={"total": 5, "issues": items})
        return httpx.Response(200, json={"total": 0, "issues": []})

    use_jira(monkeypatch, bad_prune_handler)
    bad = runner.invoke(app, ["sync", "--prune", "--index-dir", str(idx_dir)])
    assert bad.exit_code == 2
    assert "complete: no" in bad.stdout
    assert "prune skipped" in bad.stderr


def test_sync_exits_2_on_incomplete_sync_and_embed_error(tmp_path, embedder, monkeypatch):
    def short_handler(request: httpx.Request) -> httpx.Response:
        items = [raw_issue("CBRD-1", at(0), summary="heap")] if request.url.params["startAt"] == "0" else []
        return httpx.Response(200, json={"total": 3, "issues": items})

    use_jira(monkeypatch, short_handler)
    idx_dir = tmp_path / "idx"
    res = runner.invoke(app, ["sync", "--index-dir", str(idx_dir)])
    assert res.exit_code == 2
    assert "complete: no" in res.stdout

    ok_page = {"total": 1, "issues": [raw_issue("CBRD-1", at(0), summary="heap")]}
    use_jira(monkeypatch, lambda request: httpx.Response(200, json=ok_page))
    monkeypatch.setattr(cli, "make_embedder", lambda index, threads: BrokenEmbedder())
    embed_fail = runner.invoke(app, ["sync", "--index-dir", str(tmp_path / "idx2")])
    assert embed_fail.exit_code == 2
    assert "model download failed" in embed_fail.stderr


def test_sqlite_operational_error_exits_2_in_sync_and_candidate_find(tmp_path, embedder, monkeypatch):
    def boom(*args, **kwargs):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(Index, "state", boom)
    idx_dir = tmp_path / "idx"
    sync_res = runner.invoke(app, ["sync", "--index-dir", str(idx_dir)])
    assert sync_res.exit_code == 2
    assert "database is locked" in sync_res.stderr

    find_res = runner.invoke(app, ["candidate-find", "--title", "heap", "--index-dir", str(idx_dir)], input="")
    assert find_res.exit_code == 2
    assert "database is locked" in find_res.stderr


@pytest.mark.parametrize(
    "url",
    [
        "https://jira.cubrid.org/browse/CBRD-3",
        "http://jira.cubrid.org/browse/cbrd-3?focusedCommentId=123#comment-123",
    ],
)
def test_a_jira_browse_url_searches_by_issue_key(index, url):
    result = find(index, url, "--no-sync", "--json")
    assert result.exit_code == 0, result.stderr
    document = json.loads(result.stdout)
    assert (document["query"]["source"], document["query"]["key"]) == ("key", "CBRD-3")
    assert "CBRD-3" not in [c["key"] for c in document["candidates"]]
    assert document["candidates"][0]["key"] == "CBRD-1"


@pytest.mark.parametrize("fence", ["```", "~~~"])
def test_read_draft_skips_headings_inside_fenced_code_blocks(index, tmp_path, fence):
    draft = tmp_path / "draft.md"
    draft.write_text(
        f"{fence}bash\n# shell comment not a title\necho hi\n{fence}\n\n# Real Draft Title\n\nloaddb takes an hour\n",
        encoding="utf-8",
    )
    result = find(index, str(draft), "--no-sync", "--json")
    assert result.exit_code == 0, result.stderr
    document = json.loads(result.stdout)
    assert document["query"]["title"] == "Real Draft Title"


def test_a_draft_with_heading_only_inside_a_code_fence_is_refused(index, tmp_path):
    draft = tmp_path / "draft.md"
    draft.write_text("```python\n# just a comment\n```\nno real heading\n", encoding="utf-8")
    result = find(index, str(draft), "--no-sync")
    assert result.exit_code == 2
    assert "no `# ` title line" in result.stderr


def test_missing_key_fails_fast_without_loading_embedder_or_embedding_pending(tmp_path, monkeypatch):
    index = Index(tmp_path / "index")
    index.apply(ISSUES, at(200), [], replace_all=True)
    pending_before = index.pending()
    assert pending_before > 0

    called = []
    monkeypatch.setattr(cli, "make_embedder", lambda *a: called.append(a))
    result = find(index, "CBRD-404", "--no-sync", "--json")
    assert result.exit_code == 2
    assert "CBRD-404 is not in the index" in result.stderr
    assert called == []
    assert index.pending() == pending_before


def test_no_recency_disables_recency_boost_and_keeps_method_intact(tmp_path, embedder):
    from datetime import UTC, datetime, timedelta

    from cbrd_dup.search import METHODS

    now = datetime.now(UTC)
    issues = [
        issue("CBRD-1", now - timedelta(days=365), "exact heap vacuum crash", "heap_update crash"),
        issue("CBRD-2", now - timedelta(hours=1), "exact heap", "unrelated"),
    ]
    idx = build_index(tmp_path / "index", issues, embedder)
    with_recency = json.loads(
        find(idx, "--title", "exact heap vacuum crash", "--no-sync", "--json", input="heap_update crash").stdout
    )
    without_recency = json.loads(
        find(
            idx,
            "--title",
            "exact heap vacuum crash",
            "--no-sync",
            "--no-recency",
            "--json",
            input="heap_update crash",
        ).stdout
    )
    assert [c["key"] for c in with_recency["candidates"]] == ["CBRD-2", "CBRD-1"]
    assert [c["key"] for c in without_recency["candidates"]] == ["CBRD-1", "CBRD-2"]
    assert without_recency["method"]["config"]["recency"] == 0.0
    assert METHODS["hybrid"].recency == 2.0


def test_text_report_omits_metadata_line_when_all_fields_empty(tmp_path, embedder):
    idx = build_index(tmp_path / "index", [issue("CBRD-2", at(10), "loaddb is slow", "loaddb takes an hour")], embedder)
    result = find(idx, "--title", "loaddb is slow", "--no-sync", input="")
    assert result.exit_code == 0, result.stderr
    assert "fix:" not in result.stdout
    assert "parent:" not in result.stdout
    assert "components:" not in result.stdout


def test_fastembedder_ensure_loaded_separates_model_load_from_embed(tmp_path, monkeypatch):
    import numpy as np

    loads = 0

    class DummyModel:
        def embed(self, texts, batch_size):
            return [np.ones(384, dtype=np.float32) for _ in texts]

    embedder_obj = FastEmbedder(tmp_path / "models", threads=1)

    def fake_load():
        nonlocal loads
        loads += 1
        return DummyModel()

    monkeypatch.setattr(embedder_obj, "_load", fake_load)
    embedder_obj.ensure_loaded()
    assert loads == 1
    out = embedder_obj.embed(["query: heap"])
    assert out.shape == (1, 384)
    assert loads == 1

    idx = Index(tmp_path / "index")
    idx.apply(ISSUES, at(200), [], replace_all=True)
    idx.embed_pending(FakeEmbedder())
    monkeypatch.setattr(cli, "make_embedder", lambda index, threads: embedder_obj)
    loads = 0
    embedder_obj._model = None
    result = find(idx, "CBRD-3", "--no-sync", "--json")
    assert result.exit_code == 0, result.stderr
    timings = json.loads(result.stdout)["timings_ms"]
    assert loads == 1
    assert set(timings) == {"sync", "load", "model_load", "embed", "search", "total"}
    assert timings["model_load"] >= 0.0
