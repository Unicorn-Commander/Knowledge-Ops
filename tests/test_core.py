from knowledge_ops.metrics import record_metric, render_metric_chart
from knowledge_ops.text import chunk_text, lexical_score
from knowledge_ops.wiki import search_wiki, upsert_doc


def test_chunk_text_overlaps_long_text():
    chunks = chunk_text("alpha " * 500, max_chars=200, overlap=20)
    assert len(chunks) > 1
    assert all(chunks)


def test_lexical_score_matches_title_and_body():
    assert lexical_score("Magic Unicorn sovereign AI", "sovereign AI you own", "Magic Unicorn") > 0
    assert lexical_score("unrelated", "sovereign AI you own", "Magic Unicorn") == 0


def test_wiki_upsert_and_search(tmp_path, monkeypatch):
    from knowledge_ops.authorization import system_principal
    import knowledge_ops.config as config
    import knowledge_ops.storage as storage
    import knowledge_ops.wiki as wiki

    monkeypatch.setattr(config.settings, "data_dir", tmp_path)
    monkeypatch.setattr(config.settings, "wiki_dir", tmp_path / "wiki")
    monkeypatch.setattr(config.settings, "openwiki_staging_dir", tmp_path / "openwiki" / "staging")
    monkeypatch.setattr(config.settings, "db_path", tmp_path / "knowledge.sqlite3")
    monkeypatch.setattr(storage.settings, "data_dir", tmp_path)
    monkeypatch.setattr(storage.settings, "wiki_dir", tmp_path / "wiki")
    monkeypatch.setattr(storage.settings, "db_path", tmp_path / "knowledge.sqlite3")
    monkeypatch.setattr(wiki.settings, "wiki_dir", tmp_path / "wiki")

    doc_id = upsert_doc("test/doc.md", "# Test Doc\n\nMagic Unicorn builds sovereign AI.")
    hits = search_wiki("sovereign AI", k=3, principal=system_principal())
    assert doc_id
    assert hits
    assert hits[0].source == "wiki"


def test_metric_chart(tmp_path, monkeypatch):
    import knowledge_ops.config as config
    import knowledge_ops.storage as storage

    monkeypatch.setattr(config.settings, "data_dir", tmp_path)
    monkeypatch.setattr(config.settings, "db_path", tmp_path / "metrics.sqlite3")
    monkeypatch.setattr(config.settings, "wiki_dir", tmp_path / "wiki")
    monkeypatch.setattr(config.settings, "openwiki_staging_dir", tmp_path / "openwiki" / "staging")
    monkeypatch.setattr(storage.settings, "data_dir", tmp_path)
    monkeypatch.setattr(storage.settings, "db_path", tmp_path / "metrics.sqlite3")

    record_metric("latency", 3.6, {"model": "qwen"})
    svg = render_metric_chart("latency")
    assert "<svg" in svg
    assert "latency" in svg


def test_config_defaults_carry_no_internal_hostnames(tmp_path):
    """KO-NEUTRAL-DEFAULTS-1: a fresh install must not inherit our hosts.

    Runs in a subprocess with a scrubbed environment: scalar Settings fields
    freeze their env read when knowledge_ops.config is imported, so swapping
    os.environ in-process cannot prove the shipped default.
    """
    import os
    import subprocess
    import sys
    import textwrap
    from pathlib import Path

    root = Path(__file__).resolve().parent.parent
    script = textwrap.dedent(
        """
        from knowledge_ops.config import Settings

        defaults = Settings()
        blob = "\\n".join([
            defaults.api_oidc_jwks_url,
            ",".join(defaults.api_trusted_issuers),
            defaults.mcp_jwks_url,
            ",".join(defaults.mcp_trusted_issuers),
            defaults.falkordb_url,
            defaults.falkordb_graph,
            ",".join(defaults.falkordb_graphs),
            ",".join(sorted(defaults.falkordb_global_graphs)),
        ])
        for fragment in (
            "magicunicorn",
            "unicorncommander",
            "unicorn-falkordb",
            "magic_unicorn_inc",
            "majiks_research",
        ):
            assert fragment not in blob, f"default still carries {fragment!r}: {blob}"
        """
    )
    env = {
        "PATH": os.environ.get("PATH", ""),
        "HOME": str(tmp_path),
        "PYTHONPATH": str(root),
    }
    result = subprocess.run(
        [sys.executable, "-c", script],
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, result.stderr


def test_falkordb_global_graphs_default_fails_closed(tmp_path):
    """R2-1/R2-2: the shipped default for KNOWLEDGE_OPS_FALKORDB_GLOBAL_GRAPHS
    is an empty set, so with the env unset every graph classify_graph() sees must
    be restricted — nothing is org-global unless the operator lists it (fail
    closed). A non-empty default would silently make graphs like ``contacts`` or
    ``research`` readable by every principal on any install that leaves it unset.

    Runs in a subprocess with a scrubbed environment, the same technique as
    test_config_defaults_carry_no_internal_hostnames: Settings reads its env at
    import time, so swapping os.environ in-process cannot prove the shipped
    default.
    """
    import os
    import subprocess
    import sys
    import textwrap
    from pathlib import Path

    root = Path(__file__).resolve().parent.parent
    script = textwrap.dedent(
        """
        from knowledge_ops.adapters.falkordb import classify_graph

        for graph in ("contacts", "research", "brigade_global", "Contacts"):
            scope, owner = classify_graph(graph)
            assert scope == "restricted", (
                f"graph {graph!r} classified as scope={scope!r} (owner={owner!r}); "
                "the empty default must fail closed to 'restricted'"
            )
        """
    )
    env = {
        "PATH": os.environ.get("PATH", ""),
        "HOME": str(tmp_path),
        "PYTHONPATH": str(root),
    }
    result = subprocess.run(
        [sys.executable, "-c", script],
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, result.stderr
