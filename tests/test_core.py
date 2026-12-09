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


def test_dogfood_overlay_values_keep_every_token_accepted(tmp_path):
    """KO-EMPTY-ISSUERS-1 / PINNING RULE (seat CLFB-1208F-59): with the bigboy
    overlay's values, a token from each configured real issuer (Brigade MCP
    issuer + Keycloak API issuer) is still accepted exactly as today. Locally
    signed test key, JWKS caches pre-seeded — no network. Runs in a scrubbed
    subprocess so the code under test is the shipped code, not this session."""
    import os
    import subprocess
    import sys
    import textwrap
    from pathlib import Path

    root = Path(__file__).resolve().parent.parent
    script = textwrap.dedent(
        """
        import json
        import time

        import jwt as pyjwt
        from cryptography.hazmat.primitives.asymmetric import rsa

        import knowledge_ops.brigade_auth as ba
        import knowledge_ops.authorization as auth
        import knowledge_ops.config as config
        from knowledge_ops import __version__

        # The dogfood (bigboy overlay) configuration, verbatim from
        # docker-compose.bigboy.yml:
        #   MCP issuer   https://brigade.magicunicorn.dev
        #   API issuer   https://auth.magicunicorn.dev/realms/uchub
        #   brigade URL  http://unicorn-brigade:8100
        # A token from each issuer must verify exactly as it does today.
        config.settings.mcp_jwks_url = "https://brigade.magicunicorn.dev/.well-known/jwks.json"
        config.settings.mcp_expected_audience = "knowledge-ops"
        config.settings.mcp_trusted_issuers = ["https://brigade.magicunicorn.dev"]
        config.settings.api_oidc_jwks_url = "https://auth.magicunicorn.dev/realms/uchub/protocol/openid-connect/certs"
        config.settings.api_expected_audience = "knowledge-ops"
        config.settings.api_trusted_issuers = ["https://auth.magicunicorn.dev/realms/uchub"]
        config.settings.brigade_url = "http://unicorn-brigade:8100"
        config.settings.brigade_key = "sk-dogfood-fixture-key"

        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        jwk = json.loads(pyjwt.algorithms.RSAAlgorithm.to_jwk(key.public_key()))
        jwk.update({"kid": "dogfood-pin", "alg": "RS256", "use": "sig"})
        ba._jwks_keys = {"dogfood-pin": jwk}
        ba._jwks_fetched_at = time.time()
        auth._oidc_keys = {"dogfood-pin": jwk}
        auth._oidc_fetched_at = time.time()

        now = int(time.time())
        brigade_token = pyjwt.encode(
            {"iss": "https://brigade.magicunicorn.dev", "aud": "knowledge-ops",
             "sub": "dogfood-broker", "iat": now, "exp": now + 300,
             "scope": "read:knowledge"},
            key, algorithm="RS256", headers={"kid": "dogfood-pin"},
        )
        claims = ba.verify_brigade_jwt(brigade_token)
        assert claims["sub"] == "dogfood-broker"
        mcp_principal = auth.require_tool_principal(f"Bearer {brigade_token}")
        assert mcp_principal.subject == "dogfood-broker"

        oidc_token = pyjwt.encode(
            {"iss": "https://auth.magicunicorn.dev/realms/uchub", "aud": "knowledge-ops",
             "sub": "dogfood-user", "email": "Dogfood@Example.com",
             "email_verified": True, "iat": now, "exp": now + 300,
             "realm_access": {"roles": ["knowledge-reader"]}},
            key, algorithm="RS256", headers={"kid": "dogfood-pin"},
        )
        api_principal = auth.principal_from_authorization(f"Bearer {oidc_token}")
        assert api_principal.subject == "dogfood-user"
        assert api_principal.has_scope("read:knowledge")
        assert "dogfood@example.com" in api_principal.identities

        # The overlay also pins the JWKS endpoints the app fetches from; the
        # app must keep presenting a real User-Agent (Brigade's edge 403s the
        # default urllib UA), and the brigade URL stays where the key is sent.
        assert ba._USER_AGENT == f"knowledge-ops/{__version__} (+https://knowledge-ops.example.com)"
        assert config.settings.brigade_url == "http://unicorn-brigade:8100"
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


def test_dogfood_bigboy_overlay_keeps_running_configuration_pinned():
    """PINNING RULE (seat CLFB-1208F-59): the bigboy overlay stays byte-identical
    after this change. Every default this branch neutralizes in config.py must be
    re-pinned in docker-compose.bigboy.yml, or the resolved env the running
    dogfood deployment receives would silently change. This test freezes the
    overlay's pins for the values this branch moves (MCP issuer, API issuer,
    brigade URL) and fails the moment a pin disappears."""
    import re
    from pathlib import Path

    bigboy = (Path(__file__).resolve().parent.parent / "docker-compose.bigboy.yml").read_text()
    overlay = re.search(
        r"^\s{2}knowledge-ops:\n(.*?)^\s{2}\S", bigboy, re.DOTALL | re.MULTILINE
    )
    assert overlay, "knowledge-ops service block not found in docker-compose.bigboy.yml"
    body = overlay.group(1)
    for pin in (
        r'KNOWLEDGE_OPS_MCP_TRUSTED_ISSUERS: "https://brigade\.magicunicorn\.dev"',
        r'KNOWLEDGE_OPS_API_TRUSTED_ISSUERS: "https://auth\.magicunicorn\.dev/realms/uchub"',
        r"KNOWLEDGE_OPS_BRIGADE_URL: \$\{KNOWLEDGE_OPS_BRIGADE_URL:-http://unicorn-brigade:8100\}",
    ):
        assert re.search(pin, body), f"bigboy overlay no longer pins: {pin}"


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
