"""The `cubrid-jira-dup` command line."""

import json
import sqlite3
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated

import typer

from cbrd_dup import corpus, evaluate, feedback, find, search, sweep
from cbrd_dup.embed import QUERY_THREADS, Embedder, EmbedError, FastEmbedder, default_threads, query_threads
from cbrd_dup.index import Index, default_index_dir
from cbrd_dup.jira import JiraClient, JiraError
from cbrd_dup.measure import baseline as baseline_measure
from cbrd_dup.measure import corpus as corpus_measure
from cbrd_dup.measure import gold as gold_measure
from cbrd_dup.measure import gold_stats as gold_stats_measure
from cbrd_dup.measure import probe as probe_measure
from cbrd_dup.measure import volume as volume_measure
from cbrd_dup.models import BaselineResult, GoldPair
from cbrd_dup.store import DataDir, read_jsonl, write_text_atomic

app = typer.Typer(
    add_completion=False,
    no_args_is_help=True,
    help="Duplicate-issue checker for the CBRD JIRA project (CBRD-27978).",
)
measure = typer.Typer(
    no_args_is_help=True,
    help="Reproduce the measurements behind docs/evidence.md. All reads are anonymous and cached.",
)
app.add_typer(measure, name="measure")
eval_app = typer.Typer(no_args_is_help=True, help="Measure search methods offline against the gold pairs.")
app.add_typer(eval_app, name="eval")
feedback_app = typer.Typer(
    no_args_is_help=True,
    help="Record and inspect local duplicate-check feedback (stored privately in the index directory).",
)
app.add_typer(feedback_app, name="feedback")

DataDirOption = Annotated[
    Path,
    typer.Option("--data-dir", help="Directory holding the JSONL files and the raw response cache (raw/)."),
]
IndexDirOption = Annotated[
    Path | None,
    typer.Option(
        "--index-dir",
        help="Directory of the local index and model (default: $CUBRID_JIRA_DUP_HOME, else ~/.cache/cubrid-jira-dup).",
    ),
]
ThreadsOption = Annotated[
    int | None,
    typer.Option("--threads", min=1, help="CPU threads for embedding (default: half the logical CPUs)."),
]
FindThreadsOption = Annotated[
    int | None,
    typer.Option(
        "--threads",
        min=1,
        help="CPU threads for embedding new issue texts (default: half the logical CPUs);"
        f" the query itself uses at most {QUERY_THREADS}.",
    ),
]
RefreshOption = Annotated[bool, typer.Option("--refresh", help="Ignore cached responses and ask JIRA again.")]


@contextmanager
def jira_session(data_dir: Path, refresh: bool) -> Iterator[tuple[JiraClient, DataDir]]:
    data = DataDir(data_dir)
    try:
        with JiraClient(data.raw, refresh=refresh) as client:
            yield client, data
    except JiraError as err:
        typer.echo(f"error: {err}", err=True)
        raise typer.Exit(1) from err


def jira_client(cache_dir: Path | None = None) -> JiraClient:
    return JiraClient(cache_dir, refresh=True)


def make_embedder(index: Index, threads: int | None) -> Embedder:
    return FastEmbedder(index.models, threads or default_threads())


def progress(message: str) -> None:
    typer.echo(message, err=True)


def now_clock() -> datetime:
    return datetime.now().astimezone()


def require_gold(data: DataDir) -> None:
    if not data.gold.exists():
        typer.echo(f"error: {data.gold} not found; run `cubrid-jira-dup measure gold` first.", err=True)
        raise typer.Exit(1)


@measure.command("corpus")
def corpus_command(data_dir: DataDirOption = Path("data"), refresh: RefreshOption = False) -> None:
    """Corpus size, creation rate, labeled duplicates, language and size."""
    with jira_session(data_dir, refresh) as (client, _):
        corpus_measure.run(client)


@measure.command("gold")
def gold_command(data_dir: DataDirOption = Path("data"), refresh: RefreshOption = False) -> None:
    """Build data/gold-pairs.jsonl from issues resolved as Duplicate."""
    with jira_session(data_dir, refresh) as (client, data):
        gold_measure.run(client, data)


@measure.command("gold-v2")
def gold_v2_command(data_dir: DataDirOption = Path("data"), refresh: RefreshOption = False) -> None:
    """Build data/gold-pairs-v2.jsonl adding Duplicate-linked pairs from non-Duplicate issues."""
    with jira_session(data_dir, refresh) as (client, data):
        gold_measure.run_v2(client, data)


@measure.command("probe")
def probe_command(data_dir: DataDirOption = Path("data"), refresh: RefreshOption = False) -> None:
    """Probe how JIRA evaluates and orders `text ~` searches."""
    with jira_session(data_dir, refresh) as (client, _):
        probe_measure.run(client)


@measure.command("baseline")
def baseline_command(data_dir: DataDirOption = Path("data"), refresh: RefreshOption = False) -> None:
    """Rank the gold candidates in today's JQL text search; writes data/baseline-results.jsonl."""
    require_gold(DataDir(data_dir))
    with jira_session(data_dir, refresh) as (client, data):
        baseline_measure.run(client, data)


@measure.command("gold-stats")
def gold_stats_command(data_dir: DataDirOption = Path("data")) -> None:
    """Time gap and language mix of the gold pairs (offline)."""
    data = DataDir(data_dir)
    require_gold(data)
    gold_stats_measure.run(data)


@measure.command("volume")
def volume_command(
    data_dir: DataDirOption = Path("data"),
    refresh: RefreshOption = False,
    now: Annotated[
        datetime | None,
        typer.Option(
            parser=volume_measure.parse_now,
            metavar="YYYY-MM-DD HH:MM",
            help="Reference time in +0900. Fix it so a rerun reuses the cache (default: now).",
        ),
    ] = None,
) -> None:
    """Issues per day, the AI-Generated Context template share, and issues per month."""
    with jira_session(data_dir, refresh) as (client, _):
        volume_measure.run(client, now or volume_measure.current_minute())


@app.command("sync")
def sync_command(
    index_dir: IndexDirOption = None,
    full: Annotated[
        bool, typer.Option("--full", help="Refetch every issue and drop the ones JIRA no longer shows.")
    ] = False,
    prune: Annotated[
        bool, typer.Option("--prune", help="Drop local issues that JIRA no longer returns (ignored with --full).")
    ] = False,
    threads: ThreadsOption = None,
) -> None:
    """Copy the CBRD issues and comments into the local index (anonymous reads), then embed new text."""
    clock = time.perf_counter()
    pruned = 0
    prune_errors: list[str] = []
    with Index(index_dir or default_index_dir()) as index:
        try:
            with jira_client(None) as client:
                state, fetched, changed = corpus.sync(client, index, datetime.now(UTC), full)
                if prune and not full:
                    pruned, prune_errors = corpus.prune(client, index)
                    if pruned:
                        state = index.state()
            fetched_s = time.perf_counter() - clock
            embedded = index.embed_pending(make_embedder(index, threads), progress)
        except JiraError as err:
            typer.echo(f"error: {err}", err=True)
            raise typer.Exit(1) from err
        except (sqlite3.OperationalError, EmbedError) as err:
            typer.echo(f"error: {err}", err=True)
            raise typer.Exit(2) from err
        complete = state.complete and not prune_errors
        typer.echo(f"index: {index.root}")
        typer.echo(f"issues: {state.issues} (fetched {fetched}, changed {changed}) in {fetched_s:.1f}s")
        if prune and not full:
            typer.echo(f"pruned: {pruned}")
        typer.echo(f"embedded: {embedded} texts in {time.perf_counter() - clock - fetched_s:.1f}s")
        typer.echo(f"complete: {'yes' if complete else 'no'}")
        for error in [*state.errors, *prune_errors]:
            typer.echo(f"error: {error}", err=True)
        if not complete:
            raise typer.Exit(2)


@app.command("candidate-find")
def candidate_find_command(
    source: Annotated[
        str | None,
        typer.Argument(
            help="A Markdown draft (first `# ` line is the title), a CBRD issue key, or a JIRA browse URL."
        ),
    ] = None,
    title: Annotated[str | None, typer.Option("--title", help="The title; the body is read from stdin.")] = None,
    k: Annotated[int, typer.Option("-k", min=1, max=50, help="How many candidates to return.")] = 20,
    max_chars: Annotated[
        int, typer.Option("--max-chars", min=1, help="Refuse a draft or a stdin body longer than this many characters.")
    ] = find.DRAFT_MAX_CHARS,
    as_json: Annotated[bool, typer.Option("--json", help="Write one JSON document to stdout.")] = False,
    no_sync: Annotated[bool, typer.Option("--no-sync", help="Search the index as it is, without asking JIRA.")] = False,
    no_recency: Annotated[
        bool,
        typer.Option("--no-recency", help="Disable the recency boost so older issues rank purely by relevance."),
    ] = False,
    threads: FindThreadsOption = None,
    index_dir: IndexDirOption = None,
) -> None:
    """Suggest existing CBRD issues that a draft or an issue may duplicate. It suggests; it does not decide.

    Only the public CBRD project is indexed. A key from another project, such as CUBRIDQA-1693, exits 2 with
    a JQL text search to run through a JIRA client that can read that project.

    Exit 0 when the sync and the search complete, even with no candidates. Exit 2 on bad input or a failed sync.
    """
    with Index(index_dir or default_index_dir()) as index:
        def sync() -> corpus.SyncResult:
            with jira_client(None) as client:
                return corpus.sync(client, index, datetime.now(UTC))

        try:
            query = find.parse_source(source, title, sys.stdin.read, max_chars)
            document = find.find(
                index,
                query,
                k,
                sync=None if no_sync else sync,
                embedder=lambda: make_embedder(index, threads),
                query_embedder=lambda: make_embedder(index, query_threads(threads)),
                clock=lambda: datetime.now().astimezone(),
                progress=progress,
                no_recency=no_recency,
            )
        except find.InputError as err:
            typer.echo(f"error: {err}", err=True)
            raise typer.Exit(2) from err
        except EmbedError as err:
            typer.echo(f"error: embedding failed, no search was run: {err}", err=True)
            raise typer.Exit(2) from err
        except sqlite3.OperationalError as err:
            typer.echo(f"error: {err}", err=True)
            raise typer.Exit(2) from err
    if as_json:
        typer.echo(json.dumps(document, ensure_ascii=False, indent=1))
    else:
        typer.echo(find.text_report(document), nl=False)
    for error in document["errors"]:
        typer.echo(f"error: {error}", err=True)
    if not document["complete"]:
        raise typer.Exit(2)


@app.command("sweep")
def sweep_command(
    since: Annotated[
        str | None,
        typer.Option(
            "--since",
            help="Inclusive window start (YYYY-MM-DD, YYYY-MM-DD HH:MM, or ISO-8601; naive times use +0900). "
            "Required on first run; later runs default to the stored checkpoint.",
        ),
    ] = None,
    until: Annotated[
        str | None,
        typer.Option(
            "--until",
            help="Exclusive window end (same formats as --since; default: startup time).",
        ),
    ] = None,
    k: Annotated[int, typer.Option("-k", min=1, max=50, help="How many candidates to return per target issue.")] = 20,
    as_json: Annotated[bool, typer.Option("--json", help="Write one JSON document to stdout.")] = False,
    out: Annotated[Path | None, typer.Option("--out", help="Write the report atomically to this path.")] = None,
    no_sync: Annotated[
        bool,
        typer.Option("--no-sync", help="Search the index as it is, without asking JIRA (never advances checkpoint)."),
    ] = False,
    dry_run: Annotated[
        bool,
        typer.Option("--dry-run", help="Do not update sweep_checkpoint, sweep_reported, or sweep_retry."),
    ] = False,
    no_recency: Annotated[
        bool,
        typer.Option("--no-recency", help="Disable the recency boost when scoring candidates."),
    ] = False,
    threads: FindThreadsOption = None,
    index_dir: IndexDirOption = None,
) -> None:
    """Check all CBRD issues created in [since, until) for potential duplicates (FR-7).

    Searches every issue created in the window (including siblings created in the same window) plus any queued
    retry keys, deduplicating undirected pairs across the batch and suppressing previously reported pairs.

    The stored sweep_checkpoint advances to window end only when not --dry-run, not --no-sync, and all sync and
    ranking steps complete without errors. Exit 0 when complete; exit 2 on input, embedding, or sync/ranking errors.
    """
    with Index(index_dir or default_index_dir()) as index:

        def sync() -> corpus.SyncResult:
            with jira_client(None) as client:
                return corpus.sync(client, index, datetime.now(UTC))

        def render(document: dict) -> str:
            if as_json:
                return json.dumps(document, ensure_ascii=False, indent=1) + "\n"
            return sweep.text_report(document)

        try:
            document = sweep.sweep(
                index,
                since=since,
                until=until,
                k=k,
                sync=None if no_sync else sync,
                embedder=lambda: make_embedder(index, threads),
                query_embedder=lambda: make_embedder(index, query_threads(threads)),
                clock=now_clock,
                progress=progress,
                dry_run=dry_run,
                no_recency=no_recency,
                on_report=(lambda doc: write_text_atomic(out, render(doc))) if out is not None else None,
            )
        except find.InputError as err:
            typer.echo(f"error: {err}", err=True)
            raise typer.Exit(2) from err
        except EmbedError as err:
            typer.echo(f"error: embedding failed, sweep aborted: {err}", err=True)
            raise typer.Exit(2) from err
        except sqlite3.OperationalError as err:
            typer.echo(f"error: {err}", err=True)
            raise typer.Exit(2) from err

    typer.echo(render(document), nl=False)
    for error in document["errors"]:
        typer.echo(f"error: {error}", err=True)
    if not document["complete"]:
        raise typer.Exit(2)


@eval_app.command("candidates")
def eval_candidates_command(
    index_dir: IndexDirOption = None,
    data_dir: DataDirOption = Path("data"),
    gold: Annotated[
        Path | None, typer.Option("--gold", help="Gold pairs JSONL file (default: <data-dir>/gold-pairs.jsonl).")
    ] = None,
    method: Annotated[str, typer.Option("--method", help=f"One of: {', '.join(search.METHODS)}.")] = "hybrid",
    mask: Annotated[
        str, typer.Option("--mask", help="Hide CBRD-<n> keys only (keys) or also identifiers like cbrd_27516.")
    ] = "identifiers",
    threads: ThreadsOption = None,
    errors: Annotated[
        bool, typer.Option("--errors", help="Print an error-analysis table of missed pairs (rank > 10).")
    ] = False,
    out: Annotated[Path | None, typer.Option("--out", help="Also write the run and its metric tables as JSON.")] = None,
) -> None:
    """Recall@10 and @20 of a candidate search on the gold pairs, from the local index (offline)."""
    if method not in search.METHODS:
        raise typer.BadParameter(
            f"unknown method {method!r}; choose from {', '.join(search.METHODS)}", param_hint="--method"
        )
    if mask not in evaluate.MASKS:
        raise typer.BadParameter(f"unknown mask {mask!r}; choose from {', '.join(evaluate.MASKS)}", param_hint="--mask")
    with Index(index_dir or default_index_dir()) as index:
        data = DataDir(data_dir)
        gold_path = gold or data.gold
        if gold is None:
            require_gold(data)
        elif not gold_path.exists():
            typer.echo(f"error: {gold_path} not found.", err=True)
            raise typer.Exit(1)
        if not index.exists():
            typer.echo(f"error: no index in {index.root}; run `cubrid-jira-dup sync` first.", err=True)
            raise typer.Exit(1)
        chosen = search.METHODS[method]
        embedder = make_embedder(index, threads) if chosen.dense else None
        if embedder is not None and (index.pending() or index.model() != embedder.model_id):
            message = f"error: {index.root} lacks {embedder.model_id} vectors; run `cubrid-jira-dup sync` first."
            typer.echo(message, err=True)
            raise typer.Exit(1)
        issues = index.issues()
        by_key = {i.key: i for i in issues}
        pairs = read_jsonl(gold_path, GoldPair)
        baseline = read_jsonl(data.baseline, BaselineResult) if data.baseline.exists() else []
        snapshot = index.snapshot()

        searcher = search.Searcher(index, chosen, embedder)
        sides = evaluate.split(pairs)
        queries = evaluate.eval_queries(pairs, by_key, evaluate.MASKS[mask])
        run = evaluate.evaluate(searcher, queries, by_key, name=method)
        typer.echo(evaluate.report(run, pairs, sides, baseline, snapshot, mask))
        if errors:
            typer.echo(evaluate.error_report(run, pairs, sides), nl=False)
        if out is not None:
            document = evaluate.document(run, pairs, sides, baseline, snapshot, searcher.config | {"mask": mask})
            write_text_atomic(out, json.dumps(document, ensure_ascii=False, indent=1) + "\n")


@feedback_app.command("add")
def feedback_add_command(
    source: Annotated[
        str | None,
        typer.Argument(
            help="A Markdown draft (first `# ` line is the title), a CBRD issue key, or a JIRA browse URL."
        ),
    ] = None,
    title: Annotated[str | None, typer.Option("--title", help="The title; the body is read from stdin.")] = None,
    match: Annotated[
        str, typer.Option("--match", help="Matched or missed CBRD issue key or JIRA browse URL.")
    ] = ...,
    verdict: Annotated[
        str,
        typer.Option("--verdict", help=f"Feedback role: {', '.join(feedback.VERDICTS)}."),
    ] = "duplicate",
    note: Annotated[str, typer.Option("--note", help="Short explanation of why this verdict applies.")] = "",
    rank: Annotated[int | None, typer.Option("--rank", min=1, help="Observed rank at the time of check.")] = None,
    at: Annotated[
        str | None,
        typer.Option("--at", help="Recorded timestamp (YYYY-MM-DD, YYYY-MM-DD HH:MM, or ISO-8601; naive uses +0900)."),
    ] = None,
    max_chars: Annotated[
        int, typer.Option("--max-chars", min=1, help="Refuse a draft or stdin body longer than this many characters.")
    ] = find.DRAFT_MAX_CHARS,
    file: Annotated[
        Path | None, typer.Option("--file", help="Feedback JSONL path (default: <index-dir>/feedback.jsonl).")
    ] = None,
    index_dir: IndexDirOption = None,
    as_json: Annotated[bool, typer.Option("--json", help="Write the saved feedback entry as JSON.")] = False,
) -> None:
    """Record a real-world duplicate-check case privately in the local feedback store."""
    if verdict not in feedback.VERDICTS:
        raise typer.BadParameter(
            f"unknown verdict {verdict!r}; choose from {', '.join(feedback.VERDICTS)}", param_hint="--verdict"
        )
    resolved_dir = index_dir or default_index_dir()
    target_path = file or feedback.default_feedback_path(resolved_dir)
    try:
        entry = feedback.make_entry(
            source=source,
            title=title,
            stdin=sys.stdin.read,
            max_chars=max_chars,
            match=match,
            verdict=verdict,  # type: ignore[arg-type]
            note=note,
            observed_rank=rank,
            at=at,
            index_loader=lambda: Index(resolved_dir),
            clock=now_clock,
        )
        saved, created = feedback.upsert_entry(target_path, entry)
    except find.InputError as err:
        typer.echo(f"error: {err}", err=True)
        raise typer.Exit(2) from err
    except sqlite3.OperationalError as err:
        typer.echo(f"error: {err}", err=True)
        raise typer.Exit(2) from err

    if as_json:
        payload = saved.model_dump(mode="json") | {"created": created, "path": str(target_path)}
        typer.echo(json.dumps(payload, ensure_ascii=False, indent=1))
    else:
        action = "Added" if created else "Updated"
        typer.echo(f"{action} feedback {saved.id} [{saved.verdict}] -> {saved.candidate_key} in {target_path}")


@feedback_app.command("list")
def feedback_list_command(
    verdict: Annotated[
        str | None,
        typer.Option("--verdict", help=f"Filter by verdict: {', '.join(feedback.VERDICTS)}."),
    ] = None,
    file: Annotated[
        Path | None, typer.Option("--file", help="Feedback JSONL path (default: <index-dir>/feedback.jsonl).")
    ] = None,
    index_dir: IndexDirOption = None,
    as_json: Annotated[bool, typer.Option("--json", help="Write entries as a JSON array.")] = False,
) -> None:
    """List locally recorded feedback entries."""
    if verdict is not None and verdict not in feedback.VERDICTS:
        raise typer.BadParameter(
            f"unknown verdict {verdict!r}; choose from {', '.join(feedback.VERDICTS)}", param_hint="--verdict"
        )
    target_path = file or feedback.default_feedback_path(index_dir)
    entries = feedback.load_entries(target_path)
    if verdict is not None:
        entries = [item for item in entries if item.verdict == verdict]
    if as_json:
        typer.echo(json.dumps([item.model_dump(mode="json") for item in entries], ensure_ascii=False, indent=1))
    else:
        typer.echo(feedback.list_report(entries, target_path), nl=False)


@feedback_app.command("remove")
def feedback_remove_command(
    entry_id: Annotated[str, typer.Argument(help="Feedback entry ID or unique prefix to remove.")],
    file: Annotated[
        Path | None, typer.Option("--file", help="Feedback JSONL path (default: <index-dir>/feedback.jsonl).")
    ] = None,
    index_dir: IndexDirOption = None,
) -> None:
    """Remove a locally recorded feedback entry by ID or unique prefix."""
    target_path = file or feedback.default_feedback_path(index_dir)
    try:
        removed = feedback.remove_entry(target_path, entry_id)
    except find.InputError as err:
        typer.echo(f"error: {err}", err=True)
        raise typer.Exit(2) from err
    typer.echo(f"Removed feedback {removed.id} ({removed.candidate_key}) from {target_path}")


@eval_app.command("feedback")
def eval_feedback_command(
    file: Annotated[
        Path | None, typer.Option("--file", help="Feedback JSONL path (default: <index-dir>/feedback.jsonl).")
    ] = None,
    index_dir: IndexDirOption = None,
    method: Annotated[str, typer.Option("--method", help=f"One of: {', '.join(search.METHODS)}.")] = "hybrid",
    mask: Annotated[
        str, typer.Option("--mask", help="Hide CBRD-<n> keys only (keys) or also identifiers like cbrd_27516.")
    ] = "identifiers",
    no_recency: Annotated[
        bool, typer.Option("--no-recency", help="Disable the recency boost when scoring feedback cases.")
    ] = False,
    strict: Annotated[
        bool, typer.Option("--strict", help="Exit 1 if any evaluated `duplicate` feedback falls outside top 10.")
    ] = False,
    threads: ThreadsOption = None,
    out: Annotated[
        Path | None, typer.Option("--out", help="Also write the feedback evaluation report as JSON.")
    ] = None,
) -> None:
    """Evaluate the local search index against locally recorded feedback entries (offline)."""
    if method not in search.METHODS:
        raise typer.BadParameter(
            f"unknown method {method!r}; choose from {', '.join(search.METHODS)}", param_hint="--method"
        )
    if mask not in evaluate.MASKS:
        raise typer.BadParameter(f"unknown mask {mask!r}; choose from {', '.join(evaluate.MASKS)}", param_hint="--mask")
    resolved_dir = index_dir or default_index_dir()
    target_path = file or feedback.default_feedback_path(resolved_dir)
    if file is not None and not target_path.exists():
        typer.echo(f"error: {target_path} not found.", err=True)
        raise typer.Exit(1)
    entries = feedback.load_entries(target_path)
    if not entries:
        typer.echo(f"No feedback entries in {target_path}.")
        return
    with Index(resolved_dir) as index:
        if not index.exists():
            typer.echo(f"error: no index in {index.root}; run `cubrid-jira-dup sync` first.", err=True)
            raise typer.Exit(1)
        chosen = search.METHODS[method]
        embedder = make_embedder(index, threads) if chosen.dense else None
        if embedder is not None and (index.pending() or index.model() != embedder.model_id):
            message = f"error: {index.root} lacks {embedder.model_id} vectors; run `cubrid-jira-dup sync` first."
            typer.echo(message, err=True)
            raise typer.Exit(1)
        issues = index.issues()
        by_key = {i.key: i for i in issues}
        searcher = search.Searcher(index, chosen, embedder)
        document = feedback.evaluate_feedback(
            searcher,
            entries,
            by_key,
            evaluate.MASKS[mask],
            mask_name=mask,
            use_recency=not no_recency,
        )
    typer.echo(feedback.eval_report(document, target_path), nl=False)
    if out is not None:
        write_text_atomic(out, json.dumps(document, ensure_ascii=False, indent=1) + "\n")
    if strict and document["summary"]["duplicate"]["regressions"]:
        raise typer.Exit(1)
