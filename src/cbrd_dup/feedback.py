"""Local duplicate-check feedback store and regression evaluator."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict

from cbrd_dup import evaluate, find
from cbrd_dup.corpus import Issue
from cbrd_dup.index import Index, default_index_dir
from cbrd_dup.jira import KST
from cbrd_dup.search import Searcher
from cbrd_dup.store import read_jsonl, write_text_atomic
from cbrd_dup.sweep import parse_timestamp

SCHEMA = "cubrid-jira-dup/feedback-eval/1"
Verdict = Literal["duplicate", "related", "unrelated", "missed"]
VERDICTS: tuple[Verdict, ...] = ("duplicate", "related", "unrelated", "missed")
CHANNELS = ("L", "D", "T", "TD", "S")
EVAL_K = 20


class FeedbackEntry(BaseModel):
    """One recorded real-world duplicate-check case stored locally."""

    model_config = ConfigDict(extra="forbid")

    schema_version: int = 1
    id: str
    recorded_at: datetime
    source_kind: Literal["draft", "key", "title"]
    source_key: str | None = None
    title: str
    body: str
    candidate_key: str
    verdict: Verdict
    observed_rank: int | None = None
    note: str = ""
    draft_path: str | None = None


def default_feedback_path(index_dir: Path | None = None) -> Path:
    """Return the private local feedback JSONL path alongside the index."""
    return (index_dir or default_index_dir()) / "feedback.jsonl"


def normalize_candidate_key(raw: str) -> str:
    """Normalize a CBRD issue key or JIRA browse URL to `CBRD-<n>`."""
    text = raw.strip()
    if not text:
        raise find.InputError("candidate key cannot be empty")
    if match := find.BROWSE_URL.fullmatch(text):
        text = match.group(1)
    if cbrd := find.ISSUE_KEY.fullmatch(text):
        return f"CBRD-{int(cbrd.group(1))}"
    if other := find.OTHER_KEY.fullmatch(text):
        raise find.other_project_error(text.upper(), other.group(1).upper())
    raise find.InputError(f"{raw!r} is neither a CBRD issue key such as CBRD-12345 nor a JIRA browse URL")


def entry_id_for(source_kind: str, source_key: str | None, title: str, body: str, candidate_key: str) -> str:
    """Return a stable 12-char digest for deduplicating re-recorded feedback cases."""
    text_digest = hashlib.sha256(f"{title}\n\n{body}".encode()).hexdigest()
    payload = "\0".join((source_kind, source_key or "", text_digest, candidate_key))
    return hashlib.sha256(payload.encode()).hexdigest()[:12]


def load_entries(path: Path) -> list[FeedbackEntry]:
    """Load feedback entries from JSONL, returning [] if the file does not exist."""
    if not path.exists():
        return []
    return read_jsonl(path, FeedbackEntry)


def save_entries(path: Path, entries: Sequence[FeedbackEntry]) -> None:
    """Atomically write feedback entries as JSONL."""
    lines = [json.dumps(entry.model_dump(mode="json"), ensure_ascii=False) for entry in entries]
    content = ("\n".join(lines) + "\n") if lines else ""
    write_text_atomic(path, content)


def upsert_entry(path: Path, entry: FeedbackEntry) -> tuple[FeedbackEntry, bool]:
    """Insert or update an entry with the same id in place. Returns (entry, created)."""
    entries = load_entries(path)
    for idx, existing in enumerate(entries):
        if existing.id == entry.id:
            entries[idx] = entry
            save_entries(path, entries)
            return entry, False
    entries.append(entry)
    save_entries(path, entries)
    return entry, True


def remove_entry(path: Path, entry_id: str) -> FeedbackEntry:
    """Remove an entry by exact id or unique id prefix."""
    entries = load_entries(path)
    needle = entry_id.strip().lower()
    if not needle:
        raise find.InputError("entry id cannot be empty")
    exact = [i for i, item in enumerate(entries) if item.id.lower() == needle]
    matches = exact or [i for i, item in enumerate(entries) if item.id.lower().startswith(needle)]
    if not matches:
        raise find.InputError(f"no feedback entry matching {entry_id!r}")
    if len(matches) > 1:
        ids = ", ".join(entries[i].id for i in matches[:5])
        raise find.InputError(f"ambiguous id prefix {entry_id!r}; matches {ids}")
    removed = entries.pop(matches[0])
    save_entries(path, entries)
    return removed


def make_entry(
    *,
    source: str | None,
    title: str | None,
    stdin: Callable[[], str],
    max_chars: int,
    match: str,
    verdict: Verdict,
    note: str = "",
    observed_rank: int | None = None,
    at: str | datetime | None = None,
    index_loader: Callable[[], Index] | None = None,
    clock: Callable[[], datetime] = lambda: datetime.now().astimezone(),
) -> FeedbackEntry:
    """Build a FeedbackEntry from CLI-style source arguments."""
    parsed = find.parse_source(source, title, stdin, max_chars)
    candidate_key = normalize_candidate_key(match)
    draft_path = Path(source).name if parsed.kind == "draft" and source is not None else None

    resolved_title, resolved_body, source_key = parsed.title, parsed.body, parsed.key
    issue_created: datetime | None = None
    if parsed.kind == "key":
        if source_key == candidate_key:
            raise find.InputError(f"source key and --match cannot both be {candidate_key}")
        if index_loader is None:
            raise find.InputError("an index is required when recording feedback from an issue key")
        with index_loader() as index:
            if not index.exists():
                raise find.InputError(f"no index in {index.root}; run `cubrid-jira-dup sync` first")
            found = index.issues([source_key])
            if not found:
                raise find.InputError(f"{source_key} is not in the index")
            resolved_title = found[0].summary
            resolved_body = found[0].description
            issue_created = found[0].created

    if at is None:
        recorded_at = issue_created if issue_created is not None else clock()
    elif isinstance(at, str):
        recorded_at = parse_timestamp(at)
    else:
        recorded_at = at
    if recorded_at.tzinfo is None:
        recorded_at = recorded_at.replace(tzinfo=KST)

    eid = entry_id_for(parsed.kind, source_key, resolved_title, resolved_body, candidate_key)
    return FeedbackEntry(
        id=eid,
        recorded_at=recorded_at,
        source_kind=parsed.kind,
        source_key=source_key,
        title=resolved_title,
        body=resolved_body,
        candidate_key=candidate_key,
        verdict=verdict,
        observed_rank=observed_rank,
        note=note.strip(),
        draft_path=draft_path,
    )


def evaluate_feedback(
    searcher: Searcher,
    entries: Sequence[FeedbackEntry],
    issues: Mapping[str, Issue],
    mask: Callable[[str], str],
    *,
    mask_name: str = "identifiers",
    k: int = EVAL_K,
    use_recency: bool = True,
) -> dict:
    """Re-rank each feedback entry before its recorded_at and summarize by verdict role."""
    results: list[dict] = []
    counts: dict[str, dict[str, int]] = {
        v: {"total": 0, "evaluated": 0, "skipped": 0, "hit10": 0, "hit20": 0} for v in VERDICTS
    }
    regressions: list[str] = []

    for entry in entries:
        counts[entry.verdict]["total"] += 1
        cand = issues.get(entry.candidate_key)
        if cand is None:
            counts[entry.verdict]["skipped"] += 1
            results.append(
                {
                    "id": entry.id,
                    "verdict": entry.verdict,
                    "source_kind": entry.source_kind,
                    "source_key": entry.source_key,
                    "candidate_key": entry.candidate_key,
                    "recorded_at": entry.recorded_at.isoformat(),
                    "title": entry.title,
                    "observed_rank": entry.observed_rank,
                    "status": "skipped",
                    "reason": "candidate not in index",
                    "rank": None,
                    "in_top10": False,
                    "in_top20": False,
                    "channel_ranks": {},
                }
            )
            continue

        recorded_at = entry.recorded_at.replace(tzinfo=KST) if entry.recorded_at.tzinfo is None else entry.recorded_at
        if cand.created >= recorded_at:
            counts[entry.verdict]["skipped"] += 1
            results.append(
                {
                    "id": entry.id,
                    "verdict": entry.verdict,
                    "source_kind": entry.source_kind,
                    "source_key": entry.source_key,
                    "candidate_key": entry.candidate_key,
                    "recorded_at": recorded_at.isoformat(),
                    "title": entry.title,
                    "observed_rank": entry.observed_rank,
                    "status": "skipped",
                    "reason": "candidate created at or after recorded_at",
                    "rank": None,
                    "in_top10": False,
                    "in_top20": False,
                    "channel_ranks": {},
                }
            )
            continue

        query = evaluate.Query(mask(entry.title), mask(entry.body), before=recorded_at, exclude=entry.source_key)
        ranking = searcher.rank(query, k, use_recency=use_recency)
        evaluate.check_cutoff(entry.source_key or entry.id, query, ranking.keys, issues)
        rank = ranking.keys.index(entry.candidate_key) + 1 if entry.candidate_key in ranking.keys else None
        in_top10 = rank is not None and rank <= 10
        in_top20 = rank is not None and rank <= 20
        channel_ranks = {ch: ranking.channel_ranks.get(ch, {}).get(entry.candidate_key) for ch in CHANNELS}

        counts[entry.verdict]["evaluated"] += 1
        counts[entry.verdict]["hit10"] += int(in_top10)
        counts[entry.verdict]["hit20"] += int(in_top20)
        if entry.verdict == "duplicate" and not in_top10:
            regressions.append(entry.id)

        results.append(
            {
                "id": entry.id,
                "verdict": entry.verdict,
                "source_kind": entry.source_kind,
                "source_key": entry.source_key,
                "candidate_key": entry.candidate_key,
                "recorded_at": recorded_at.isoformat(),
                "title": entry.title,
                "observed_rank": entry.observed_rank,
                "status": "evaluated",
                "reason": None,
                "rank": rank,
                "in_top10": in_top10,
                "in_top20": in_top20,
                "channel_ranks": channel_ranks,
            }
        )

    summary = {
        "total": len(entries),
        "duplicate": {
            "evaluated": counts["duplicate"]["evaluated"],
            "skipped": counts["duplicate"]["skipped"],
            "hit10": counts["duplicate"]["hit10"],
            "hit20": counts["duplicate"]["hit20"],
            "regressions": regressions,
        },
        "missed": {
            "evaluated": counts["missed"]["evaluated"],
            "skipped": counts["missed"]["skipped"],
            "recovered10": counts["missed"]["hit10"],
            "recovered20": counts["missed"]["hit20"],
        },
        "related": {
            "evaluated": counts["related"]["evaluated"],
            "skipped": counts["related"]["skipped"],
            "hit10": counts["related"]["hit10"],
            "hit20": counts["related"]["hit20"],
        },
        "unrelated": {
            "evaluated": counts["unrelated"]["evaluated"],
            "skipped": counts["unrelated"]["skipped"],
            "in_top10": counts["unrelated"]["hit10"],
            "in_top20": counts["unrelated"]["hit20"],
        },
    }
    config = searcher.config | ({"recency": 0.0} if not use_recency else {}) | {"mask": mask_name}
    return {
        "schema": SCHEMA,
        "method": {"name": searcher.method.name, "config": config},
        "mask": mask_name,
        "k": k,
        "summary": summary,
        "entries": results,
    }


def list_report(entries: Sequence[FeedbackEntry], path: Path) -> str:
    """Format recorded feedback entries for terminal inspection."""
    if not entries:
        return f"No feedback entries in {path}.\n"
    lines = [f"Feedback entries in {path} ({len(entries)}):"]
    for item in entries:
        src = item.source_key or item.draft_path or item.source_kind
        rank_txt = f" obs@{item.observed_rank}" if item.observed_rank is not None else ""
        note_txt = f" — {item.note}" if item.note else ""
        lines.append(
            f"- {item.id} [{item.verdict}{rank_txt}] {src} -> {item.candidate_key}"
            f" ({item.recorded_at.isoformat()[:19]}) {item.title}{note_txt}"
        )
    return "\n".join(lines) + "\n"


def eval_report(document: dict, path: Path) -> str:
    """Format feedback evaluation results as a Markdown summary and table."""
    summary = document["summary"]
    dup = summary["duplicate"]
    missed = summary["missed"]
    rel = summary["related"]
    unrel = summary["unrelated"]

    lines = [
        f"# Feedback evaluation ({document['method']['name']}, mask {document['mask']})",
        "",
        f"Source: {path} ({summary['total']} entries)",
        "",
        "## Summary by role",
        "",
        f"- `duplicate` (regression guard): top-10 {dup['hit10']}/{dup['evaluated']},"
        f" top-20 {dup['hit20']}/{dup['evaluated']} (skipped {dup['skipped']},"
        f" regressions {len(dup['regressions'])})",
        f"- `missed` (recovery): top-10 {missed['recovered10']}/{missed['evaluated']},"
        f" top-20 {missed['recovered20']}/{missed['evaluated']} (skipped {missed['skipped']})",
        f"- `related`: top-10 {rel['hit10']}/{rel['evaluated']},"
        f" top-20 {rel['hit20']}/{rel['evaluated']} (skipped {rel['skipped']})",
        f"- `unrelated` (false positives): in top-10 {unrel['in_top10']}/{unrel['evaluated']},"
        f" in top-20 {unrel['in_top20']}/{unrel['evaluated']} (skipped {unrel['skipped']})",
        "",
        "| id | verdict | source | candidate | rank | status | L | D | T | TD | S | title |",
        "|---|---|---|---|---:|---|---:|---:|---:|---:|---:|---|",
    ]
    for item in document["entries"]:
        src = item["source_key"] or item["source_kind"]
        rank_str = str(item["rank"]) if item["rank"] is not None else "-"
        if item["status"] == "skipped":
            status_str = f"SKIP ({item['reason']})"
        elif item["verdict"] == "duplicate" and not item["in_top10"]:
            status_str = "REGRESSION"
        elif item["verdict"] == "unrelated" and item["in_top10"]:
            status_str = "FP@10"
        else:
            status_str = "OK"
        ch = item["channel_ranks"]
        ch_cells = [str(ch.get(name)) if ch.get(name) is not None else "-" for name in CHANNELS]
        title = item["title"].replace("|", "\\|")
        lines.append(
            f"| {item['id']} | {item['verdict']} | {src} | {item['candidate_key']} | {rank_str} |"
            f" {status_str} | {' | '.join(ch_cells)} | {title} |"
        )
    return "\n".join(lines) + "\n"
