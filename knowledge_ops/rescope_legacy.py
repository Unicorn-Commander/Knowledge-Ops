"""Move wiki rows off scopes the authorization model does not recognise.

Early installs wrote free-form scopes such as ``legal`` or ``infrastructure``.
The current model reads only ``global``, ``personal``, ``restricted`` and
``workspace:<id>`` and denies every other scope to every caller, knowledge
administrators included. A row with such a scope can therefore be neither read
nor deleted through the governed API, and an existing document's scope is
immutable on the write path.

This module gives an operator an explicit, audited way out. Nothing is guessed:
each unsupported scope must be named together with the supported scope it
becomes. It also removes the vector projection of documents that were deleted
through the governed path, because that deletion does not reach Qdrant.

Both commands match vector points by the document's exact stored path and by
nothing else: at least one path key of the payload must name it and no path key
may name anything different. A looser match (path variants, document ids, one
key out of several) could reach the points of another, live document, and for
a deletion that is not recoverable.
"""

from __future__ import annotations

import asyncio
from collections import Counter
from dataclasses import dataclass
import sqlite3
from typing import Any, Iterable, Mapping

import httpx

from .config import settings
from .storage import connect, record_audit

# ``personal`` is not a target: a personal row needs an owner that is a verified
# identity, and this tool never invents one. ``workspace:<id>`` is not a target
# either, because wiki documents may only be global or personal on the write path
# and a workspace binding is the job of ``retag-legacy``.
TARGET_SCOPES = ("global", "restricted")
WIKI_COLLECTION = "knowledge_ops_wiki"
DEFAULT_ACTOR = "cli:rescope-legacy"
_PATH_KEYS = ("wikipath", "path", "source_file")


def is_supported_scope(scope: str | None) -> bool:
    """True when the read rule has a branch for this scope.

    An empty scope counts as supported: the read rule treats it as restricted,
    so such a row is not locked away from administrators.
    """
    value = str(scope or "")
    return value in ("", "global", "personal", "restricted") or value.startswith(
        "workspace:"
    )


@dataclass(frozen=True)
class RescopeRow:
    id: str
    path: str
    scope: str
    owner: str
    target: str
    tombstoned: bool


@dataclass(frozen=True)
class RescopePlan:
    mapping: tuple[tuple[str, str], ...]
    rows: tuple[RescopeRow, ...]
    unmapped: tuple[tuple[str, int], ...]

    @property
    def groups(self) -> list[dict[str, Any]]:
        counts: Counter[tuple[str, str, str]] = Counter(
            (row.scope, row.owner, row.target) for row in self.rows
        )
        return [
            {"scope": scope, "owner": owner, "target": target, "count": count}
            for (scope, owner, target), count in sorted(counts.items())
        ]

    @property
    def label(self) -> str:
        return ",".join(f"{source}->{target}" for source, target in self.mapping)


def parse_mapping(items: Iterable[str]) -> dict[str, str]:
    """Parse ``FROM=TO`` pairs as given on the command line."""
    mapping: dict[str, str] = {}
    for item in items:
        source, separator, target = str(item).partition("=")
        if not separator:
            raise ValueError(f"mapping must look like FROM=TO: {item!r}")
        source, target = source.strip(), target.strip()
        if source in mapping and mapping[source] != target:
            raise ValueError(f"scope {source!r} is mapped twice")
        mapping[source] = target
    return validate_mapping(mapping)


def validate_mapping(mapping: Mapping[str, str]) -> dict[str, str]:
    """Check a mapping. Source scopes are compared exactly as stored."""
    clean: dict[str, str] = {}
    for source, target in mapping.items():
        source, target = str(source or ""), str(target or "").strip()
        if not source.strip():
            raise ValueError("source scope must not be empty")
        if is_supported_scope(source):
            raise ValueError(
                f"scope {source!r} is supported and cannot be rescoped by this tool"
            )
        if target not in TARGET_SCOPES:
            raise ValueError(
                f"target scope must be one of {', '.join(TARGET_SCOPES)}: {target!r}"
            )
        clean[source] = target
    return clean


def _read_only_connect() -> sqlite3.Connection:
    database_path = settings.db_path.expanduser().resolve()
    if not database_path.is_file():
        raise ValueError(f"configured SQLite database does not exist: {database_path}")
    db = sqlite3.connect(f"{database_path.as_uri()}?mode=ro", uri=True, timeout=30)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA busy_timeout=30000")
    return db


def unsupported_scope_counts(db: sqlite3.Connection) -> dict[str, int]:
    """Count wiki rows whose scope the read rule denies to every caller."""
    counts: dict[str, int] = {}
    for row in db.execute(
        "SELECT scope, count(*) FROM wiki_docs GROUP BY scope ORDER BY scope"
    ):
        scope = str(row[0] or "")
        if not is_supported_scope(scope):
            counts[scope] = int(row[1])
    return counts


def build_plan(mapping: Mapping[str, str]) -> RescopePlan:
    """Read the rows that carry a mapped scope. Never writes."""
    clean = validate_mapping(mapping)
    with _read_only_connect() as db:
        unsupported = unsupported_scope_counts(db)
        rows: list[RescopeRow] = []
        for source in sorted(clean):
            for row in db.execute(
                """SELECT id, path, scope, owner, lifecycle_state
                   FROM wiki_docs WHERE scope=? ORDER BY id""",
                (source,),
            ):
                rows.append(
                    RescopeRow(
                        id=str(row["id"]),
                        path=str(row["path"]),
                        scope=str(row["scope"]),
                        owner=str(row["owner"]),
                        target=clean[source],
                        tombstoned=str(row["lifecycle_state"]) == "tombstoned",
                    )
                )
    return RescopePlan(
        mapping=tuple(sorted(clean.items())),
        rows=tuple(rows),
        unmapped=tuple(
            (scope, count)
            for scope, count in sorted(unsupported.items())
            if scope not in clean
        ),
    )


def _document_conditions(path: str) -> list[dict[str, Any]]:
    """Conditions, to be AND-ed, for "this point belongs to exactly this stored path".

    At least one path key names the path, and every path key is either that path
    or absent. A point whose keys disagree (say ``wikipath`` of one document and
    ``source_file`` of another) matches nothing and is left alone.
    """
    names_it = [{"key": key, "match": {"value": path}} for key in _PATH_KEYS]
    conditions: list[dict[str, Any]] = [{"should": names_it}]
    conditions.extend(
        {"should": [{"key": key, "match": {"value": path}}, {"is_empty": {"key": key}}]}
        for key in _PATH_KEYS
    )
    return conditions


def _wiki_collections() -> list[str]:
    collections = [
        str(collection).strip()
        for collection in settings.qdrant_collections
        if str(collection).strip() == WIKI_COLLECTION
    ]
    if not collections:
        raise RuntimeError(f"Qdrant is enabled but {WIKI_COLLECTION} is not configured")
    return collections


def _points_url(collection: str) -> str:
    return f"{settings.qdrant_url.rstrip('/')}/collections/{collection}/points"


async def _count(client: httpx.AsyncClient, collection: str, flt: dict[str, Any]) -> int:
    response = await client.post(
        f"{_points_url(collection)}/count", json={"exact": True, "filter": flt}
    )
    response.raise_for_status()
    try:
        return int(response.json()["result"]["count"])
    except (KeyError, TypeError, ValueError) as exc:
        raise RuntimeError("unexpected Qdrant count response") from exc


def _run_qdrant(coroutine: Any) -> Any:
    try:
        return asyncio.run(coroutine)
    except (httpx.HTTPError, httpx.InvalidURL) as exc:
        raise RuntimeError(f"Qdrant request failed ({type(exc).__name__})") from exc


async def sync_qdrant_scopes(
    rows: Iterable[RescopeRow], *, apply: bool
) -> dict[str, Any]:
    """Bring each live row's vector points to its target scope.

    A point is touched when it belongs to the row's exact path and its ``scope``
    payload is the row's old scope or the other target. Selecting "one of these,
    and not yet the target" rather than "the old scope" makes a retry converge
    even after a partial failure or a changed mapping, and it can never move a
    point that sits on ``personal`` or ``workspace:<id>``. Tombstoned rows are
    skipped: their points still hold deleted text and must be purged, never
    widened.
    """
    rows = tuple(rows)
    live = [row for row in rows if not row.tombstoned]
    result: dict[str, Any] = {
        "enabled": bool(settings.enable_qdrant),
        "collections": [],
        "documents": 0,
        "points": 0,
        "skipped_tombstoned": len(rows) - len(live),
    }
    if not settings.enable_qdrant:
        return result
    collections = _wiki_collections()
    documents = 0
    points = 0
    async with httpx.AsyncClient(timeout=20) as client:
        for row in live:
            flt = {
                "must": [
                    *_document_conditions(row.path),
                    {"key": "scope", "match": {"any": [row.scope, *TARGET_SCOPES]}},
                ],
                "must_not": [{"key": "scope", "match": {"value": row.target}}],
            }
            matched = 0
            for collection in collections:
                count = await _count(client, collection, flt)
                if not count:
                    continue
                matched += count
                if apply:
                    response = await client.post(
                        f"{_points_url(collection)}/payload?wait=true",
                        json={"payload": {"scope": row.target}, "filter": flt},
                    )
                    response.raise_for_status()
            if matched:
                documents += 1
                points += matched
    result.update({"collections": collections, "documents": documents, "points": points})
    return result


def _apply_sqlite(plan: RescopePlan, actor: str, qdrant_points: int) -> int:
    """Change the rows and write their audit events in one transaction."""
    updated = 0
    with connect() as db:
        db.execute("BEGIN IMMEDIATE")
        for row in plan.rows:
            current = db.execute(
                "SELECT scope FROM wiki_docs WHERE id=?", (row.id,)
            ).fetchone()
            if current is None:
                raise ValueError(f"document disappeared during apply: {row.id}")
            if str(current["scope"]) != row.scope:
                raise ValueError(f"document scope changed during apply: {row.id}")
            db.execute(
                "UPDATE wiki_docs SET scope=? WHERE id=? AND scope=?",
                (row.target, row.id, row.scope),
            )
            record_audit(
                actor,
                "wiki.rescope_legacy",
                row.path,
                "success",
                {"doc_id": row.id, "from": row.scope, "to": row.target},
                db=db,
            )
            updated += 1
        record_audit(
            actor,
            "wiki.rescope_legacy.run",
            plan.label,
            "success",
            {"documents": updated, "qdrant_points": qdrant_points},
            db=db,
        )
    return updated


def rescope_legacy(
    mapping: Mapping[str, str],
    *,
    apply: bool = False,
    actor: str = DEFAULT_ACTOR,
) -> dict[str, Any]:
    """Return a dry-run plan, or apply it after an explicit ``apply=True``.

    With an empty mapping this only reports the unsupported scopes in use.
    """
    plan = build_plan(mapping)
    actor = str(actor or "").strip()
    result: dict[str, Any] = {
        "mode": "apply" if apply else "dry-run",
        "mapping": dict(plan.mapping),
        "rows": len(plan.rows),
        "tombstoned_rows": sum(1 for row in plan.rows if row.tombstoned),
        "groups": plan.groups,
        "unmapped_unsupported": dict(plan.unmapped),
    }
    if not apply:
        result["would_update"] = len(plan.rows)
        try:
            result["qdrant"] = _run_qdrant(sync_qdrant_scopes(plan.rows, apply=False))
        except RuntimeError as exc:
            # The plan is still worth printing when Qdrant cannot be asked.
            result["qdrant"] = {"enabled": True, "error": str(exc)}
        return result
    if not actor:
        raise ValueError("actor must not be empty")
    if not plan.rows:
        result["updated"] = 0
        result["qdrant"] = _run_qdrant(sync_qdrant_scopes((), apply=False))
        return result

    # Qdrant first: if the external projection fails, SQLite is untouched, the
    # rows stay in the next plan, and a retry brings every point to the target.
    try:
        result["qdrant"] = _run_qdrant(sync_qdrant_scopes(plan.rows, apply=True))
    except RuntimeError as exc:
        record_audit(
            actor,
            "wiki.rescope_legacy.run",
            plan.label,
            "failed",
            {"stage": "qdrant", "error": str(exc)},
        )
        raise RuntimeError(
            f"{exc}; SQLite was not changed. Some vector points may already carry "
            "the target scope: run the command again to finish."
        ) from exc
    try:
        result["updated"] = _apply_sqlite(plan, actor, int(result["qdrant"]["points"]))
    except (sqlite3.Error, ValueError) as exc:
        # The transaction rolled back, events included, but Qdrant already moved.
        try:
            record_audit(
                actor,
                "wiki.rescope_legacy.run",
                plan.label,
                "failed",
                {
                    "stage": "sqlite",
                    "error": type(exc).__name__,
                    "qdrant_points": result["qdrant"]["points"],
                },
            )
        except sqlite3.Error:
            pass
        raise RuntimeError(
            f"SQLite update failed ({exc}); no row was changed, but "
            f"{result['qdrant']['points']} vector point(s) already carry the target "
            "scope: run the command again to finish."
        ) from exc
    return result


async def _purge_points(
    documents: Iterable[tuple[str, str]],
    purged: list[tuple[str, str, int]],
    *,
    apply: bool,
) -> None:
    """Append ``(doc_id, path, points)`` to ``purged`` as each document is done."""
    collections = _wiki_collections()
    async with httpx.AsyncClient(timeout=20) as client:
        for doc_id, path in documents:
            flt = {"must": _document_conditions(path)}
            found = 0
            for collection in collections:
                count = await _count(client, collection, flt)
                if not count:
                    continue
                found += count
                if apply:
                    response = await client.post(
                        f"{_points_url(collection)}/delete?wait=true",
                        json={"filter": flt},
                    )
                    response.raise_for_status()
            if found:
                purged.append((doc_id, path, found))


def purge_tombstoned_vectors(
    *, apply: bool = False, actor: str = DEFAULT_ACTOR
) -> dict[str, Any]:
    """Delete the wiki vector points of documents that are already tombstoned.

    The governed deletion clears the SQLite body, its versions and its full-text
    rows, but it does not reach Qdrant. This removes what is left there, in the
    wiki collection only. A point is deleted when it belongs to the exact stored
    path of a tombstoned row (see ``_document_conditions``). ``wiki_docs.path`` is
    unique, so no live row shares that path. A dry run counts the points and
    deletes nothing.
    """
    actor = str(actor or "").strip()
    with _read_only_connect() as db:
        documents = [
            (str(row["id"]), str(row["path"]))
            for row in db.execute(
                "SELECT id, path FROM wiki_docs WHERE lifecycle_state='tombstoned' ORDER BY id"
            )
        ]
    result: dict[str, Any] = {
        "mode": "apply" if apply else "dry-run",
        "tombstoned_documents": len(documents),
        "enabled": bool(settings.enable_qdrant),
        "collections": [],
        "documents_with_points": 0,
        "points": 0,
    }
    if not settings.enable_qdrant:
        return result
    if apply and not actor:
        raise ValueError("actor must not be empty")
    result["collections"] = _wiki_collections()
    purged: list[tuple[str, str, int]] = []
    try:
        _run_qdrant(_purge_points(documents, purged, apply=apply))
    finally:
        # Also after a failure part-way: what was deleted is still recorded.
        if apply:
            for doc_id, path, count in purged:
                try:
                    record_audit(
                        actor,
                        "wiki.purge_tombstoned_vectors",
                        path,
                        "success",
                        {"doc_id": doc_id, "points": count, "collection": WIKI_COLLECTION},
                    )
                except sqlite3.Error:
                    # Never let a failed audit write hide the Qdrant error.
                    break
    result.update(
        {
            "documents_with_points": len(purged),
            "points": sum(count for _, _, count in purged),
        }
    )
    return result
