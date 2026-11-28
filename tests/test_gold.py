from pathlib import Path

import pytest

from cbrd_dup.measure import gold
from cbrd_dup.models import GoldPair
from cbrd_dup.store import DataDir, read_jsonl


def test_collect_pointers_merges_links_and_comments(gold_issues):
    pointers, missing = gold.collect_pointers(gold_issues["duplicates"][0])
    assert missing == 1
    assert sorted(pointers) == ["CBRD-90", "CBRD-95"]
    strongest = pointers["CBRD-90"]
    assert strongest.provenances == {"duplicate_link", "relates_link", "comment_mention"}
    assert [(link.type, link.direction, link.label) for link in strongest.links] == [
        ("Duplicate", "outward", "duplicates"),
        ("Relates", "outward", "relates to"),
    ]
    assert (strongest.comments, strongest.cue_comments) == (1, 1)
    assert pointers["CBRD-95"].provenances == {"comment_mention"}
    assert (pointers["CBRD-95"].comments, pointers["CBRD-95"].cue_comments) == (1, 0)


def test_collect_pointers_reads_inward_links_and_unlinked_issues(gold_issues):
    linked, unlinked = gold_issues["duplicates"][1:]
    pointers, missing = gold.collect_pointers(linked)
    assert missing == 0
    assert pointers["CBRD-150"].links[0].direction == "inward"
    assert pointers["CBRD-150"].links[0].label == "is duplicated by"
    assert gold.collect_pointers(unlinked) == ({}, 0)


def test_build_pairs_orders_and_ranks_provenance(gold_pairs):
    assert [(p.duplicate, p.candidate) for p in gold_pairs] == [
        ("CBRD-100", "CBRD-90"),
        ("CBRD-100", "CBRD-95"),
        ("CBRD-200", "CBRD-150"),
        ("CBRD-200", "CBRD-9999"),
    ]
    first, second, _, _ = gold_pairs
    assert first.provenance == "duplicate_link"
    assert first.provenances == ["duplicate_link", "relates_link", "comment_mention"]
    assert second.provenance == "comment_mention"


def test_build_pairs_fills_candidate_fields(gold_pairs):
    first, second, third, fourth = gold_pairs
    assert first.candidate_before_duplicate is True
    assert first.candidate_resolution == "Fixed"
    assert first.duplicate_summary_hangul is True
    assert first.candidate_summary_hangul is False
    assert first.comment_dup_cue is True
    assert second.candidate_before_duplicate is False
    assert second.candidate_summary_hangul is True
    assert second.comment_dup_cue is False
    assert third.comment_dup_cue is None
    assert third.candidate_before_duplicate is False
    assert third.candidate_resolution == "Duplicate"
    assert fourth.candidate_visible is False
    assert fourth.candidate_created is None
    assert fourth.candidate_before_duplicate is None
    assert fourth.candidate_summary is None
    assert fourth.comment_dup_cue is True


class FakeClient:
    """Answers the two kinds of query `gold.run` makes, from the fixture."""

    network = 0
    cache = 0

    def __init__(self, gold_issues):
        self.dups = gold_issues["duplicates"]
        self.candidates = gold_issues["candidates"]

    def search_all(self, jql, fields, page=1000, **params):
        if jql == gold.DUP_JQL:
            return self.dups
        assert jql == "key in (CBRD-90, CBRD-95, CBRD-150, CBRD-9999) ORDER BY key ASC"
        assert params == {"validateQuery": "false"}
        return self.candidates


def test_run_writes_jsonl_and_summary(gold_issues, gold_pairs, tmp_path, capsys, monkeypatch):
    monkeypatch.chdir(tmp_path)
    data = DataDir(Path("data"))
    gold.run(FakeClient(gold_issues), data)
    out = capsys.readouterr().out
    assert out.startswith("# Gold pairs written to data/gold-pairs.jsonl\n")
    assert "- duplicate issues (JQL `project = CBRD AND resolution = Duplicate ORDER BY key ASC`): 3" in out
    assert "- pairs: 4; candidate keys: 4; visible anonymously: 3" in out
    assert "- comments missing from search responses (total - returned): 1" in out

    lines = data.gold.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 4
    # The file keeps the format the old scripts wrote: default separators, Hangul unescaped.
    assert lines[0].startswith('{"duplicate": "CBRD-100", "candidate": "CBRD-90", "duplicate_created": ')
    assert '"duplicate_summary": "Vacuum 오류 on partition"' in lines[0]
    assert read_jsonl(data.gold, GoldPair) == gold_pairs


def test_gold_pair_rejects_unknown_fields(gold_pairs):
    row = gold_pairs[0].model_dump()
    GoldPair.model_validate(row)
    with pytest.raises(ValueError, match="extra_forbidden"):
        GoldPair.model_validate({**row, "surprise": 1})


def _raw_v2_issue(key, created, summary, resolution=None, status="Open", links=(), comments=()):
    return {
        "key": key,
        "fields": {
            "summary": summary,
            "created": created,
            "issuetype": {"name": "Bug"},
            "status": {"name": status},
            "resolution": {"name": resolution} if resolution else None,
            "issuelinks": list(links),
            "comment": {"total": len(comments), "comments": [{"body": c} for c in comments]},
        },
    }


def _dup_link(other_key, outward=True):
    side = "outwardIssue" if outward else "inwardIssue"
    return {
        "type": {"name": "Duplicate", "inward": "is duplicated by", "outward": "duplicates"},
        side: {"key": other_key},
    }


def _rel_link(other_key):
    return {
        "type": {"name": "Relates", "inward": "relates to", "outward": "relates to"},
        "outwardIssue": {"key": other_key},
    }


def test_collect_v2_pairs_adds_non_duplicate_links_without_reciprocals():
    dups = [
        _raw_v2_issue(
            "CBRD-100",
            "2024-03-05T10:00:00.000+0900",
            "dup issue",
            resolution="Duplicate",
            status="Closed",
            links=[_dup_link("CBRD-90", outward=True)],
        )
    ]
    all_issues = [
        # Reciprocal side of CBRD-100's link (non-Duplicate resolved): must NOT create a reversed pair.
        _raw_v2_issue(
            "CBRD-90",
            "2024-03-01T10:00:00.000+0900",
            "orig issue",
            resolution="Fixed",
            status="Closed",
            links=[_dup_link("CBRD-100", outward=False), _rel_link("CBRD-50")],
        ),
        # Open/Analysis pair with bidirectional Duplicate links: later-created becomes duplicate.
        _raw_v2_issue(
            "CBRD-200",
            "2025-01-01T10:00:00.000+0900",
            "earlier analysis issue",
            status="Analysis",
            links=[_dup_link("CBRD-210", outward=False)],
        ),
        _raw_v2_issue(
            "CBRD-210",
            "2025-01-05T10:00:00.000+0900",
            "나중 오픈 이슈",
            status="Open",
            links=[
                _dup_link("CBRD-200", outward=True),
                _dup_link("CUBRIDQA-10", outward=True),
            ],
        ),
        # Link to invisible CBRD-9999 from a non-Duplicate issue.
        _raw_v2_issue(
            "CBRD-300",
            "2025-02-01T10:00:00.000+0900",
            "links hidden issue",
            status="Open",
            links=[_dup_link("CBRD-9999", outward=True)],
        ),
        dups[0],
    ]
    rows, extra, non_dup_linked = gold.collect_v2_pairs(dups, all_issues)
    assert non_dup_linked == 4
    assert [(r.duplicate, r.candidate) for r in rows] == [
        ("CBRD-100", "CBRD-90"),
        ("CBRD-210", "CBRD-200"),
        ("CBRD-300", "CBRD-9999"),
    ]
    assert [(r.duplicate, r.candidate) for r in extra] == [
        ("CBRD-210", "CBRD-200"),
        ("CBRD-300", "CBRD-9999"),
    ]
    open_pair, hidden_pair = extra
    assert open_pair.provenance == "duplicate_link"
    assert open_pair.candidate_before_duplicate is True
    assert open_pair.duplicate_summary_hangul is True
    assert open_pair.candidate_summary_hangul is False
    assert open_pair.candidate_resolution is None
    assert open_pair.links[0].label == "duplicates"
    assert hidden_pair.candidate_visible is False
    assert hidden_pair.candidate_before_duplicate is None


class FakeV2Client:
    network = 0
    cache = 0

    def __init__(self, dups, all_issues, missing=()):
        self.dups = dups
        self.all_issues = all_issues
        self.missing = list(missing)

    def search_all(self, jql, fields, page=1000, **params):
        if jql == gold.DUP_JQL:
            return self.dups
        if jql == gold.ALL_LINKS_JQL:
            return self.all_issues
        assert params == {"validateQuery": "false"}
        return self.missing


def test_run_v2_writes_gold_v2_without_touching_gold_v1(tmp_path, capsys, monkeypatch):
    monkeypatch.chdir(tmp_path)
    data = DataDir(Path("data"))
    data.gold.parent.mkdir(parents=True, exist_ok=True)
    data.gold.write_text("keep-v1\n", encoding="utf-8")

    dups = [
        _raw_v2_issue(
            "CBRD-100",
            "2024-03-05T10:00:00.000+0900",
            "dup issue",
            resolution="Duplicate",
            status="Closed",
            links=[_dup_link("CBRD-90", outward=True)],
        )
    ]
    all_issues = [
        _raw_v2_issue(
            "CBRD-90",
            "2024-03-01T10:00:00.000+0900",
            "orig issue",
            resolution="Fixed",
            status="Closed",
            links=[_dup_link("CBRD-100", outward=False)],
        ),
        _raw_v2_issue(
            "CBRD-200",
            "2025-01-01T10:00:00.000+0900",
            "open a",
            status="Open",
            links=[_dup_link("CBRD-210", outward=False)],
        ),
        _raw_v2_issue(
            "CBRD-210",
            "2025-01-05T10:00:00.000+0900",
            "open b",
            status="Open",
            links=[_dup_link("CBRD-200", outward=True)],
        ),
        dups[0],
    ]
    gold.run_v2(FakeV2Client(dups, all_issues), data)
    out = capsys.readouterr().out
    assert out.startswith("# Gold pairs v2 written to data/gold-pairs-v2.jsonl\n")
    assert "- non-Duplicate issues with CBRD Duplicate link: 3; additional pairs: 1" in out
    assert "- total v2 pairs: 2;" in out
    assert data.gold.read_text(encoding="utf-8") == "keep-v1\n"
    written = read_jsonl(data.root / gold.GOLD_V2_NAME, GoldPair)
    assert [(p.duplicate, p.candidate) for p in written] == [("CBRD-100", "CBRD-90"), ("CBRD-210", "CBRD-200")]
