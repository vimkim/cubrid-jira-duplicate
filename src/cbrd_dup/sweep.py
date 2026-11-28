"""Post-registration sweep (FR-7): check all issues created in a time window."""

import time
from collections.abc import Callable
from dataclasses import replace
from datetime import datetime

from cbrd_dup.corpus import SyncResult
from cbrd_dup.embed import Embedder, EmbedError
from cbrd_dup.evaluate import Query
from cbrd_dup.find import CHANNEL_SIGNALS, FEW_PENDING, METHOD, InputError, shared
from cbrd_dup.index import Index
from cbrd_dup.jira import KST, JiraError, key_number
from cbrd_dup.search import DAY, Searcher
from cbrd_dup.text import error_codes, identifiers

SCHEMA = "cubrid-jira-dup/sweep/1"
CHECKPOINT_META = "sweep_checkpoint"

_CREATE_REPORTED = """
create table if not exists sweep_reported(
    pair_id text primary key,
    query_key text not null,
    candidate_key text not null,
    reported_at text not null
)
"""
_CREATE_RETRY = """
create table if not exists sweep_retry(
    key text primary key,
    reason text not null,
    queued_at text not null
)
"""


def parse_timestamp(value: str) -> datetime:
    """Parse YYYY-MM-DD, YYYY-MM-DD HH:MM, or ISO-8601; naive times default to KST (+0900)."""
    text = value.strip()
    if not text:
        raise InputError("timestamp cannot be empty")
    try:
        dt = datetime.fromisoformat(text)
    except ValueError as err:
        raise InputError(
            f"invalid timestamp {value!r}: expected YYYY-MM-DD, YYYY-MM-DD HH:MM, or ISO-8601"
        ) from err
    return dt.replace(tzinfo=KST) if dt.tzinfo is None else dt


def _coerce_timestamp(value: str | datetime) -> datetime:
    if isinstance(value, str):
        return parse_timestamp(value)
    return value.replace(tzinfo=KST) if value.tzinfo is None else value


def pair_id_of(a: str, b: str) -> str:
    """Return the undirected pair identifier ordered by numeric issue key."""
    lo, hi = (a, b) if key_number(a) < key_number(b) else (b, a)
    return f"{lo}:{hi}"


def _has_table(index: Index, name: str) -> bool:
    if not index.path.exists():
        return False
    row = index.db.execute("select 1 from sqlite_master where type = 'table' and name = ?", (name,)).fetchone()
    return row is not None


def get_checkpoint(index: Index) -> datetime | None:
    """Return the stored sweep checkpoint from index metadata, if any."""
    if not index.exists():
        return None
    row = index.db.execute("select value from meta where name = ?", (CHECKPOINT_META,)).fetchone()
    return datetime.fromisoformat(row[0]) if row else None


def get_reported_pairs(index: Index) -> set[str]:
    """Return all pair IDs already recorded in sweep_reported."""
    if not _has_table(index, "sweep_reported"):
        return set()
    return {row[0] for row in index.db.execute("select pair_id from sweep_reported")}


def get_retry_keys(index: Index) -> list[str]:
    """Return all issue keys currently queued in sweep_retry."""
    if not _has_table(index, "sweep_retry"):
        return []
    return [row[0] for row in index.db.execute("select key from sweep_retry")]


def _persist_state(
    index: Index,
    *,
    new_pairs: list[dict],
    failed_targets: list[tuple[str, str]],
    cleared_retry_keys: list[str],
    next_checkpoint: datetime | None,
    persist_reported: bool,
    reported_at: str,
) -> None:
    with index.db:
        index.db.execute(_CREATE_REPORTED)
        index.db.execute(_CREATE_RETRY)
        for key, reason in failed_targets:
            index.db.execute(
                "insert or replace into sweep_retry(key, reason, queued_at) values (?, ?, ?)",
                (key, reason, reported_at),
            )
        if persist_reported:
            for pair in new_pairs:
                index.db.execute(
                    "insert or ignore into sweep_reported(pair_id, query_key, candidate_key, reported_at)"
                    " values (?, ?, ?, ?)",
                    (pair["pair_id"], pair["query_key"], pair["candidate_key"], reported_at),
                )
            for key in cleared_retry_keys:
                index.db.execute("delete from sweep_retry where key = ?", (key,))
        if next_checkpoint is not None:
            index.db.execute(
                "insert or replace into meta(name, value) values (?, ?)",
                (CHECKPOINT_META, next_checkpoint.isoformat()),
            )


def sweep(
    index: Index,
    *,
    since: str | datetime | None,
    until: str | datetime | None,
    k: int,
    sync: Callable[[], SyncResult] | None,
    embedder: Callable[[], Embedder],
    query_embedder: Callable[[], Embedder],
    clock: Callable[[], datetime],
    progress: Callable[[str], None],
    dry_run: bool = False,
    no_recency: bool = False,
    on_report: Callable[[dict], None] | None = None,
) -> dict:
    """Run post-registration sweep over [window_start, window_end) plus queued retry issues."""
    started_at = clock()
    started = time.perf_counter()

    window_end = started_at if until is None else _coerce_timestamp(until)
    previous_checkpoint = get_checkpoint(index)
    if since is not None:
        window_start = _coerce_timestamp(since)
    elif previous_checkpoint is not None:
        window_start = previous_checkpoint
    else:
        raise InputError("no previous sweep checkpoint; pass --since for the first run")

    if window_start >= window_end:
        raise InputError(
            f"window start ({window_start.isoformat()}) must be earlier than window end ({window_end.isoformat()})"
        )

    errors: list[str] = []
    sync_failed = False
    if sync is not None:
        if not index.exists():
            progress(f"no index in {index.root}; copying every CBRD issue (first run, a few minutes)")
        try:
            result = sync()
            if result.state.errors or not result.state.complete:
                errors += result.state.errors or ["the sync was incomplete"]
                sync_failed = True
        except JiraError as err:
            if not index.exists():
                raise InputError(f"sync failed and there is no index to search: {err}") from err
            errors.append(f"sync failed, searched the existing index: {err}")
            sync_failed = True
    elif not index.exists():
        raise InputError(f"no index in {index.root}; run `cubrid-jira-dup sync` first")

    state = index.state()
    assert state is not None
    if not state.complete and sync is None:
        errors += state.errors or ["the last sync was incomplete"]
        sync_failed = True

    query_model: Embedder | None = None
    if pending := index.pending():
        progress(f"embedding {pending} new texts")
        if pending > FEW_PENDING:
            index.embed_pending(embedder(), progress)
        else:
            query_model = query_embedder()
            index.embed_pending(query_model, progress)
    synced = time.perf_counter()

    all_issues = index.issues()
    by_key = {item.key: item for item in all_issues}
    window_keys = {item.key for item in all_issues if window_start <= item.created < window_end}
    stored_retry = get_retry_keys(index)
    retried_keys = sorted((key for key in stored_retry if key in by_key), key=key_number)
    dropped_retry_keys = [key for key in stored_retry if key not in by_key]
    targets = sorted((by_key[key] for key in window_keys | set(retried_keys)), key=lambda item: key_number(item.key))

    method = replace(METHOD, recency=0.0) if no_recency else METHOD
    already_reported = get_reported_pairs(index)
    embed_ms = 0.0
    search_ms = 0.0
    seen_pairs: dict[str, dict] = {}
    suppressed_ids: set[str] = set()
    failed_targets: list[tuple[str, str]] = []
    succeeded_keys: set[str] = set()

    current_time = window_end
    if targets:
        if query_model is None:
            query_model = query_embedder()
        searcher: Searcher | None = Searcher(index, method, query_model, clock=lambda: current_time)
        method_config = searcher.config
    else:
        searcher = None
        method_config = method.config(query_model.model_id if query_model else index.model())
    loaded = time.perf_counter()

    cand_ids_cache: dict[str, list[str]] = {}
    cand_err_cache: dict[str, list[str]] = {}

    for item in targets:
        assert searcher is not None
        current_time = item.created
        query = Query(item.summary, item.description, None, item.key)
        try:
            ranking = searcher.rank(query, k)
        except (EmbedError, RuntimeError, ValueError) as err:
            failed_targets.append((item.key, str(err)))
            errors.append(f"{item.key}: {err}")
            continue

        succeeded_keys.add(item.key)
        embed_ms += ranking.timings_ms.get("embed", 0.0)
        search_ms += ranking.timings_ms.get("search", 0.0)
        query_text = f"{item.summary}\n\n{item.description}"
        q_ids = identifiers(query_text)
        q_errs = error_codes(query_text)

        for rank, cand_key in enumerate(ranking.keys, 1):
            pid = pair_id_of(item.key, cand_key)
            if pid in already_reported:
                suppressed_ids.add(pid)
                continue
            if pid in seen_pairs and seen_pairs[pid]["rank"] <= rank:
                continue
            cand = by_key[cand_key]
            if cand_key not in cand_ids_cache:
                cand_text = "\n\n".join([cand.summary, cand.description, *(c.body for c in cand.comments)])
                cand_ids_cache[cand_key] = identifiers(cand_text)
                cand_err_cache[cand_key] = error_codes(cand_text)
            signals: dict = {
                name: ranking.channel_ranks.get(ch, {}).get(cand.key) for ch, name in CHANNEL_SIGNALS.items()
            }
            signals |= {
                "created_days_before": round((item.created - cand.created).total_seconds() / DAY, 1) + 0.0,
                "shared_identifiers": shared(q_ids, cand_ids_cache[cand_key]),
                "shared_error_codes": shared(q_errs, cand_err_cache[cand_key]),
            }
            seen_pairs[pid] = {
                "pair_id": pid,
                "query_key": item.key,
                "candidate_key": cand.key,
                "query_created": item.created.isoformat(),
                "candidate_created": cand.created.isoformat(),
                "query_summary": item.summary,
                "candidate_summary": cand.summary,
                "rank": rank,
                "url_query": f"https://jira.cubrid.org/browse/{item.key}",
                "url_candidate": f"https://jira.cubrid.org/browse/{cand.key}",
                "signals": signals,
            }

    pairs = sorted(
        seen_pairs.values(),
        key=lambda p: (key_number(p["query_key"]), p["rank"], key_number(p["candidate_key"])),
    )

    complete = not errors
    checkpoint_advanced = (not dry_run) and (sync is not None) and complete
    next_checkpoint = window_end if checkpoint_advanced else previous_checkpoint
    finished = time.perf_counter()
    finished_at = clock()

    document = {
        "schema": SCHEMA,
        "window": {"start": window_start.isoformat(), "end": window_end.isoformat()},
        "started_at": started_at.isoformat(),
        "finished_at": finished_at.isoformat(),
        "complete": complete,
        "dry_run": dry_run,
        "errors": errors,
        "checkpoint": {
            "previous": previous_checkpoint.isoformat() if previous_checkpoint else None,
            "next": next_checkpoint.isoformat() if next_checkpoint else None,
            "advanced": checkpoint_advanced,
        },
        "targets": {
            "count": len(targets),
            "keys": [item.key for item in targets],
            "retried_keys": retried_keys,
        },
        "pairs": pairs,
        "suppressed_reported": len(suppressed_ids),
        "retry_queued": [key for key, _ in failed_targets],
        "method": {"name": method.name, "config": method_config},
        "index": {
            "path": str(index.root),
            "issues": state.issues,
            "synced_at": state.synced_at.isoformat() if state.synced_at else None,
            "last_sync_attempt": attempt.isoformat() if (attempt := index.attempted_at()) else None,
            "complete": state.complete,
        },
        "timings_ms": {
            "sync": round((synced - started) * 1000, 1),
            "load": round((loaded - synced) * 1000, 1),
            "embed": round(embed_ms, 1),
            "search": round(search_ms, 1),
            "total": round((finished - started) * 1000, 1),
        },
    }

    if on_report is not None:
        on_report(document)

    if not dry_run:
        cleared_retry = [key for key in retried_keys if key in succeeded_keys] + dropped_retry_keys
        _persist_state(
            index,
            new_pairs=pairs,
            failed_targets=failed_targets,
            cleared_retry_keys=cleared_retry,
            next_checkpoint=window_end if checkpoint_advanced else None,
            persist_reported=not sync_failed,
            reported_at=finished_at.isoformat(),
        )

    return document


def text_report(document: dict) -> str:
    """Format a sweep result document as a human-readable report."""
    window = document["window"]
    targets = document["targets"]
    pairs = document["pairs"]
    cp = document["checkpoint"]
    status = "complete" if document["complete"] else "INCOMPLETE"
    dry = ", dry-run" if document["dry_run"] else ""
    lines = [
        f"Sweep [{window['start']} .. {window['end']}) ({targets['count']} targets, {len(pairs)} pairs, {status}{dry})",
        f"Checkpoint: {cp['previous'] or 'none'} -> {cp['next'] or 'none'}"
        f" ({'advanced' if cp['advanced'] else 'unchanged'})",
    ]
    if targets["retried_keys"]:
        lines.append(f"Retried: {', '.join(targets['retried_keys'])}")
    if document["suppressed_reported"]:
        lines.append(f"Suppressed already reported: {document['suppressed_reported']}")
    if document["retry_queued"]:
        lines.append(f"Queued for retry: {', '.join(document['retry_queued'])}")
    if not pairs:
        lines.append("No candidate pairs.")
    for idx, p in enumerate(pairs, 1):
        s = p["signals"]
        ranks = ", ".join(f"{name.removesuffix('_rank')} {s[name] or '-'}" for name in CHANNEL_SIGNALS.values())
        extra = "".join(
            f"; {label} {', '.join(s[field])}"
            for field, label in (("shared_identifiers", "identifiers"), ("shared_error_codes", "error codes"))
            if s[field]
        )
        lines += [
            "",
            f"{idx}. [{p['pair_id']}] (rank {p['rank']}) {p['query_key']} -> {p['candidate_key']}",
            f"   query:     {p['query_key']} ({p['query_created']}) {p['query_summary']}",
            f"              {p['url_query']}",
            f"   candidate: {p['candidate_key']} ({p['candidate_created']}) {p['candidate_summary']}",
            f"              {p['url_candidate']}",
            f"   signals:   {ranks}{extra}",
        ]
    return "\n".join(lines) + "\n"
