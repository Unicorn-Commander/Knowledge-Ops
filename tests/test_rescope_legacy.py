from __future__ import annotations

import asyncio
from pathlib import Path

import pytest


def _settings(tmp_path: Path, monkeypatch) -> None:
    import knowledge_ops.config as config

    monkeypatch.setattr(config.settings, "data_dir", tmp_path / "data")
    monkeypatch.setattr(
        config.settings, "db_path", tmp_path / "data" / "knowledge.sqlite3"
    )
    monkeypatch.setattr(config.settings, "wiki_dir", tmp_path / "wiki")
    monkeypatch.setattr(
        config.settings,
        "openwiki_staging_dir",
        tmp_path / "data" / "openwiki" / "staging",
    )
    monkeypatch.setattr(config.settings, "enable_qdrant", False)


ROWS = [
    ("g1", "global-one.md", "global", "magic-unicorn"),
    ("p1", "personal-one.md", "personal", "aaron"),
    ("r1", "restricted-one.md", "restricted", "magic-unicorn"),
    ("l1", "legal/one.md", "legal", "magic-unicorn"),
    ("l2", "legal/two.md", "legal", "magic-unicorn"),
    ("i1", "infrastructure/one.md", "infrastructure", "aaron"),
    ("x1", "odd/one.md", "marketing", "magic-unicorn"),
]


def _insert_rows() -> None:
    from knowledge_ops.storage import connect, init_db

    init_db()
    with connect() as db:
        for doc_id, path, scope, owner in ROWS:
            db.execute(
                """INSERT INTO wiki_docs(
                     id, path, title, body, scope, owner, created_at, updated_at,
                     valid_from, valid_until, supersedes_id, lifecycle_state,
                     tombstoned_at, tombstone_reason, review_due_at,
                     visibility_workspace_id, visibility_project_id
                   ) VALUES (?, ?, ?, ?, ?, ?, '2026-07-10T00:00:00+00:00',
                             '2026-07-10T00:00:00+00:00', '2026-07-10T00:00:00+00:00',
                             NULL, NULL, 'active', NULL, NULL, NULL, NULL, NULL)""",
                (doc_id, path, path, f"body for {path}", scope, owner),
            )


def _scopes() -> dict[str, str]:
    from knowledge_ops.storage import connect

    with connect() as db:
        return {
            str(row["id"]): str(row["scope"])
            for row in db.execute("SELECT id, scope FROM wiki_docs")
        }


def test_mapping_rejects_supported_sources_bad_targets_and_malformed_pairs():
    from knowledge_ops.rescope_legacy import parse_mapping

    assert parse_mapping(["legal=restricted", " infrastructure = global "]) == {
        "legal": "restricted",
        "infrastructure": "global",
    }
    for supported in ("global", "personal", "restricted", "workspace:acme"):
        with pytest.raises(ValueError, match="is supported"):
            parse_mapping([f"{supported}=restricted"])
    for target in ("personal", "workspace:acme", "legal", ""):
        with pytest.raises(ValueError, match="target scope must be one of"):
            parse_mapping([f"legal={target}"])
    with pytest.raises(ValueError, match="FROM=TO"):
        parse_mapping(["legal"])
    with pytest.raises(ValueError, match="mapped twice"):
        parse_mapping(["legal=restricted", "legal=global"])
    with pytest.raises(ValueError, match="must not be empty"):
        parse_mapping(["=global"])


def test_dry_run_reports_plan_and_unmapped_scopes_without_writing(
    tmp_path, monkeypatch
):
    _settings(tmp_path, monkeypatch)
    _insert_rows()
    from knowledge_ops.rescope_legacy import rescope_legacy
    from knowledge_ops.storage import audit_rows

    before = _scopes()
    result = rescope_legacy({"legal": "restricted", "infrastructure": "global"})

    assert result == {
        "mode": "dry-run",
        "mapping": {"infrastructure": "global", "legal": "restricted"},
        "rows": 3,
        "groups": [
            {"scope": "infrastructure", "owner": "aaron", "target": "global", "count": 1},
            {
                "scope": "legal",
                "owner": "magic-unicorn",
                "target": "restricted",
                "count": 2,
            },
        ],
        "unmapped_unsupported": {"marketing": 1},
        "would_update": 3,
    }
    assert _scopes() == before
    assert not [row for row in audit_rows() if row["action"] == "wiki.rescope_legacy"]


def test_empty_mapping_only_reports_unsupported_scopes(tmp_path, monkeypatch):
    _settings(tmp_path, monkeypatch)
    _insert_rows()
    from knowledge_ops.rescope_legacy import rescope_legacy

    result = rescope_legacy({})

    assert result["rows"] == 0
    assert result["unmapped_unsupported"] == {
        "infrastructure": 1,
        "legal": 2,
        "marketing": 1,
    }


def test_dry_run_does_not_create_a_missing_database(tmp_path, monkeypatch):
    _settings(tmp_path, monkeypatch)
    import knowledge_ops.config as config
    from knowledge_ops.rescope_legacy import rescope_legacy

    with pytest.raises(ValueError, match="database does not exist"):
        rescope_legacy({"legal": "restricted"})
    assert not config.settings.db_path.exists()


def test_apply_changes_only_mapped_rows_is_idempotent_and_audited(
    tmp_path, monkeypatch
):
    _settings(tmp_path, monkeypatch)
    _insert_rows()
    from knowledge_ops.rescope_legacy import rescope_legacy
    from knowledge_ops.storage import audit_rows, connect

    mapping = {"legal": "restricted", "infrastructure": "global"}
    first = rescope_legacy(mapping, apply=True, actor="operator@example.test")
    second = rescope_legacy(mapping, apply=True, actor="operator@example.test")

    assert first["updated"] == 3
    assert first["qdrant"] == {
        "enabled": False,
        "collections": [],
        "documents": 0,
        "points": 0,
    }
    assert second["rows"] == 0
    assert second["updated"] == 0
    assert _scopes() == {
        "g1": "global",
        "p1": "personal",
        "r1": "restricted",
        "l1": "restricted",
        "l2": "restricted",
        "i1": "global",
        "x1": "marketing",
    }
    with connect() as db:
        untouched = db.execute(
            "SELECT body, owner, updated_at, lifecycle_state FROM wiki_docs WHERE id='l1'"
        ).fetchone()
    assert tuple(untouched) == (
        "body for legal/one.md",
        "magic-unicorn",
        "2026-07-10T00:00:00+00:00",
        "active",
    )
    audits = [row for row in audit_rows() if row["action"] == "wiki.rescope_legacy"]
    assert sorted((row["resource"], row["actor"], row["outcome"]) for row in audits) == [
        ("infrastructure->global", "operator@example.test", "success"),
        ("legal->restricted", "operator@example.test", "success"),
    ]


def test_apply_refuses_an_empty_actor_before_writing(tmp_path, monkeypatch):
    _settings(tmp_path, monkeypatch)
    _insert_rows()
    from knowledge_ops.rescope_legacy import rescope_legacy

    before = _scopes()
    with pytest.raises(ValueError, match="actor must not be empty"):
        rescope_legacy({"legal": "restricted"}, apply=True, actor="  ")
    assert _scopes() == before


def test_unsupported_scope_is_unreadable_and_undeletable_until_rescoped(
    tmp_path, monkeypatch
):
    """The defect this tool exists for: default-deny also locks the administrator out."""
    _settings(tmp_path, monkeypatch)
    _insert_rows()
    from knowledge_ops.authorization import (
        AuthorizationError,
        Principal,
        can_read_record,
        system_principal,
    )
    from knowledge_ops.rescope_legacy import rescope_legacy
    from knowledge_ops.storage import connect
    from knowledge_ops.wiki import tombstone_doc

    admin = system_principal()
    reader = Principal(
        subject="reader",
        scopes=frozenset({"read:knowledge"}),
        roles=frozenset({"knowledge-reader"}),
        identities=frozenset({"reader"}),
    )
    legal = {"id": "l1", "scope": "legal", "owner": "magic-unicorn"}
    assert can_read_record(admin, legal) is False
    with pytest.raises(AuthorizationError, match="outside the caller's visibility"):
        tombstone_doc("l1", principal=admin, reason="moved to the system of record")

    rescope_legacy({"legal": "restricted"}, apply=True)

    restricted = {"id": "l1", "scope": "restricted", "owner": "magic-unicorn"}
    assert can_read_record(admin, restricted) is True
    assert can_read_record(reader, restricted) is False
    tombstone_doc("l1", principal=admin, reason="moved to the system of record")
    with connect() as db:
        row = db.execute(
            "SELECT body, lifecycle_state FROM wiki_docs WHERE id='l1'"
        ).fetchone()
    assert tuple(row) == ("", "tombstoned")
    # A scope nobody mapped stays denied to everyone.
    assert can_read_record(admin, {"id": "x1", "scope": "marketing", "owner": "a"}) is False


class _Response:
    def __init__(self, count: int = 0):
        self._count = count

    def raise_for_status(self) -> None:
        return None

    def json(self) -> dict:
        return {"result": {"count": self._count}}


def _fake_qdrant(monkeypatch, module, counts: dict[str, int]):
    """Record every call; answer a count by the document path named in the filter."""
    import knowledge_ops.config as config

    monkeypatch.setattr(config.settings, "enable_qdrant", True)
    monkeypatch.setattr(
        config.settings, "qdrant_collections", ["org_memory", "knowledge_ops_wiki"]
    )
    monkeypatch.setattr(config.settings, "qdrant_url", "http://qdrant.test:6333/")
    calls: list[tuple[str, dict]] = []

    def _paths(flt: dict) -> list[str]:
        document = flt["must"][1] if "must" in flt else flt
        return document["should"][0]["match"]["any"]

    class _Client:
        def __init__(self, **_kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def post(self, url, json=None):
            calls.append((url, json))
            if url.endswith("/points/count"):
                hit = next((p for p in _paths(json["filter"]) if p in counts), None)
                return _Response(counts.get(hit, 0))
            return _Response()

    monkeypatch.setattr(module.httpx, "AsyncClient", lambda **kwargs: _Client(**kwargs))
    return calls


def test_qdrant_scope_sync_only_touches_points_still_on_the_old_scope(
    tmp_path, monkeypatch
):
    _settings(tmp_path, monkeypatch)
    _insert_rows()
    import knowledge_ops.rescope_legacy as rescope

    calls = _fake_qdrant(monkeypatch, rescope, {"legal/one.md": 4, "infrastructure/one.md": 3})
    plan = rescope.build_plan({"legal": "restricted", "infrastructure": "global"})
    result = asyncio.run(rescope.sync_qdrant_scopes(plan.rows))

    assert result == {
        "enabled": True,
        "collections": ["knowledge_ops_wiki"],
        "documents": 3,
        "points": 7,
    }
    base = "http://qdrant.test:6333/collections/knowledge_ops_wiki/points"
    assert {url for url, _ in calls} == {f"{base}/count", f"{base}/payload?wait=true"}
    writes = [body for url, body in calls if url.endswith("/payload?wait=true")]
    # legal/two.md has no points, so it gets a count and no write.
    assert len(writes) == 2
    by_target = {body["payload"]["scope"]: body["filter"] for body in writes}
    assert set(by_target) == {"restricted", "global"}
    legal_filter = by_target["restricted"]
    assert legal_filter["must"][0] == {"key": "scope", "match": {"value": "legal"}}
    assert {
        "key": "wikipath",
        "match": {"any": ["legal/one.md", "openwiki/legal/one.md", "wiki/legal/one.md"]},
    } in legal_filter["must"][1]["should"]
    assert {"key": "doc_id", "match": {"value": "l1"}} in legal_filter["must"][1]["should"]
    assert all(set(body["payload"]) == {"scope"} for body in writes)


def test_qdrant_failure_leaves_sqlite_untouched(tmp_path, monkeypatch):
    _settings(tmp_path, monkeypatch)
    _insert_rows()
    import knowledge_ops.config as config
    import knowledge_ops.rescope_legacy as rescope

    monkeypatch.setattr(config.settings, "enable_qdrant", True)
    monkeypatch.setattr(config.settings, "qdrant_collections", ["knowledge_ops_wiki"])

    class _Broken:
        def __init__(self, **_kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def post(self, url, json=None):
            raise rescope.httpx.ConnectError("no route")

    monkeypatch.setattr(rescope.httpx, "AsyncClient", lambda **kwargs: _Broken(**kwargs))
    before = _scopes()
    with pytest.raises(RuntimeError, match="nothing was written to SQLite"):
        rescope.rescope_legacy({"legal": "restricted"}, apply=True)
    assert _scopes() == before


def test_missing_wiki_collection_is_an_error_not_a_silent_skip(tmp_path, monkeypatch):
    _settings(tmp_path, monkeypatch)
    _insert_rows()
    import knowledge_ops.config as config
    import knowledge_ops.rescope_legacy as rescope

    monkeypatch.setattr(config.settings, "enable_qdrant", True)
    monkeypatch.setattr(config.settings, "qdrant_collections", ["org_memory"])
    before = _scopes()
    with pytest.raises(RuntimeError, match="knowledge_ops_wiki is not configured"):
        rescope.rescope_legacy({"legal": "restricted"}, apply=True)
    assert _scopes() == before


def _tombstone(doc_id: str) -> None:
    from knowledge_ops.authorization import system_principal
    from knowledge_ops.wiki import tombstone_doc

    tombstone_doc(doc_id, principal=system_principal(), reason="retention request")


def test_purge_counts_on_dry_run_and_deletes_only_tombstoned_documents(
    tmp_path, monkeypatch
):
    _settings(tmp_path, monkeypatch)
    _insert_rows()
    _tombstone("g1")
    _tombstone("r1")
    import knowledge_ops.rescope_legacy as rescope
    from knowledge_ops.storage import audit_rows

    calls = _fake_qdrant(
        monkeypatch, rescope, {"global-one.md": 5, "legal/one.md": 9, "personal-one.md": 2}
    )
    dry = rescope.purge_tombstoned_vectors()

    assert dry == {
        "mode": "dry-run",
        "tombstoned_documents": 2,
        "enabled": True,
        "collections": ["knowledge_ops_wiki"],
        "documents_with_points": 1,
        "points": 5,
    }
    assert all(url.endswith("/points/count") for url, _ in calls)

    calls.clear()
    applied = rescope.purge_tombstoned_vectors(apply=True, actor="operator@example.test")

    assert applied["points"] == 5
    deletes = [body for url, body in calls if url.endswith("/points/delete?wait=true")]
    assert len(deletes) == 1
    assert deletes[0]["filter"]["should"][0] == {
        "key": "wikipath",
        "match": {"any": ["global-one.md", "openwiki/global-one.md", "wiki/global-one.md"]},
    }
    # Live documents are never named in any request, counted or deleted.
    named = {path for _, body in calls for path in body["filter"]["should"][0]["match"]["any"]}
    assert named == {
        "global-one.md", "openwiki/global-one.md", "wiki/global-one.md",
        "restricted-one.md", "openwiki/restricted-one.md", "wiki/restricted-one.md",
    }
    audits = [row for row in audit_rows() if row["action"] == "wiki.purge_tombstoned_vectors"]
    assert [(row["actor"], row["resource"]) for row in audits] == [
        ("operator@example.test", "knowledge_ops_wiki")
    ]


def test_purge_without_qdrant_reports_disabled(tmp_path, monkeypatch):
    _settings(tmp_path, monkeypatch)
    _insert_rows()
    _tombstone("g1")
    from knowledge_ops.rescope_legacy import purge_tombstoned_vectors

    assert purge_tombstoned_vectors(apply=True) == {
        "mode": "apply",
        "tombstoned_documents": 1,
        "enabled": False,
        "collections": [],
        "documents_with_points": 0,
        "points": 0,
    }


def test_operations_snapshot_reports_unsupported_scope_documents(tmp_path, monkeypatch):
    _settings(tmp_path, monkeypatch)
    _insert_rows()
    from knowledge_ops.operations import operations_snapshot
    from knowledge_ops.rescope_legacy import rescope_legacy

    assert operations_snapshot()["unsupported_scope_documents"] == {
        "infrastructure": 1,
        "legal": 2,
        "marketing": 1,
    }
    rescope_legacy(
        {"legal": "restricted", "infrastructure": "global", "marketing": "restricted"},
        apply=True,
    )
    assert operations_snapshot()["unsupported_scope_documents"] == {}
