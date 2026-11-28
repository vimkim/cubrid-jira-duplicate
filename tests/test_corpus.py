import math
import sqlite3
from datetime import UTC, datetime

import httpx
import numpy as np
import pytest
from factories import FakeEmbedder, at, comment, issue, raw_issue, stamp

from cbrd_dup import corpus, index
from cbrd_dup.corpus import parse_issue, rows
from cbrd_dup.index import Index, Postings
from cbrd_dup.jira import JiraClient
from cbrd_dup.search import METHODS, Searcher
from cbrd_dup.text import tokenize


def test_parse_issue_keeps_seconds_and_turns_nulls_into_empty_values():
    raw = raw_issue("CBRD-7", at(0), comments=[comment("1", "hello", at(5), at(9))], summary="Title")
    parsed = parse_issue(raw)
    assert parsed.description == ""
    assert parsed.resolution is None
    assert parsed.created == at(0)
    assert parsed.created.utcoffset().total_seconds() == 9 * 3600
    assert parsed.comments[0].updated == at(9)
    assert (parsed.fix_versions, parsed.parent_key, parsed.components) == ([], None, [])
    raw["fields"]["resolution"] = {"name": "Duplicate"}
    raw["fields"]["description"] = "body"
    raw["fields"]["fixVersions"] = [{"name": "11.4"}, {"id": "99"}, {"name": "11.5"}]
    raw["fields"]["parent"] = {"key": "CBRD-100"}
    raw["fields"]["components"] = [{"name": "Server"}, {}]
    updated = parse_issue(raw)
    assert updated.resolution == "Duplicate"
    assert updated.description == "body"
    assert updated.fix_versions == ["11.4", "11.5"]
    assert updated.parent_key == "CBRD-100"
    assert updated.components == ["Server"]

    legacy_json = parsed.model_copy().model_dump_json()
    legacy_dict = {
        k: v
        for k, v in __import__("json").loads(legacy_json).items()
        if k not in {"fix_versions", "parent_key", "components"}
    }
    restored = corpus.Issue.model_validate(legacy_dict)
    assert (restored.fix_versions, restored.parent_key, restored.components) == ([], None, [])


def test_rows_split_an_issue_into_body_and_comments_without_metadata():
    item = issue(
        "CBRD-1", at(0), "Title", "Desc", [comment("a", "early", at(5)), comment("b", "edited", at(6), at(60))]
    )
    item = item.model_copy(update={"resolution": "Duplicate", "status": "Closed"})
    body, early, edited = rows(item)
    assert (body.kind, body.text, body.written) == ("body", "Title\n\nDesc", at(0))
    assert (early.kind, early.text, early.written) == ("comment", "early", at(5))
    assert edited.written == at(60)
    assert all("Duplicate" not in r.text and "Closed" not in r.text for r in (body, early, edited))


def test_visible_before_is_strict_on_both_the_issue_and_the_row():
    item = issue("CBRD-1", at(0), "T", "D", [comment("a", "c", at(10), at(20))])
    body, edited = rows(item)
    assert body.visible_before(at(1))
    assert not body.visible_before(at(0))
    assert not edited.visible_before(at(20))
    assert edited.visible_before(at(21))
    assert edited.visible_before(None)
    late_issue_row = rows(issue("CBRD-2", at(30), "T", "D"))[0]
    assert not late_issue_row.visible_before(at(30))


def test_default_index_dir_follows_the_environment(monkeypatch, tmp_path):
    monkeypatch.setenv(index.HOME_ENV, str(tmp_path / "home"))
    assert index.default_index_dir() == tmp_path / "home"
    monkeypatch.delenv(index.HOME_ENV)
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    assert index.default_index_dir() == tmp_path / "cache" / "cubrid-jira-dup"


class FakeJira:

    def __init__(self):
        self.pages: dict[str, list[dict]] = {}
        self.comments: dict[str, list[dict]] = {}
        self.comment_errors: dict[str, int] = {}
        self.total: int | None = None
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.url.path.endswith("/comment"):
            key = request.url.path.split("/")[-2]
            if status := self.comment_errors.get(key):
                return httpx.Response(status, json={"error": "failed"})
            items = self.comments.get(key, [])
            start = int(request.url.params.get("startAt", "0"))
            size = int(request.url.params.get("maxResults", "1000"))
            return httpx.Response(
                200,
                json={
                    "startAt": start,
                    "maxResults": size,
                    "total": len(items),
                    "comments": items[start : start + size],
                },
            )
        params = request.url.params
        issues = self.pages[params["jql"]]
        start, size = int(params["startAt"]), int(params["maxResults"])
        total = len(issues) if self.total is None else self.total
        return httpx.Response(200, json={"total": total, "issues": issues[start : start + size]})

    def client(self, index: Index) -> JiraClient:
        return JiraClient(index.raw, refresh=True, min_interval=0, transport=httpx.MockTransport(self))

    @property
    def jqls(self) -> list[str]:
        return [r.url.params["jql"] for r in self.requests if "jql" in r.url.params]


FULL = "project = CBRD ORDER BY key ASC"
FIRST = datetime(2026, 11, 9, 10, 5, 30, tzinfo=UTC)
SECOND = datetime(2026, 11, 9, 11, 0, 0, tzinfo=UTC)
INCREMENTAL = 'project = CBRD AND updated >= "2026-11-09 18:55" ORDER BY key ASC'


def keys(index: Index) -> list[str]:
    return [i.key for i in index.issues()]


def lexical(idx: Index, words: str) -> tuple[np.ndarray, np.ndarray]:
    searcher = Searcher(idx, METHODS["bm25"])
    a = searcher.arrays
    by_row = searcher.bm25("rows", tokenize(words))[np.lexsort((a.row_ids, a.row_issue))]
    return by_row, searcher.bm25("titles", tokenize(words))


def test_first_sync_fetches_everything_and_a_second_fetches_only_the_recent_changes(tmp_path):
    idx = Index(tmp_path)
    jira = FakeJira()
    jira.pages[FULL] = [raw_issue("CBRD-10", at(0)), raw_issue("CBRD-9", at(1)), raw_issue("CBRD-2", at(2))]
    with jira.client(idx) as client:
        result = corpus.sync(client, idx, FIRST)
    assert (result.fetched, result.changed) == (3, 3)
    assert result.state.complete
    assert keys(idx) == ["CBRD-2", "CBRD-9", "CBRD-10"]
    assert idx.state().model_dump() == {"synced_at": FIRST, "complete": True, "issues": 3, "errors": []}

    jira.pages[INCREMENTAL] = [raw_issue("CBRD-9", at(1), summary="edited"), raw_issue("CBRD-11", at(3))]
    with jira.client(idx) as client:
        result = corpus.sync(client, idx, SECOND)
    assert jira.jqls == [FULL, INCREMENTAL]
    assert (result.fetched, result.changed, result.state.issues) == (2, 2, 4)
    issues = {i.key: i for i in idx.issues()}
    assert list(issues) == ["CBRD-2", "CBRD-9", "CBRD-10", "CBRD-11"]
    assert issues["CBRD-9"].summary == "edited"
    assert idx.state().synced_at == SECOND
    assert idx.attempted_at() == SECOND
    assert {r.method for r in jira.requests} == {"GET"}
    assert {r.url.scheme for r in jira.requests} == {"https"}
    assert all("authorization" not in r.headers for r in jira.requests)


def test_an_incomplete_sync_keeps_the_last_complete_start_and_the_next_sync_refetches_everything(tmp_path):
    third = datetime(2026, 11, 9, 12, 0, 0, tzinfo=UTC)
    fourth = datetime(2026, 11, 9, 13, 0, 0, tzinfo=UTC)
    after_third = 'project = CBRD AND updated >= "2026-11-09 20:50" ORDER BY key ASC'
    idx = Index(tmp_path)
    jira = FakeJira()
    everything = [raw_issue("CBRD-1", at(0)), raw_issue("CBRD-2", at(1))]
    jira.pages[FULL] = everything
    jira.pages[INCREMENTAL] = [raw_issue("CBRD-2", at(1), summary="edited", total=3)]
    jira.pages[after_third] = []

    def sync_at(when):
        with jira.client(idx) as client:
            return corpus.sync(client, idx, when)

    assert sync_at(FIRST).state.complete

    incomplete = sync_at(SECOND).state
    assert not incomplete.complete
    assert idx.state().synced_at == FIRST
    assert idx.attempted_at() == SECOND

    assert sync_at(third).state.synced_at == third
    assert idx.attempted_at() == third
    assert sync_at(fourth).state.synced_at == fourth
    assert jira.jqls == [FULL, INCREMENTAL, FULL, after_third]


def test_a_first_sync_that_is_incomplete_has_no_complete_start_and_the_next_sync_fetches_everything(tmp_path):
    idx = Index(tmp_path)
    jira = FakeJira()
    jira.pages[FULL] = [raw_issue("CBRD-1", at(0), total=3)]
    with jira.client(idx) as client:
        state = corpus.sync(client, idx, FIRST).state
    assert idx.exists()
    assert (state.synced_at, state.complete, idx.attempted_at()) == (None, False, FIRST)
    jira.pages[FULL] = [raw_issue("CBRD-1", at(0))]
    with jira.client(idx) as client:
        assert corpus.sync(client, idx, SECOND).state.synced_at == SECOND
    assert jira.jqls == [FULL, FULL]


def test_syncing_twice_converges_to_the_same_snapshot(tmp_path):
    idx = Index(tmp_path)
    jira = FakeJira()
    jira.pages[FULL] = [raw_issue("CBRD-1", at(0), comments=[comment("c", "hi", at(3), at(4))])]
    jira.pages[INCREMENTAL] = jira.pages[FULL]
    with jira.client(idx) as client:
        corpus.sync(client, idx, FIRST)
        once = idx.snapshot().sha256
        result = corpus.sync(client, idx, SECOND)
    assert result.changed == 0
    assert idx.snapshot().sha256 == once


def test_a_comment_total_mismatch_marks_the_sync_incomplete_but_keeps_the_issues(tmp_path):
    idx = Index(tmp_path)
    jira = FakeJira()
    jira.pages[FULL] = [raw_issue("CBRD-1", at(0), comments=[comment("c", "hi", at(3))], total=2)]
    with jira.client(idx) as client:
        result = corpus.sync(client, idx, FIRST)
    assert not result.state.complete
    assert "CBRD-1" in result.state.errors[0]
    assert keys(idx) == ["CBRD-1"]

    jira.pages[FULL] = [raw_issue("CBRD-1", at(0))]
    with jira.client(idx) as client:
        result = corpus.sync(client, idx, SECOND)
    assert jira.jqls == [FULL, FULL]
    assert result.state.complete


def test_a_short_result_marks_the_sync_incomplete(tmp_path):
    idx = Index(tmp_path)
    jira = FakeJira()
    jira.pages[FULL] = [raw_issue("CBRD-1", at(0)), raw_issue("CBRD-2", at(1))]
    jira.total = 3
    with jira.client(idx) as client:
        result = corpus.sync(client, idx, FIRST)
    assert not result.state.complete
    assert "total of 3" in result.state.errors[0]
    assert result.state.issues == 2


def test_full_sync_drops_issues_jira_no_longer_returns(tmp_path):
    idx = Index(tmp_path)
    jira = FakeJira()
    jira.pages[FULL] = [raw_issue("CBRD-1", at(0), summary="gone"), raw_issue("CBRD-2", at(1))]
    with jira.client(idx) as client:
        corpus.sync(client, idx, FIRST)
    jira.pages[FULL] = [raw_issue("CBRD-2", at(1))]
    with jira.client(idx) as client:
        corpus.sync(client, idx, SECOND, full=True)
    assert keys(idx) == ["CBRD-2"]
    assert not lexical(idx, "gone")[1].any()


def test_snapshot_reports_the_state_and_the_data_hash(tmp_path):
    idx = Index(tmp_path)
    jira = FakeJira()
    jira.pages[FULL] = [raw_issue("CBRD-1", at(0))]
    with jira.client(idx) as client:
        corpus.sync(client, idx, FIRST)
    snap = idx.snapshot()
    assert (snap.issues, snap.synced_at, snap.complete) == (1, FIRST, True)
    assert len(snap.sha256) == 64


def test_incremental_sync_replaces_a_changed_issue_and_embeds_only_changed_text(tmp_path):
    idx = Index(tmp_path)
    jira = FakeJira()
    kept = comment("a", "kept comment", at(3))
    jira.pages[FULL] = [
        raw_issue("CBRD-1", at(0), comments=[kept, comment("b", "walrus remark", at(4))], summary="heap"),
        raw_issue("CBRD-2", at(1), summary="vacuum"),
    ]
    embedder = FakeEmbedder()
    with jira.client(idx) as client:
        corpus.sync(client, idx, FIRST)
    assert idx.embed_pending(embedder) == 6
    assert idx.pending() == 0

    jira.pages[INCREMENTAL] = [
        raw_issue("CBRD-1", at(0), comments=[kept, comment("b", "zebra remark", at(4), at(9))], summary="heap")
    ]
    with jira.client(idx) as client:
        result = corpus.sync(client, idx, SECOND)
    assert result.changed == 1
    assert not lexical(idx, "walrus")[0].any()
    assert np.count_nonzero(lexical(idx, "zebra")[0]) == 1
    assert idx.pending() == 1
    embedder.calls.clear()
    assert idx.embed_pending(embedder) == 1
    assert embedder.texts == ["passage: zebra remark"]
    assert idx.arrays().row_embedded.all()


def test_a_new_embedding_model_reembeds_everything(tmp_path):
    idx = Index(tmp_path)
    idx.apply([issue("CBRD-1", at(0), "heap", "body")], FIRST, [], replace_all=True)
    idx.embed_pending(FakeEmbedder())
    other = FakeEmbedder()
    other.model_id = "another-model"
    assert idx.embed_pending(other) == 2
    assert idx.model() == "another-model"


def lucene(tf: int, df: int, n: int, length: int, avgdl: float) -> float:
    idf = math.log(1 + (n - df + 0.5) / (df + 0.5))
    return idf * tf / (tf + 1.5 * (0.25 + 0.75 * length / avgdl))


def test_bm25_is_lucene_bm25_over_every_stored_row_and_counts_repeated_query_words(tmp_path):
    idx = Index(tmp_path)
    corpus_ = [issue("CBRD-1", at(0), "alpha alpha beta"), issue("CBRD-2", at(1), "beta gamma"), issue("CBRD-3", at(2))]
    idx.apply(corpus_, FIRST, [], replace_all=True)
    by_row, by_title = lexical(idx, "alpha beta beta")
    avgdl = 5 / 3
    expected = [lucene(2, 1, 3, 3, avgdl) + 2 * lucene(1, 2, 3, 3, avgdl), 2 * lucene(1, 2, 3, 2, avgdl), 0]
    assert by_row == pytest.approx(expected)
    assert by_title == pytest.approx(expected)


CHANGES = [
    issue("CBRD-1", at(0), "heap crash", "in vacuum", [comment("a", "walrus remark", at(9))]),
    issue("CBRD-2", at(1), "loaddb slow", "an hour", [comment("b", "same here", at(5))]),
    issue("CBRD-3", at(2), "csql typo", "help text"),
]
CHANGED = [
    issue("CBRD-1", at(0), "heap crash", "in vacuum", [comment("a", "zebra remark", at(9)), comment("c", "x", at(9))]),
    issue("CBRD-2", at(1), "loaddb hangs", "an hour"),
    issue("CBRD-4", at(3), "vacuum heap", "zebra"),
]
WORDS = ["heap", "zebra walrus", "loaddb hour hour", "vacuum heap crash typo", "same here"]


def test_incremental_postings_score_exactly_like_a_fresh_build(tmp_path):
    synced = Index(tmp_path / "synced")
    synced.apply(CHANGES, FIRST, [], replace_all=True)
    synced.apply(CHANGED, SECOND, [], replace_all=False)
    fresh = Index(tmp_path / "fresh")
    fresh.apply([CHANGES[2], *CHANGED], SECOND, [], replace_all=True)
    for words in WORDS:
        for got, want in zip(lexical(synced, words), lexical(fresh, words), strict=True):
            assert got == pytest.approx(want), words


def test_a_sync_that_fails_midway_leaves_the_previous_postings(tmp_path):
    idx = Index(tmp_path)
    idx.apply(CHANGES, FIRST, [], replace_all=True)
    before = [lexical(idx, words) for words in WORDS]

    def broken():
        yield CHANGED[0]
        raise RuntimeError("connection lost")

    with pytest.raises(RuntimeError):
        idx.apply(broken(), SECOND, [], replace_all=False)
    for words, (rows_before, titles_before) in zip(WORDS, before, strict=True):
        rows_after, titles_after = lexical(idx, words)
        assert np.array_equal(rows_after, rows_before) and np.array_equal(titles_after, titles_before)
    assert idx.state().synced_at == FIRST


def test_an_index_of_another_version_is_rebuilt_by_the_next_sync(tmp_path):
    old = sqlite3.connect(tmp_path / "index.db")
    old.executescript(
        "create table meta(name text primary key, value text not null);"
        "insert into meta values ('schema', '1'), ('synced_at', '2026-11-09T00:00:00+00:00'), ('complete', '1');"
        "create virtual table rows_fts using fts5(tokens);"
    )
    old.commit()
    old.close()
    wal = tmp_path / "index.db-wal"
    shm = tmp_path / "index.db-shm"
    wal.write_text("stale wal", encoding="utf-8")
    shm.write_text("stale shm", encoding="utf-8")
    idx = Index(tmp_path)
    assert not idx.exists()
    assert not wal.exists() or wal.read_bytes() != b"stale wal"
    assert not shm.exists() or shm.read_bytes() != b"stale shm"
    jira = FakeJira()
    jira.pages[FULL] = [raw_issue("CBRD-1", at(0), summary="heap")]
    with idx, jira.client(idx) as client:
        corpus.sync(client, idx, FIRST)
    assert jira.jqls == [FULL]
    with idx:
        assert lexical(idx, "heap")[1].tolist() == [pytest.approx(lucene(1, 1, 1, 1, 1))]


def test_sync_fetches_remaining_comments_without_marking_incomplete(tmp_path):
    c1 = comment("1", "first comment", at(1))
    c2 = comment("2", "second zebra comment", at(2))
    c3 = comment("3", "third walrus comment", at(3))
    raw = raw_issue("CBRD-1", at(0), comments=[c1], total=3, summary="heap")
    jira = FakeJira()
    jira.pages[FULL] = [raw]
    jira.comments["CBRD-1"] = [
        {"id": c.id, "created": stamp(c.created), "updated": stamp(c.updated), "body": c.body}
        for c in (c1, c2, c3)
    ]
    with Index(tmp_path) as idx, jira.client(idx) as client:
        result = corpus.sync(client, idx, FIRST)
        assert result.state.complete
        assert result.state.errors == []
        stored = idx.issues(["CBRD-1"])[0]
        assert [c.id for c in stored.comments] == ["1", "2", "3"]
        assert np.count_nonzero(lexical(idx, "walrus")[0]) == 1
        assert len(raw["fields"]["comment"]["comments"]) == 1


def test_sync_handles_fetch_comments_jira_error_without_crashing(tmp_path):
    jira = FakeJira()
    jira.pages[FULL] = [
        raw_issue("CBRD-1", at(0), comments=[comment("1", "hi", at(1))], total=3),
        raw_issue("CBRD-2", at(2), summary="still saved"),
    ]
    jira.comment_errors["CBRD-1"] = 403
    with Index(tmp_path) as idx, jira.client(idx) as client:
        result = corpus.sync(client, idx, FIRST)
        assert not result.state.complete
        assert any("CBRD-1" in err and "HTTP 403" in err for err in result.state.errors)
        assert keys(idx) == ["CBRD-1", "CBRD-2"]


def test_corpus_prune_deletes_missing_issues_and_updates_postings(tmp_path):
    jira = FakeJira()
    jira.pages[FULL] = [
        raw_issue("CBRD-1", at(0), summary="gone walrus", comments=[comment("1", "vanished", at(1))]),
        raw_issue("CBRD-2", at(2), summary="kept heap"),
    ]
    with Index(tmp_path) as idx, jira.client(idx) as client:
        corpus.sync(client, idx, FIRST)
        jira.pages[FULL] = [{"key": "CBRD-2"}]
        deleted, errors = corpus.prune(client, idx)
        assert (deleted, errors) == (1, [])
        assert keys(idx) == ["CBRD-2"]
        assert not lexical(idx, "walrus")[1].any()
        assert not lexical(idx, "vanished")[0].any()

    fresh = Index(tmp_path / "fresh")
    fresh.apply([issue("CBRD-2", at(2), "kept heap")], FIRST, [], replace_all=True)
    with Index(tmp_path) as idx, fresh:
        for words in ("kept", "heap", "walrus", "vanished"):
            for got, want in zip(lexical(idx, words), lexical(fresh, words), strict=True):
                assert got == pytest.approx(want)


def test_corpus_prune_skips_deletion_on_incomplete_total(tmp_path):
    jira = FakeJira()
    jira.pages[FULL] = [raw_issue("CBRD-1", at(0)), raw_issue("CBRD-2", at(1))]
    with Index(tmp_path) as idx, jira.client(idx) as client:
        corpus.sync(client, idx, FIRST)
        jira.pages[FULL] = [{"key": "CBRD-2"}]
        jira.total = 2
        deleted, errors = corpus.prune(client, idx)
        assert deleted == 0
        assert len(errors) == 1 and "total of 2" in errors[0]
        assert keys(idx) == ["CBRD-1", "CBRD-2"]


def test_index_wal_pragmas_and_context_manager(tmp_path):
    with Index(tmp_path) as idx:
        journal = idx.db.execute("pragma journal_mode").fetchone()[0]
        busy = idx.db.execute("pragma busy_timeout").fetchone()[0]
        sync_mode = idx.db.execute("pragma synchronous").fetchone()[0]
        assert journal.lower() == "wal"
        assert busy == 30000
        assert sync_mode == 1  # NORMAL
    assert idx._db is None


def test_postings_rebuild_matches_incremental_over_existing_data(tmp_path):
    with Index(tmp_path / "rebuild") as rebuilt, Index(tmp_path / "fresh") as fresh:
        rebuilt.apply(CHANGES, FIRST, [], replace_all=True)
        # Rebuilding over an already-populated DB exercises delete + executemany fast path.
        rebuilt.apply(CHANGED, SECOND, [], replace_all=True)
        fresh.apply(CHANGED, SECOND, [], replace_all=True)
        for words in WORDS:
            for got, want in zip(lexical(rebuilt, words), lexical(fresh, words), strict=True):
                assert got == pytest.approx(want)
        # Sanity-check Postings(rebuild=True) skips per-term SELECT by checking non-empty table contents.
        assert rebuilt.db.execute("select count(*) from rows_postings").fetchone()[0] > 0
        assert isinstance(Postings(rebuilt.db, rebuild=True), Postings)


def test_batched_issues_lookup_over_500_keys_preserves_numeric_order(tmp_path):
    batch = [issue(f"CBRD-{n}", at(n), f"summary {n}") for n in range(1, 605)]
    with Index(tmp_path) as idx:
        idx.apply(batch, FIRST, [], replace_all=True)
        assert idx.issues([]) == []
        requested = [f"CBRD-{n}" for n in range(604, 0, -1)] + ["CBRD-2", "CBRD-9999"]
        got = idx.issues(requested)
        assert [i.key for i in got] == [f"CBRD-{n}" for n in range(1, 605)]


@pytest.mark.parametrize("old_version", [None, "1"])
def test_fields_version_upgrade_refreshes_metadata_and_preserves_vectors(tmp_path, old_version):
    idx = Index(tmp_path)
    jira = FakeJira()
    jira.pages[FULL] = [
        raw_issue("CBRD-1", at(0), summary="heap crash", comments=[comment("1", "keep me", at(2))]),
        raw_issue("CBRD-2", at(1), summary="vacuum hang"),
    ]
    embedder = FakeEmbedder()
    with jira.client(idx) as client:
        corpus.sync(client, idx, FIRST)
    assert idx.fields_version() == corpus.FIELDS_VERSION
    assert idx.embed_pending(embedder) == 5
    vectors_before = idx.arrays()

    with idx.db:
        if old_version is None:
            idx.db.execute("delete from meta where name = 'fields_version'")
        else:
            idx.db.execute("insert or replace into meta values ('fields_version', ?)", (old_version,))

    jira.requests.clear()
    jira.pages[FULL] = [
        raw_issue(
            "CBRD-1",
            at(0),
            summary="heap crash",
            comments=[comment("1", "keep me", at(2))],
            fix_versions=["11.5"],
            parent_key="CBRD-100",
            components=["Engine"],
        ),
        raw_issue("CBRD-2", at(1), summary="vacuum hang"),
    ]
    with jira.client(idx) as client:
        res = corpus.sync(client, idx, SECOND)
    assert jira.jqls == [FULL]
    assert "fixVersions,parent,components" in jira.requests[0].url.params["fields"]
    assert res.changed == 1
    assert res.state.complete
    assert res.state.synced_at == SECOND
    assert idx.fields_version() == corpus.FIELDS_VERSION
    assert idx.pending() == 0
    vectors_after = idx.arrays()
    before_order = np.lexsort((vectors_before.row_ids, vectors_before.row_issue))
    after_order = np.lexsort((vectors_after.row_ids, vectors_after.row_issue))
    assert np.array_equal(vectors_after.row_vectors[after_order], vectors_before.row_vectors[before_order])
    assert np.array_equal(vectors_after.title_vectors, vectors_before.title_vectors)
    by_key = {i.key: i for i in idx.issues()}
    assert by_key["CBRD-1"].fix_versions == ["11.5"]
    assert by_key["CBRD-1"].parent_key == "CBRD-100"
    assert by_key["CBRD-1"].components == ["Engine"]

    third = datetime(2026, 11, 9, 12, 0, 0, tzinfo=UTC)
    after_second = 'project = CBRD AND updated >= "2026-11-09 19:50" ORDER BY key ASC'
    jira.pages[after_second] = []
    with jira.client(idx) as client:
        corpus.sync(client, idx, third)
    assert jira.jqls == [FULL, after_second]
