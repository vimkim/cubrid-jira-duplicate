"""Build (duplicate, candidate original) gold pairs from CBRD issues resolved as Duplicate.

Writes <data-dir>/gold-pairs.jsonl, one line per pair, and prints a summary.

Provenance, strongest first (a pair found several ways keeps the strongest one as
`provenance` and lists all of them in `provenances`):
  duplicate_link   the duplicate has an issue link of type "Duplicate" to the candidate
  relates_link     the duplicate has an issue link of type "Relates" to the candidate
  comment_mention  a comment on the duplicate names the candidate's CBRD key
"""

import re
from collections import Counter
from dataclasses import dataclass, field

from cbrd_dup.jira import JiraClient, key_number, parse_created
from cbrd_dup.models import PROVENANCES, GoldPair, Link, Provenance
from cbrd_dup.store import DataDir, show, write_jsonl
from cbrd_dup.text import has_hangul

DUP_JQL = "project = CBRD AND resolution = Duplicate ORDER BY key ASC"
DUP_FIELDS = "summary,created,issuetype,issuelinks,comment"
CAND_FIELDS = "summary,created,issuetype,status,resolution"
GOLD_V2_NAME = "gold-pairs-v2.jsonl"
ALL_LINKS_JQL = "project = CBRD ORDER BY key ASC"
LINK_SCAN_FIELDS = "summary,created,issuetype,status,resolution,issuelinks"
KEY = re.compile(r"CBRD-\d+")
DUP_CUE = re.compile(r"중복|dup", re.IGNORECASE)
LINK_PROVENANCE: dict[str, Provenance] = {"Duplicate": "duplicate_link", "Relates": "relates_link"}


@dataclass
class Pointer:
    """Everything one duplicate issue says about one candidate."""

    provenances: set[Provenance] = field(default_factory=set)
    links: list[Link] = field(default_factory=list)
    comments: int = 0
    cue_comments: int = 0


def collect_pointers(issue: dict) -> tuple[dict[str, Pointer], int]:
    """Return ({candidate_key: Pointer}, comments missing from the response) for one duplicate issue."""
    found: dict[str, Pointer] = {}
    fields = issue["fields"]
    for link in fields.get("issuelinks") or []:
        provenance = LINK_PROVENANCE.get(link["type"]["name"])
        other = link.get("outwardIssue") or link.get("inwardIssue")
        if not provenance or not other:
            continue
        direction = "outward" if "outwardIssue" in link else "inward"
        pointer = found.setdefault(other["key"], Pointer())
        pointer.provenances.add(provenance)
        pointer.links.append(Link(type=link["type"]["name"], direction=direction, label=link["type"][direction]))
    comment = fields.get("comment") or {}
    comments = comment.get("comments", [])
    for body in (c.get("body") or "" for c in comments):
        cue = bool(DUP_CUE.search(body))
        for key in set(KEY.findall(body)) - {issue["key"]}:
            pointer = found.setdefault(key, Pointer())
            pointer.provenances.add("comment_mention")
            pointer.comments += 1
            pointer.cue_comments += cue
    return found, comment.get("total", len(comments)) - len(comments)


def fetch_candidates(client: JiraClient, keys: set[str]) -> dict[str, dict]:
    """Fetch candidate issues visible anonymously, in chunks. validateQuery=false
    makes JIRA skip keys that do not exist or are not visible instead of failing."""
    found = {}
    ordered = sorted(keys, key=key_number)
    for start in range(0, len(ordered), 200):
        jql = f"key in ({', '.join(ordered[start : start + 200])}) ORDER BY key ASC"
        for issue in client.search_all(jql, CAND_FIELDS, validateQuery="false"):
            found[issue["key"]] = issue
    return found


def _make_pair(
    issue: dict,
    cand_key: str,
    cand: dict | None,
    provenances: list[Provenance],
    links: list[Link],
    comment_dup_cue: bool | None,
) -> GoldPair:
    dup_fields = issue["fields"]
    dup_created = parse_created(dup_fields["created"])
    cf = cand["fields"] if cand else None
    return GoldPair(
        duplicate=issue["key"],
        candidate=cand_key,
        duplicate_created=dup_fields["created"],
        candidate_created=cf["created"] if cf else None,
        provenance=provenances[0],
        provenances=provenances,
        links=links,
        candidate_before_duplicate=parse_created(cf["created"]) < dup_created if cf else None,
        duplicate_summary_hangul=has_hangul(dup_fields["summary"]),
        candidate_summary_hangul=has_hangul(cf["summary"]) if cf else None,
        comment_dup_cue=comment_dup_cue,
        candidate_visible=cand is not None,
        duplicate_issuetype=dup_fields["issuetype"]["name"],
        candidate_issuetype=cf["issuetype"]["name"] if cf else None,
        candidate_resolution=(cf.get("resolution") or {}).get("name") if cf else None,
        duplicate_summary=dup_fields["summary"],
        candidate_summary=cf["summary"] if cf else None,
    )


def build_pairs(
    dups: list[dict], pointers: dict[str, dict[str, Pointer]], candidates: dict[str, dict]
) -> list[GoldPair]:
    rows = []
    for issue in dups:
        for key, pointer in sorted(pointers[issue["key"]].items(), key=lambda kv: key_number(kv[0])):
            provenances = sorted(pointer.provenances, key=PROVENANCES.index)
            rows.append(
                _make_pair(
                    issue,
                    key,
                    candidates.get(key),
                    provenances,
                    pointer.links,
                    pointer.cue_comments > 0 if pointer.comments else None,
                )
            )
    return rows


def _duplicate_links_for(issue: dict, target_key: str) -> list[Link]:
    links: list[Link] = []
    for link in issue["fields"].get("issuelinks") or []:
        if link["type"]["name"] != "Duplicate":
            continue
        other = link.get("outwardIssue") or link.get("inwardIssue")
        if not other or other["key"] != target_key:
            continue
        direction = "outward" if "outwardIssue" in link else "inward"
        links.append(Link(type="Duplicate", direction=direction, label=link["type"][direction]))
    return links


def _orient_non_dup_pair(
    issue: dict, link: dict, other_issue: dict | None, other_key: str
) -> tuple[dict, dict | None, str]:
    if other_issue is None:
        return issue, None, other_key
    t_self = parse_created(issue["fields"]["created"])
    t_other = parse_created(other_issue["fields"]["created"])
    if t_self > t_other:
        return issue, other_issue, other_key
    if t_other > t_self:
        return other_issue, issue, issue["key"]
    if "outwardIssue" in link or key_number(issue["key"]) > key_number(other_key):
        return issue, other_issue, other_key
    return other_issue, issue, issue["key"]


def collect_v2_pairs(
    dups: list[dict], all_issues: list[dict], extra_candidates: dict[str, dict] | None = None
) -> tuple[list[GoldPair], list[GoldPair], int]:
    """Combine v1 pairs with Duplicate-linked pairs whose issues are not resolved as Duplicate.

    Returns (all_v2_pairs, extra_non_dup_pairs, count_of_non_dup_issues_with_duplicate_link).
    """
    pointers = {issue["key"]: collect_pointers(issue)[0] for issue in dups}
    all_by_key = {issue["key"]: issue for issue in all_issues}
    candidates = all_by_key | (extra_candidates or {})
    v1_rows = build_pairs(dups, pointers, candidates)

    dup_res_keys = {issue["key"] for issue in dups}
    covered_dup_links: set[frozenset[str]] = {
        frozenset((r.duplicate, r.candidate)) for r in v1_rows if "duplicate_link" in r.provenances
    }

    extra_rows: list[GoldPair] = []
    non_dup_linked_issues = 0
    for issue in all_issues:
        if issue["key"] in dup_res_keys:
            continue
        has_cbrd_dup_link = False
        for link in issue["fields"].get("issuelinks") or []:
            if link["type"]["name"] != "Duplicate":
                continue
            other = link.get("outwardIssue") or link.get("inwardIssue")
            if not other or not KEY.fullmatch(other["key"]) or other["key"] == issue["key"]:
                continue
            has_cbrd_dup_link = True
            pair_id = frozenset((issue["key"], other["key"]))
            if pair_id in covered_dup_links:
                continue
            covered_dup_links.add(pair_id)
            other_issue = candidates.get(other["key"])
            dup_issue, cand_issue, cand_key = _orient_non_dup_pair(issue, link, other_issue, other["key"])
            extra_rows.append(
                _make_pair(
                    dup_issue,
                    cand_key,
                    cand_issue,
                    ["duplicate_link"],
                    _duplicate_links_for(dup_issue, cand_key),
                    None,
                )
            )
        if has_cbrd_dup_link:
            non_dup_linked_issues += 1

    combined = sorted(v1_rows + extra_rows, key=lambda r: (key_number(r.duplicate), key_number(r.candidate)))
    return combined, extra_rows, non_dup_linked_issues


def run(client: JiraClient, data: DataDir) -> None:
    dups = client.search_all(DUP_JQL, DUP_FIELDS)
    pointers, truncated_comments = {}, 0
    for issue in dups:
        pointers[issue["key"]], missing = collect_pointers(issue)
        truncated_comments += missing
    candidate_keys = {key for found in pointers.values() for key in found}
    candidates = fetch_candidates(client, candidate_keys)
    rows = build_pairs(dups, pointers, candidates)
    write_jsonl(data.gold, rows)

    def per_issue(provenance):
        return {r.duplicate for r in rows if provenance in r.provenances}

    with_link = per_issue("duplicate_link") | per_issue("relates_link")
    comment_only = per_issue("comment_mention") - with_link
    print(f"# Gold pairs written to {show(data.gold)}")
    print(f"- duplicate issues (JQL `{DUP_JQL}`): {len(dups)}")
    print(
        f"- issues with a Duplicate or Relates link: {len(with_link)}; comment mention only: {len(comment_only)};"
        f" no pointer: {len(dups) - len(with_link) - len(comment_only)}"
    )
    print(f"- issues with a Duplicate-type link: {len(per_issue('duplicate_link'))}")
    print(f"- comments missing from search responses (total - returned): {truncated_comments}")
    print(f"- pairs: {len(rows)}; candidate keys: {len(candidate_keys)}; visible anonymously: {len(candidates)}")
    print("- pairs by primary provenance:", dict(Counter(r.provenance for r in rows)))
    for prov in PROVENANCES:
        sub = [r for r in rows if r.provenance == prov]
        vis = [r for r in sub if r.candidate_visible]
        before = sum(1 for r in vis if r.candidate_before_duplicate)
        line = f"  - {prov}: {len(sub)} pairs from {len({r.duplicate for r in sub})} issues; visible {len(vis)};"
        line += f" candidate earlier {before}, later {len(vis) - before}"
        if prov == "comment_mention":
            line += f"; comment has dup cue {sum(1 for r in sub if r.comment_dup_cue)}"
        print(line)
    dl = [r for r in rows if "duplicate_link" in r.provenances]
    dl_issues_earlier = {r.duplicate for r in dl if r.candidate_before_duplicate}
    print(f"- Duplicate-link issues with an earlier linked candidate: {len(dl_issues_earlier)}")
    print(
        "- Duplicate link directions:",
        dict(Counter(link.label for r in rows for link in r.links if link.type == "Duplicate")),
    )
    print(f"- requests: network {client.network}, cache {client.cache}")


def run_v2(client: JiraClient, data: DataDir) -> None:
    dups = client.search_all(DUP_JQL, DUP_FIELDS)
    all_issues = client.search_all(ALL_LINKS_JQL, LINK_SCAN_FIELDS)
    all_by_key = {issue["key"]: issue for issue in all_issues}
    dup_res_keys = {issue["key"] for issue in dups}
    candidate_keys = {key for issue in dups for key in collect_pointers(issue)[0]}
    candidate_keys |= {
        other["key"]
        for issue in all_issues
        if issue["key"] not in dup_res_keys
        for link in issue["fields"].get("issuelinks") or []
        if link["type"]["name"] == "Duplicate"
        if (other := link.get("outwardIssue") or link.get("inwardIssue")) and KEY.fullmatch(other["key"])
    }
    missing_keys = candidate_keys - all_by_key.keys()
    extra_candidates = fetch_candidates(client, missing_keys) if missing_keys else {}
    rows, extra_rows, non_dup_linked = collect_v2_pairs(dups, all_issues, extra_candidates)
    out_path = data.root / GOLD_V2_NAME
    write_jsonl(out_path, rows)

    extra_earlier = sum(1 for r in extra_rows if r.candidate_before_duplicate)
    extra_vis = sum(1 for r in extra_rows if r.candidate_visible)
    resolutions = Counter(r.candidate_resolution or "Unresolved" for r in extra_rows if r.candidate_visible)
    print(f"# Gold pairs v2 written to {show(out_path)}")
    print(f"- scanned CBRD issues (JQL `{ALL_LINKS_JQL}`): {len(all_issues)}; resolution=Duplicate: {len(dups)}")
    print(f"- v1-equivalent pairs from resolution=Duplicate issues: {len(rows) - len(extra_rows)}")
    print(
        f"- non-Duplicate issues with CBRD Duplicate link: {non_dup_linked};"
        f" additional pairs: {len(extra_rows)} (visible {extra_vis}, candidate earlier {extra_earlier},"
        f" later/same-time {extra_vis - extra_earlier})"
    )
    print("- additional pairs by candidate resolution:", dict(resolutions))
    print(f"- total v2 pairs: {len(rows)}; by primary provenance:", dict(Counter(r.provenance for r in rows)))
    print(f"- requests: network {client.network}, cache {client.cache}")
