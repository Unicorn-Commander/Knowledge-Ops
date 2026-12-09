from __future__ import annotations

import json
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


def _insert(rows=ROWS) -> None:
    from knowledge_ops.storage import connect, init_db

    init_db()
    with connect() as db:
        for doc_id, path, scope, owner in rows:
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


def _mark_tombstoned(doc_id: str) -> None:
    """Tombstone a row the governed path cannot reach (an unsupported scope)."""
    from knowledge_ops.storage import connect

    with connect() as db:
        db.execute(
            "UPDATE wiki_docs SET body='', title='[deleted]', lifecycle_state='tombstoned' WHERE id=?",
            (doc_id,),
        )


def _scopes() -> dict[str, str]:
    from knowledge_ops.storage import connect

    with connect() as db:
        return {
            str(row["id"]): str(row["scope"])
            for row in db.execute("SELECT id, scope FROM wiki_docs")
        }


def _audits(action: str) -> list[dict]:
    from knowledge_ops.storage import connect

    with connect() as db:
        return [
            {
                "actor": row["actor"],
                "resource": row["resource"],
                "outcome": row["outcome"],
                "details": json.loads(row["details_json"]),
            }
            for row in db.execute(
                "SELECT actor, resource, outcome, details_json FROM audit_events WHERE action=? ORDER BY id",
                (action,),
            )
        ]


class FakeQdrant:
    """An in-memory Qdrant that EVALUATES filters, so tests assert on point state."""

    def __init__(self, monkeypatch, module, points: dict[str, list[dict]], fail_after_writes=None):
        import knowledge_ops.config as config

        monkeypatch.setattr(config.settings, "enable_qdrant", True)
        monkeypatch.setattr(
            config.settings, "qdrant_collections", ["org_memory", "knowledge_ops_wiki"]
        )
        monkeypatch.setattr(config.settings, "qdrant_url", "http://qdrant.test:6333/")
        self.points = points
        self.writes: list[tuple[str, str]] = []
        self.fail_after_writes = fail_after_writes
        self._httpx = module.httpx
        fake = self

        class _Response:
            def __init__(self, body=None):
                self._body = body or {}

            def raise_for_status(self) -> None:
                return None

            def json(self) -> dict:
                return self._body

        class _Client:
            def __init__(self, **_kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

            async def post(self, url, json=None):
                prefix = "http://qdrant.test:6333/collections/"
                assert url.startswith(prefix), url
                collection, _, operation = url[len(prefix):].partition("/points/")
                hits = [p for p in fake.points.get(collection, []) if fake.match(p, json["filter"])]
                if operation == "count":
                    return _Response({"result": {"count": len(hits)}})
                if fake.fail_after_writes is not None and len(fake.writes) >= fake.fail_after_writes:
                    raise fake._httpx.ConnectError("no route")
                fake.writes.append((collection, operation))
                if operation == "payload?wait=true":
                    for point in hits:
                        point.update(json["payload"])
                elif operation == "delete?wait=true":
                    fake.points[collection] = [
                        p for p in fake.points[collection] if not fake.match(p, json["filter"])
                    ]
                else:
                    raise AssertionError(f"unexpected Qdrant operation {operation}")
                return _Response()

        monkeypatch.setattr(module.httpx, "AsyncClient", lambda **kwargs: _Client(**kwargs))

    def match(self, payload: dict, flt: dict) -> bool:
        def condition(clause: dict) -> bool:
            if "is_empty" in clause:
                return payload.get(clause["is_empty"]["key"]) in (None, [])
            if "key" not in clause:
                return self.match(payload, clause)
            wanted = clause["match"]
            value = payload.get(clause["key"])
            return value == wanted["value"] if "value" in wanted else value in wanted["any"]

        should = flt.get("should", [])
        return (
            all(condition(c) for c in flt.get("must", []))
            and not any(condition(c) for c in flt.get("must_not", []))
            and (not should or any(condition(c) for c in should))
        )

    def scopes(self, path: str, collection: str = "knowledge_ops_wiki") -> list[str]:
        return [p["scope"] for p in self.points[collection] if p["wikipath"] == path]


def _points(path: str, scope: str, count: int) -> list[dict]:
    return [
        {"wikipath": path, "path": path, "source_file": path, "scope": scope, "chunk_index": i}
        for i in range(count)
    ]


def test_mapping_rejects_supported_sources_bad_targets_and_malformed_pairs():
    from knowledge_ops.rescope_legacy import parse_mapping, validate_mapping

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
    # The library form keeps a source exactly as stored, odd whitespace included.
    assert validate_mapping({"global ": "restricted"}) == {"global ": "restricted"}


def test_dry_run_reports_plan_and_unmapped_scopes_without_writing(tmp_path, monkeypatch):
    _settings(tmp_path, monkeypatch)
    _insert()
    _mark_tombstoned("l2")
    from knowledge_ops.rescope_legacy import rescope_legacy

    before = _scopes()
    result = rescope_legacy({"legal": "restricted", "infrastructure": "global"})

    assert result == {
        "mode": "dry-run",
        "mapping": {"infrastructure": "global", "legal": "restricted"},
        "rows": 3,
        "tombstoned_rows": 1,
        "groups": [
            {"scope": "infrastructure", "owner": "aaron", "target": "global", "count": 1},
            {"scope": "legal", "owner": "magic-unicorn", "target": "restricted", "count": 2},
        ],
        "unmapped_unsupported": {"marketing": 1},
        "would_update": 3,
        "qdrant": {
            "enabled": False,
            "collections": [],
            "documents": 0,
            "points": 0,
            "skipped_tombstoned": 1,
        },
    }
    assert _scopes() == before
    assert _audits("wiki.rescope_legacy") == []
    assert _audits("wiki.rescope_legacy.run") == []


def test_empty_mapping_only_reports_unsupported_scopes(tmp_path, monkeypatch):
    _settings(tmp_path, monkeypatch)
    _insert(ROWS + [("e1", "empty-scope.md", "", "magic-unicorn")])
    from knowledge_ops.rescope_legacy import rescope_legacy

    result = rescope_legacy({})

    assert result["rows"] == 0
    # An empty scope is read as restricted, so it is not a locked row.
    assert result["unmapped_unsupported"] == {"infrastructure": 1, "legal": 2, "marketing": 1}


def test_dry_run_does_not_create_a_missing_database(tmp_path, monkeypatch):
    _settings(tmp_path, monkeypatch)
    import knowledge_ops.config as config
    from knowledge_ops.rescope_legacy import rescope_legacy

    with pytest.raises(ValueError, match="database does not exist"):
        rescope_legacy({"legal": "restricted"})
    assert not config.settings.db_path.exists()


def test_apply_changes_only_mapped_rows_is_idempotent_and_audited(tmp_path, monkeypatch):
    _settings(tmp_path, monkeypatch)
    _insert()
    from knowledge_ops.rescope_legacy import rescope_legacy
    from knowledge_ops.storage import connect

    mapping = {"legal": "restricted", "infrastructure": "global"}
    first = rescope_legacy(mapping, apply=True, actor="operator@example.test")
    second = rescope_legacy(mapping, apply=True, actor="operator@example.test")

    assert first["updated"] == 3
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
    # One event per document, each complete on its own, plus one per run.
    assert _audits("wiki.rescope_legacy") == [
        {
            "actor": "operator@example.test",
            "resource": "infrastructure/one.md",
            "outcome": "success",
            "details": {"doc_id": "i1", "from": "infrastructure", "to": "global"},
        },
        {
            "actor": "operator@example.test",
            "resource": "legal/one.md",
            "outcome": "success",
            "details": {"doc_id": "l1", "from": "legal", "to": "restricted"},
        },
        {
            "actor": "operator@example.test",
            "resource": "legal/two.md",
            "outcome": "success",
            "details": {"doc_id": "l2", "from": "legal", "to": "restricted"},
        },
    ]
    assert _audits("wiki.rescope_legacy.run") == [
        {
            "actor": "operator@example.test",
            "resource": "infrastructure->global,legal->restricted",
            "outcome": "success",
            "details": {"documents": "3", "qdrant_points": "0"},
        }
    ]


def test_apply_refuses_an_empty_actor_before_writing(tmp_path, monkeypatch):
    _settings(tmp_path, monkeypatch)
    _insert()
    from knowledge_ops.rescope_legacy import rescope_legacy

    before = _scopes()
    with pytest.raises(ValueError, match="actor must not be empty"):
        rescope_legacy({"legal": "restricted"}, apply=True, actor="  ")
    assert _scopes() == before


def test_a_row_that_changes_mid_apply_aborts_the_whole_transaction(tmp_path, monkeypatch):
    _settings(tmp_path, monkeypatch)
    _insert()
    import knowledge_ops.rescope_legacy as rescope
    from knowledge_ops.storage import connect

    plan = rescope.build_plan({"legal": "restricted"})
    with connect() as db:  # someone else rescopes the second row after the plan was read
        db.execute("UPDATE wiki_docs SET scope='global' WHERE id='l2'")
    with pytest.raises(ValueError, match="scope changed during apply: l2"):
        rescope._apply_sqlite(plan, "operator", 0)
    assert _scopes()["l1"] == "legal"  # the first row's update was rolled back
    assert _audits("wiki.rescope_legacy") == []


def test_unsupported_scope_is_unreadable_and_undeletable_until_rescoped(tmp_path, monkeypatch):
    """The defect this tool exists for: default-deny also locks the administrator out."""
    _settings(tmp_path, monkeypatch)
    _insert()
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
        row = db.execute("SELECT body, lifecycle_state FROM wiki_docs WHERE id='l1'").fetchone()
    assert tuple(row) == ("", "tombstoned")
    # A scope nobody mapped stays denied to everyone.
    assert can_read_record(admin, {"id": "x1", "scope": "marketing", "owner": "a"}) is False


def test_only_an_administrator_may_delete_a_restricted_document(tmp_path, monkeypatch):
    _settings(tmp_path, monkeypatch)
    _insert()
    from knowledge_ops.authorization import AuthorizationError, Principal, can_read_record
    from knowledge_ops.storage import connect
    from knowledge_ops.wiki import tombstone_doc

    # Not an administrator, yet holds every scope short of it (a token can carry these).
    editor = Principal(
        subject="editor",
        scopes=frozenset({"read:knowledge", "write:knowledge", "read:knowledge:restricted"}),
        roles=frozenset({"knowledge-editor"}),
        identities=frozenset({"editor"}),
    )
    assert editor.is_admin is False
    assert can_read_record(editor, {"id": "r1", "scope": "restricted", "owner": "x"}) is True
    with pytest.raises(AuthorizationError, match="requires knowledge-admin"):
        tombstone_doc("r1", principal=editor, reason="should be refused")
    with connect() as db:
        row = db.execute("SELECT body, lifecycle_state FROM wiki_docs WHERE id='r1'").fetchone()
    assert tuple(row) == ("body for restricted-one.md", "active")


def test_qdrant_scope_sync_moves_exactly_the_mapped_documents_points(tmp_path, monkeypatch):
    _settings(tmp_path, monkeypatch)
    _insert()
    import knowledge_ops.rescope_legacy as rescope

    fake = FakeQdrant(monkeypatch, rescope, {
        "knowledge_ops_wiki": (
            _points("legal/one.md", "legal", 4)
            + _points("infrastructure/one.md", "infrastructure", 3)
            + _points("global-one.md", "global", 2)
            + _points("odd/one.md", "marketing", 2)
            # look-alike names that belong to OTHER documents
            + _points("openwiki/legal/one.md", "legal", 1)
            + _points("wiki/legal/one.md", "legal", 1)
        ),
        "org_memory": _points("legal/one.md", "legal", 5),
    })
    mapping = {"legal": "restricted", "infrastructure": "global"}

    dry = rescope.rescope_legacy(mapping)
    assert dry["qdrant"] == {
        "enabled": True,
        "collections": ["knowledge_ops_wiki"],
        "documents": 2,
        "points": 7,
        "skipped_tombstoned": 0,
    }
    assert fake.writes == []
    assert fake.scopes("legal/one.md") == ["legal"] * 4

    applied = rescope.rescope_legacy(mapping, apply=True, actor="operator")

    assert applied["qdrant"]["points"] == 7
    assert fake.scopes("legal/one.md") == ["restricted"] * 4
    assert fake.scopes("infrastructure/one.md") == ["global"] * 3
    assert fake.scopes("global-one.md") == ["global"] * 2
    assert fake.scopes("odd/one.md") == ["marketing"] * 2
    assert fake.scopes("openwiki/legal/one.md") == ["legal"]
    assert fake.scopes("wiki/legal/one.md") == ["legal"]
    assert fake.scopes("legal/one.md", "org_memory") == ["legal"] * 5
    assert {collection for collection, _ in fake.writes} == {"knowledge_ops_wiki"}
    assert _audits("wiki.rescope_legacy.run")[0]["details"] == {
        "documents": "3",
        "qdrant_points": "7",
    }


def test_retry_with_a_different_mapping_converges_after_a_partial_failure(tmp_path, monkeypatch):
    _settings(tmp_path, monkeypatch)
    _insert()
    import knowledge_ops.rescope_legacy as rescope

    fake = FakeQdrant(
        monkeypatch,
        rescope,
        {"knowledge_ops_wiki": _points("legal/one.md", "legal", 2) + _points("legal/two.md", "legal", 2)},
        fail_after_writes=1,
    )
    before = _scopes()
    with pytest.raises(RuntimeError, match="SQLite was not changed"):
        rescope.rescope_legacy({"legal": "global"}, apply=True, actor="operator")

    # One document's points were widened before the failure; SQLite is untouched.
    assert fake.scopes("legal/one.md") == ["global"] * 2
    assert fake.scopes("legal/two.md") == ["legal"] * 2
    assert _scopes() == before
    assert [a["outcome"] for a in _audits("wiki.rescope_legacy.run")] == ["failed"]

    # The operator corrects the mapping. Every point must end on the NEW target.
    fake.fail_after_writes = None
    rescope.rescope_legacy({"legal": "restricted"}, apply=True, actor="operator")

    assert fake.scopes("legal/one.md") == ["restricted"] * 2
    assert fake.scopes("legal/two.md") == ["restricted"] * 2
    assert _scopes()["l1"] == _scopes()["l2"] == "restricted"


def test_tombstoned_rows_are_rescoped_in_sqlite_but_their_points_are_never_widened(tmp_path, monkeypatch):
    _settings(tmp_path, monkeypatch)
    _insert()
    _mark_tombstoned("i1")
    import knowledge_ops.rescope_legacy as rescope

    fake = FakeQdrant(monkeypatch, rescope, {
        "knowledge_ops_wiki": _points("infrastructure/one.md", "infrastructure", 3),
    })
    result = rescope.rescope_legacy({"infrastructure": "global"}, apply=True, actor="operator")

    assert result["tombstoned_rows"] == 1
    assert result["qdrant"]["skipped_tombstoned"] == 1
    assert result["qdrant"]["points"] == 0
    assert _scopes()["i1"] == "global"
    # The deleted text still sits in these points: they stay on the old, unreadable scope.
    assert fake.scopes("infrastructure/one.md") == ["infrastructure"] * 3
    assert fake.writes == []


def test_a_point_whose_path_keys_disagree_or_sits_on_a_private_scope_is_never_touched(tmp_path, monkeypatch):
    _settings(tmp_path, monkeypatch)
    _insert()
    import knowledge_ops.rescope_legacy as rescope

    mixed = {"wikipath": "openwiki/legal/one.md", "path": "openwiki/legal/one.md",
             "source_file": "legal/one.md", "scope": "legal", "chunk_index": 0}
    private = {"wikipath": "legal/one.md", "path": "legal/one.md",
               "source_file": "legal/one.md", "scope": "personal", "chunk_index": 1}
    only_one_key = {"wikipath": "legal/one.md", "scope": "legal", "chunk_index": 2}
    fake = FakeQdrant(monkeypatch, rescope, {
        "knowledge_ops_wiki": _points("legal/one.md", "legal", 2) + [mixed, private, only_one_key],
    })

    result = rescope.rescope_legacy({"legal": "global"}, apply=True, actor="operator")

    assert result["qdrant"]["points"] == 3  # the two ordinary points and the one-key point
    assert mixed["scope"] == "legal"  # names another document in two of three keys
    assert private["scope"] == "personal"  # never widened, whatever the path says
    assert only_one_key["scope"] == "global"  # absent keys are fine, disagreeing keys are not

    # The same rule guards the deletion.
    from knowledge_ops.authorization import system_principal
    from knowledge_ops.wiki import tombstone_doc

    tombstone_doc("l1", principal=system_principal(), reason="retention request")
    purged = rescope.purge_tombstoned_vectors(apply=True, actor="operator")

    assert purged["points"] == 4  # two ordinary, the private one, the one-key one
    assert fake.points["knowledge_ops_wiki"] == [mixed]


def test_sqlite_failure_after_qdrant_is_audited_and_reported(tmp_path, monkeypatch):
    _settings(tmp_path, monkeypatch)
    _insert()
    import sqlite3

    import knowledge_ops.rescope_legacy as rescope

    fake = FakeQdrant(monkeypatch, rescope, {"knowledge_ops_wiki": _points("legal/one.md", "legal", 2)})

    def _locked(*_args, **_kwargs):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(rescope, "_apply_sqlite", _locked)
    before = _scopes()
    with pytest.raises(RuntimeError, match="2 vector point.s. already carry the target"):
        rescope.rescope_legacy({"legal": "restricted"}, apply=True, actor="operator")

    assert _scopes() == before
    assert fake.scopes("legal/one.md") == ["restricted"] * 2
    assert _audits("wiki.rescope_legacy.run") == [
        {
            "actor": "operator",
            "resource": "legal->restricted",
            "outcome": "failed",
            "details": {"stage": "sqlite", "error": "OperationalError", "qdrant_points": "2"},
        }
    ]


def test_dry_run_still_prints_the_plan_when_qdrant_is_unreachable(tmp_path, monkeypatch):
    _settings(tmp_path, monkeypatch)
    _insert()
    import knowledge_ops.rescope_legacy as rescope

    FakeQdrant(monkeypatch, rescope, {"knowledge_ops_wiki": []}, fail_after_writes=0)

    class _Down:
        def __init__(self, **_kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def post(self, url, json=None):
            raise rescope.httpx.ConnectError("no route")

    monkeypatch.setattr(rescope.httpx, "AsyncClient", lambda **kwargs: _Down(**kwargs))
    result = rescope.rescope_legacy({"legal": "restricted"})

    assert result["would_update"] == 2
    assert result["qdrant"] == {"enabled": True, "error": "Qdrant request failed (ConnectError)"}


def test_missing_wiki_collection_is_an_error_not_a_silent_skip(tmp_path, monkeypatch):
    _settings(tmp_path, monkeypatch)
    _insert()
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


def test_purge_deletes_only_the_exact_paths_of_tombstoned_documents(tmp_path, monkeypatch):
    _settings(tmp_path, monkeypatch)
    # A manual page and an OpenWiki page that share a file name, plus a wiki/ look-alike.
    _insert(ROWS + [
        ("o1", "openwiki/global-one.md", "global", "magic-unicorn"),
        ("w1", "wiki/global-one.md", "global", "magic-unicorn"),
    ])
    _tombstone("g1")
    _tombstone("r1")
    import knowledge_ops.rescope_legacy as rescope

    fake = FakeQdrant(monkeypatch, rescope, {
        "knowledge_ops_wiki": (
            _points("global-one.md", "global", 5)
            + _points("openwiki/global-one.md", "global", 4)  # LIVE document o1
            + _points("wiki/global-one.md", "global", 3)  # LIVE document w1
            + _points("legal/one.md", "legal", 9)  # LIVE document l1
        ),
        "org_memory": _points("global-one.md", "global", 6),
    })

    dry = rescope.purge_tombstoned_vectors()

    assert dry == {
        "mode": "dry-run",
        "tombstoned_documents": 2,
        "enabled": True,
        "collections": ["knowledge_ops_wiki"],
        "documents_with_points": 1,
        "points": 5,
    }
    assert fake.writes == []
    assert len(fake.points["knowledge_ops_wiki"]) == 21

    applied = rescope.purge_tombstoned_vectors(apply=True, actor="operator@example.test")

    assert applied["points"] == 5
    assert fake.scopes("global-one.md") == []
    assert len(fake.scopes("openwiki/global-one.md")) == 4
    assert len(fake.scopes("wiki/global-one.md")) == 3
    assert len(fake.scopes("legal/one.md")) == 9
    assert len(fake.points["org_memory"]) == 6
    assert _audits("wiki.purge_tombstoned_vectors") == [
        {
            "actor": "operator@example.test",
            "resource": "global-one.md",
            "outcome": "success",
            "details": {"doc_id": "g1", "points": "5", "collection": "knowledge_ops_wiki"},
        }
    ]
    assert rescope.purge_tombstoned_vectors(apply=True, actor="operator")["points"] == 0


def test_purge_leaves_a_republished_path_alone(tmp_path, monkeypatch):
    """A tombstoned page whose path was re-published belongs to the live page again."""
    _settings(tmp_path, monkeypatch)
    _insert()
    _tombstone("g1")
    from knowledge_ops.storage import connect
    from knowledge_ops.wiki import publish_receiver_doc

    # The receiver path archives the tombstoned row under a new path and
    # publishes a replacement, with a new id, at the original path.
    publish_receiver_doc(
        "global-one.md", "# back again", scope="global", owner="magic-unicorn"
    )
    with connect() as db:
        rows = {
            str(row["path"]): str(row["lifecycle_state"])
            for row in db.execute("SELECT path, lifecycle_state FROM wiki_docs WHERE path LIKE 'global-one%'")
        }
    assert rows == {"global-one.md": "active", "global-one.tombstoned-g1.md": "tombstoned"}
    import knowledge_ops.rescope_legacy as rescope

    fake = FakeQdrant(monkeypatch, rescope, {"knowledge_ops_wiki": _points("global-one.md", "global", 5)})
    result = rescope.purge_tombstoned_vectors(apply=True, actor="operator")

    assert result["tombstoned_documents"] == 1
    assert result["points"] == 0
    assert len(fake.scopes("global-one.md")) == 5
    assert fake.writes == []


def test_purge_records_what_it_deleted_before_a_failure(tmp_path, monkeypatch):
    _settings(tmp_path, monkeypatch)
    _insert()
    _tombstone("g1")
    _tombstone("r1")
    import knowledge_ops.rescope_legacy as rescope

    FakeQdrant(
        monkeypatch,
        rescope,
        {"knowledge_ops_wiki": _points("global-one.md", "global", 2) + _points("restricted-one.md", "restricted", 2)},
        fail_after_writes=1,
    )
    with pytest.raises(RuntimeError, match="Qdrant request failed"):
        rescope.purge_tombstoned_vectors(apply=True, actor="operator")
    assert [a["resource"] for a in _audits("wiki.purge_tombstoned_vectors")] == ["global-one.md"]


def test_purge_without_qdrant_reports_disabled(tmp_path, monkeypatch):
    _settings(tmp_path, monkeypatch)
    _insert()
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
    _insert()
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


def test_cli_dry_run_apply_and_error_message(tmp_path, monkeypatch, capsys):
    _settings(tmp_path, monkeypatch)
    _insert()
    import sys

    import knowledge_ops.cli as cli

    monkeypatch.setattr(sys, "argv", ["knowledge-ops", "rescope-legacy", "--map", "legal=restricted"])
    cli.main()
    dry = json.loads(capsys.readouterr().out)
    assert (dry["mode"], dry["would_update"]) == ("dry-run", 2)
    assert _scopes()["l1"] == "legal"

    monkeypatch.setattr(
        sys, "argv",
        ["knowledge-ops", "rescope-legacy", "--map", "legal=restricted", "--actor", "ops", "--apply"],
    )
    cli.main()
    applied = json.loads(capsys.readouterr().out)
    assert (applied["mode"], applied["updated"]) == ("apply", 2)
    assert _scopes()["l1"] == "restricted"

    monkeypatch.setattr(sys, "argv", ["knowledge-ops", "rescope-legacy", "--map", "global=restricted"])
    with pytest.raises(SystemExit, match="rescope-legacy: scope 'global' is supported"):
        cli.main()

    monkeypatch.setattr(sys, "argv", ["knowledge-ops", "purge-tombstoned-vectors"])
    cli.main()
    assert json.loads(capsys.readouterr().out)["mode"] == "dry-run"
