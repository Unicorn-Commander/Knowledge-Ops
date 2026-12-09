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
"""

from __future__ import annotations

import asyncio
from collections import Counter
from dataclasses import dataclass
import sqlite3
from typing import Any, Iterable, Mapping

import httpx

from .config import settings
from .retag_legacy import _path_values, _read_only_connect
from .storage import connect, record_audit

# ``personal`` is not a target: a personal row needs an owner that is a verified
# identity, and this tool never invents one. ``workspace:<id>`` is not a target
# either, because wiki documents may only be global or personal on the write path
# and a workspace binding is the job of ``retag-legacy``.
TARGET_SCOPES = ("global", "restricted")
WIKI_COLLECTION = "knowledge_ops_wiki"
DEFAULT_ACTOR = "cli:rescope-legacy"
_AUDIT_PATH_LIMIT = 200


def is_supported_scope(scope: str | None) -> bool:
    value = str(scope or "")
    return value in ("global", "personal", "restricted") or value.startswith(
        "workspace:"
    )


@dataclass(frozen=True)
class RescopeRow:
    id: str
    path: str
    scope: str
    owner: str
    target: str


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
    clean: dict[str, str] = {}
    for source, target in mapping.items():
        source, target = str(source or "").strip(), str(target or "").strip()
        if not source:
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
                "SELECT id, path, scope, owner FROM wiki_docs WHERE scope=? ORDER BY id",
                (source,),
            ):
                rows.append(
                    RescopeRow(
                        id=str(row["id"]),
                        path=str(row["path"]),
                        scope=str(row["scope"]),
                        owner=str(row["owner"]),
                        target=clean[source],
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


def _document_filter(doc_id: str, path: str) -> dict[str, Any]:
    """Match every vector point that belongs to one wiki document."""
    paths = _path_values(path)
    clauses: list[dict[str, Any]] = [
        {"key": key, "match": {"any": paths}}
        for key in ("wikipath", "path", "source_file", "source_uri", "uri")
    ]
    clauses.extend(
        {"key": key, "match": {"value": doc_id}} for key in ("doc_id", "document_id")
    )
    return {"should": clauses}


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
    return int(response.json()["result"]["count"])


async def sync_qdrant_scopes(rows: Iterable[RescopeRow]) -> dict[str, Any]:
    """Set the ``scope`` payload of each row's points, only where it still is the old scope."""
    rows = tuple(rows)
    if not settings.enable_qdrant:
        return {"enabled": False, "collections": [], "documents": 0, "points": 0}
    collections = _wiki_collections()
    points = 0
    async with httpx.AsyncClient(timeout=20) as client:
        for row in rows:
            flt = {
                "must": [
                    {"key": "scope", "match": {"value": row.scope}},
                    _document_filter(row.id, row.path),
                ]
            }
            for collection in collections:
                matched = await _count(client, collection, flt)
                if not matched:
                    continue
                response = await client.post(
                    f"{_points_url(collection)}/payload?wait=true",
                    json={"payload": {"scope": row.target}, "filter": flt},
                )
                response.raise_for_status()
                points += matched
    return {
        "enabled": True,
        "collections": collections,
        "documents": len(rows),
        "points": points,
    }


def _apply_sqlite(plan: RescopePlan) -> int:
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
            updated += 1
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
    result: dict[str, Any] = {
        "mode": "apply" if apply else "dry-run",
        "mapping": dict(plan.mapping),
        "rows": len(plan.rows),
        "groups": plan.groups,
        "unmapped_unsupported": dict(plan.unmapped),
    }
    if not apply:
        result["would_update"] = len(plan.rows)
        return result
    if not str(actor or "").strip():
        raise ValueError("actor must not be empty")
    if not plan.rows:
        result.update(
            {
                "updated": 0,
                "qdrant": {
                    "enabled": bool(settings.enable_qdrant),
                    "collections": [],
                    "documents": 0,
                    "points": 0,
                },
            }
        )
        return result

    # Qdrant first, as in retag-legacy: if the external projection fails, the
    # SQLite rows are untouched and a retry is complete and idempotent.
    try:
        result["qdrant"] = asyncio.run(sync_qdrant_scopes(plan.rows))
    except httpx.HTTPError as exc:
        raise RuntimeError(
            f"Qdrant request failed ({type(exc).__name__}); nothing was written to SQLite"
        ) from exc
    result["updated"] = _apply_sqlite(plan)
    for source, target in plan.mapping:
        paths = sorted(row.path for row in plan.rows if row.scope == source)
        if not paths:
            continue
        record_audit(
            actor.strip(),
            "wiki.rescope_legacy",
            f"{source}->{target}",
            "success",
            {
                "count": len(paths),
                "paths": paths[:_AUDIT_PATH_LIMIT],
                "paths_truncated": len(paths) > _AUDIT_PATH_LIMIT,
            },
        )
    return result


async def _purge_points(
    documents: Iterable[tuple[str, str]], *, apply: bool
) -> dict[str, Any]:
    collections = _wiki_collections()
    matched_documents = 0
    points = 0
    async with httpx.AsyncClient(timeout=20) as client:
        for doc_id, path in documents:
            flt = _document_filter(doc_id, path)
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
                matched_documents += 1
                points += found
    return {
        "collections": collections,
        "documents_with_points": matched_documents,
        "points": points,
    }


def purge_tombstoned_vectors(
    *, apply: bool = False, actor: str = DEFAULT_ACTOR
) -> dict[str, Any]:
    """Delete the wiki vector points of documents that are already tombstoned.

    The governed deletion clears the SQLite body, its versions and its full-text
    rows, but it does not reach Qdrant. This removes what is left there. It only
    looks at documents whose ``lifecycle_state`` is ``tombstoned`` and only at
    the wiki collection. A dry run counts the points and deletes nothing.
    """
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
    }
    if not settings.enable_qdrant:
        result.update({"collections": [], "documents_with_points": 0, "points": 0})
        return result
    if apply and not str(actor or "").strip():
        raise ValueError("actor must not be empty")
    try:
        result.update(asyncio.run(_purge_points(documents, apply=apply)))
    except httpx.HTTPError as exc:
        raise RuntimeError(f"Qdrant request failed ({type(exc).__name__})") from exc
    if apply and result["points"]:
        record_audit(
            actor.strip(),
            "wiki.purge_tombstoned_vectors",
            WIKI_COLLECTION,
            "success",
            {
                "documents": result["documents_with_points"],
                "count": result["points"],
            },
        )
    return result
