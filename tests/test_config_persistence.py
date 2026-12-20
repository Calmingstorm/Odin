"""Contract tests for the shared config writer (src/config/persistence.py).

These pin the properties the three old writers lacked: comment/order fidelity,
env-placeholder survival, atomicity, mode preservation, and loud failure.
"""

from __future__ import annotations

import os

import pytest

from src.config.persistence import (
    ConfigPersistError,
    patch_config_paths,
    persist_config_paths,
    submitted_leaves,
)
from tests.fakes.stdlib import patch_module

SAMPLE = """\
# Odin configuration
discord:
  # the bot token comes from the environment
  token: ${DISCORD_TOKEN}
  require_mention: true
  channels: []

logging:
  level: INFO   # trailing comment
"""


@pytest.fixture
def config_file(tmp_path):
    path = tmp_path / "config.yml"
    path.write_text(SAMPLE)
    os.chmod(path, 0o640)
    return path


class TestSubmittedLeaves:
    def test_submitted_leaf_carries_the_validated_value(self):
        updates = {"discord": {"require_mention": False}}
        validated = {"discord": {"require_mention": False, "channels": []}}
        assert submitted_leaves(updates, validated) == [(("discord", "require_mention"), False)]

    def test_unsubmitted_siblings_are_never_visited(self):
        """The placeholder guarantee: a field nobody edited is never written,
        so `token: ${DISCORD_TOKEN}` cannot be replaced by the resolved value."""
        updates = {"discord": {"require_mention": False}}
        validated = {"discord": {"require_mention": False, "token": "resolved-secret"}}
        paths = [p for p, _ in submitted_leaves(updates, validated)]
        assert ("discord", "token") not in paths

    def test_paths_validation_dropped_are_skipped(self):
        """A removed schema block (model_routing) named in the request is
        ignored by runtime, so it must not reach disk either."""
        updates = {"openai_codex": {"model_routing": {"enabled": True}, "model": "x"}}
        validated = {"openai_codex": {"model": "x"}}
        assert submitted_leaves(updates, validated) == [(("openai_codex", "model"), "x")]

    def test_normalized_value_wins_over_the_raw_request(self):
        """Blank workspace normalizes to the default — disk must show what
        runtime uses, not the blank string the operator typed."""
        updates = {"tools": {"local_working_dir": "   "}}
        validated = {"tools": {"local_working_dir": "/var/lib/odin-workspace"}}
        assert submitted_leaves(updates, validated) == [
            (("tools", "local_working_dir"), "/var/lib/odin-workspace")
        ]

    def test_nested_sections_recurse(self):
        updates = {"a": {"b": {"c": 2}}}
        validated = {"a": {"b": {"c": 2, "d": 9}}}
        assert submitted_leaves(updates, validated) == [(("a", "b", "c"), 2)]

    def test_lists_are_leaves_replaced_wholesale(self):
        updates = {"discord": {"channels": ["1", "2"]}}
        validated = {"discord": {"channels": ["1", "2"]}}
        assert submitted_leaves(updates, validated) == [(("discord", "channels"), ["1", "2"])]

    def test_unknown_top_level_section_is_skipped(self):
        assert submitted_leaves({"nope": {"k": 1}}, {"discord": {}}) == []


class TestPatchConfigPaths:
    def test_untouched_placeholder_survives(self, config_file):
        """THE regression: a generic save used to resolve ${DISCORD_TOKEN} into
        the real token on disk. Untouched leaves are never visited now."""
        patch_config_paths([(("logging", "level"), "DEBUG")], path=config_file)
        text = config_file.read_text()
        assert "token: ${DISCORD_TOKEN}" in text
        assert "level: DEBUG" in text

    def test_comments_and_order_survive(self, config_file):
        patch_config_paths([(("discord", "require_mention"), False)], path=config_file)
        text = config_file.read_text()
        assert "# Odin configuration" in text
        assert "# the bot token comes from the environment" in text
        assert "# trailing comment" in text
        assert text.index("discord:") < text.index("logging:")

    def test_edited_placeholder_field_becomes_literal(self, config_file):
        """Changing a placeholder-backed field IS intent — write the literal."""
        patch_config_paths([(("discord", "token"), "literal-value")], path=config_file)
        assert "token: literal-value" in config_file.read_text()

    def test_creates_missing_intermediate_sections(self, config_file):
        patch_config_paths([(("image", "backend"), "openai")], path=config_file)
        text = config_file.read_text()
        assert "image:" in text
        assert "backend: openai" in text

    def test_file_mode_preserved(self, config_file):
        patch_config_paths([(("logging", "level"), "WARNING")], path=config_file)
        assert os.stat(config_file).st_mode & 0o777 == 0o640

    def test_no_temp_files_left_behind(self, config_file):
        patch_config_paths([(("logging", "level"), "ERROR")], path=config_file)
        assert [p.name for p in config_file.parent.iterdir()] == ["config.yml"]

    def test_empty_change_set_is_a_noop(self, config_file):
        before = config_file.read_text()
        patch_config_paths([], path=config_file)
        assert config_file.read_text() == before

    def test_follow_intent_without_existing_leaf_is_a_noop(self, config_file):
        """Following the image default removes the persisted override if any.

        With no other changes and the override absent, intent processing leaves
        an empty change set and must return without resolving a config path.
        """
        from src.config.image_defaults import IMAGE_MODEL_DEFAULTS

        leaf = next(iter(IMAGE_MODEL_DEFAULTS))
        before = config_file.read_text()
        from src.config.persistence import _patch_config_paths

        _patch_config_paths([], path=config_file, image_model_intent={leaf: "follow"})
        assert config_file.read_text() == before

    def test_only_empty_paths_are_a_noop(self, config_file):
        before = config_file.read_text()
        patch_config_paths([((), None)], path=config_file)
        assert config_file.read_text() == before

    def test_missing_file_raises(self, tmp_path):
        with pytest.raises(ConfigPersistError, match="does not exist"):
            patch_config_paths([(("a",), 1)], path=tmp_path / "absent.yml")

    def test_empty_file_raises(self, tmp_path):
        path = tmp_path / "config.yml"
        path.write_text("")
        with pytest.raises(ConfigPersistError, match="empty"):
            patch_config_paths([(("a",), 1)], path=path)

    def test_malformed_file_raises_without_echoing_content(self, tmp_path):
        path = tmp_path / "config.yml"
        path.write_text("discord:\n  token: secret-aaa\n  token: secret-bbb\n")
        with pytest.raises(ConfigPersistError) as exc:
            patch_config_paths([(("a",), 1)], path=path)
        # Duplicate-key errors echo the conflicting VALUES — never surface them.
        assert "secret-aaa" not in str(exc.value)
        assert "secret-bbb" not in str(exc.value)

    def test_original_survives_a_failed_write(self, config_file, monkeypatch):
        import src.config.persistence as persistence

        def boom(*_a, **_k):
            raise OSError("disk full")

        patch_module(monkeypatch, persistence, "os", replace=boom)
        with pytest.raises(OSError):
            patch_config_paths([(("logging", "level"), "DEBUG")], path=config_file)
        assert config_file.read_text() == SAMPLE
        assert [p.name for p in config_file.parent.iterdir()] == ["config.yml"]


class TestPersistConfigPaths:
    async def test_locked_writer_empty_change_set_is_a_noop(self, tmp_path):
        """An empty locked patch must not resolve or touch the active config."""
        from src.config.persistence import persist_config_paths_locked

        outcome = await persist_config_paths_locked([], path=tmp_path / "absent.yml")

        assert outcome == (None, False)
        assert not (tmp_path / "absent.yml").exists()

    async def test_async_wrapper_writes_under_the_shared_lock(self, config_file):
        from src.config.persistence import config_transaction

        assert not config_transaction().locked()
        await persist_config_paths([(("logging", "level"), "DEBUG")], path=config_file)
        assert not config_transaction().locked()
        assert "level: DEBUG" in config_file.read_text()

    async def test_async_wrapper_propagates_failure(self, tmp_path):
        with pytest.raises(ConfigPersistError):
            await persist_config_paths([(("a",), 1)], path=tmp_path / "absent.yml")


class TestPlaceholderGuard:
    """A client that GETs the whole document and PUTs it back submits every
    path, including placeholder-backed ones, carrying the value the placeholder
    already resolved to. Writing that literal would move a secret onto disk
    while changing nothing — so the writer leaves the placeholder alone."""

    def test_resolved_value_round_tripped_keeps_the_placeholder(self, config_file, monkeypatch):
        monkeypatch.setenv("DISCORD_TOKEN", "real-secret-value")
        patch_config_paths([(("discord", "token"), "real-secret-value")], path=config_file)
        text = config_file.read_text()
        assert "token: ${DISCORD_TOKEN}" in text
        assert "real-secret-value" not in text

    def test_a_genuinely_different_value_still_writes(self, config_file, monkeypatch):
        monkeypatch.setenv("DISCORD_TOKEN", "real-secret-value")
        patch_config_paths([(("discord", "token"), "operator-typed-this")], path=config_file)
        assert "token: operator-typed-this" in config_file.read_text()

    def test_type_coerced_scalar_matches(self, tmp_path, monkeypatch):
        path = tmp_path / "config.yml"
        path.write_text("web:\n  port: ${ODIN_PORT}\n")
        monkeypatch.setenv("ODIN_PORT", "3002")
        # The validated model carries an int; the file's placeholder resolves
        # to the string "3002" — same value, so the placeholder stays.
        patch_config_paths([(("web", "port"), 3002)], path=path)
        assert "port: ${ODIN_PORT}" in path.read_text()

    def test_invalid_numeric_placeholder_does_not_block_a_real_edit(self, tmp_path, monkeypatch):
        """An uncoercible env value must not make a requested numeric edit a no-op."""
        path = tmp_path / "config.yml"
        path.write_text("web:\n  port: ${ODIN_PORT}\n")
        monkeypatch.setenv("ODIN_PORT", "not-a-port")

        patch_config_paths([(("web", "port"), 3002)], path=path)

        assert "port: 3002" in path.read_text()
        assert "${ODIN_PORT}" not in path.read_text()

    def test_unresolvable_placeholder_does_not_block_a_real_edit(self, tmp_path, monkeypatch):
        path = tmp_path / "config.yml"
        path.write_text("web:\n  host: ${MISSING_VAR}\n")
        monkeypatch.delenv("MISSING_VAR", raising=False)
        patch_config_paths([(("web", "host"), "127.0.0.1")], path=path)
        assert "host: 127.0.0.1" in path.read_text()

    def test_default_syntax_placeholder_is_respected(self, tmp_path, monkeypatch):
        path = tmp_path / "config.yml"
        path.write_text("web:\n  host: ${ODIN_HOST:-0.0.0.0}\n")
        monkeypatch.delenv("ODIN_HOST", raising=False)
        patch_config_paths([(("web", "host"), "0.0.0.0")], path=path)
        assert "host: ${ODIN_HOST:-0.0.0.0}" in path.read_text()


class TestWebhookPlaceholderGuard:
    """Whole-list webhook edits retain signing-key placeholders by identity."""

    def test_matching_ids_and_legacy_urls_preserve_resolved_secrets(self, tmp_path, monkeypatch):
        from src.config.persistence import patch_config_paths

        monkeypatch.setenv("WEBHOOK_A", "resolved-a")
        monkeypatch.setenv("WEBHOOK_B", "resolved-b")
        path = tmp_path / "config.yml"
        path.write_text(
            "outbound_webhooks:\n"
            "  targets:\n"
            "    - id: stable\n"
            "      url: https://stable.invalid/hook\n"
            "      secret: ${WEBHOOK_A}\n"
            "    - url: https://legacy.invalid/hook\n"
            "      secret: ${WEBHOOK_B}\n"
        )

        patch_config_paths(
            [
                (
                    ("outbound_webhooks", "targets"),
                    [
                        {
                            "id": "stable",
                            "url": "https://stable.invalid/hook",
                            "secret": "resolved-a",
                        },
                        # Legacy rows receive deterministic IDs at validation;
                        # the index/url match must still find their old placeholder.
                        {
                            "id": __import__("uuid")
                            .uuid5(
                                __import__("uuid").NAMESPACE_URL,
                                "outbound-webhook:1:https://legacy.invalid/hook",
                            )
                            .hex[:12],
                            "url": "https://legacy.invalid/hook",
                            "secret": "resolved-b",
                        },
                    ],
                )
            ],
            path=path,
        )
        text = path.read_text()
        assert "${WEBHOOK_A}" in text
        assert "${WEBHOOK_B}" in text
        assert "resolved-a" not in text
        assert "resolved-b" not in text

    def test_reordered_legacy_row_falls_back_to_url_and_real_edits_write(
        self, tmp_path, monkeypatch
    ):
        from src.config.persistence import patch_config_paths

        monkeypatch.setenv("WEBHOOK_KEY", "resolved-key")
        path = tmp_path / "config.yml"
        path.write_text(
            "outbound_webhooks:\n"
            "  targets:\n"
            "    - url: https://remove.invalid/hook\n"
            "      secret: obsolete\n"
            "    - url: https://keep.invalid/hook\n"
            "      secret: ${WEBHOOK_KEY}\n"
        )
        patch_config_paths(
            [
                (
                    ("outbound_webhooks", "targets"),
                    [
                        {
                            "id": "new-id",
                            "url": "https://keep.invalid/hook",
                            "secret": "resolved-key",
                        },
                        {
                            "id": "new-row",
                            "url": "https://new.invalid/hook",
                            "secret": "typed-secret",
                        },
                    ],
                )
            ],
            path=path,
        )
        text = path.read_text()
        assert "${WEBHOOK_KEY}" in text
        assert "typed-secret" in text
        assert "resolved-key" not in text

    def test_non_list_existing_value_is_replaced_without_placeholder_merge(self, tmp_path):
        from src.config.persistence import patch_config_paths

        path = tmp_path / "config.yml"
        path.write_text("outbound_webhooks:\n  targets: disabled\n")
        patch_config_paths(
            [
                (
                    ("outbound_webhooks", "targets"),
                    [{"id": "fresh", "url": "https://x.invalid", "secret": "s"}],
                )
            ],
            path=path,
        )
        assert "id: fresh" in path.read_text()


class TestCancellationSettlement:
    """A cancelled caller must not release the lock with a write still running.

    `asyncio.to_thread` creates a Task: cancelling the await returns at once
    while the worker thread keeps going, so the abandoned write can land after
    — and overwrite — a later one. The executor-future form settles first.
    """

    def _slow_writer(self, monkeypatch):
        """A writer that blocks until the test releases it.

        Event-synchronised rather than sleep-based: cancelling after a fixed
        delay is a guess about scheduling, and under full-suite load the write
        had not always begun when the cancel landed.
        """
        import threading

        import src.config.persistence as persistence

        real = persistence.patch_config_paths
        started = threading.Event()
        release = threading.Event()

        def slow(changes, *, path=None):
            started.set()
            assert release.wait(timeout=10), "test never released the write"
            real(changes, path=path)

        monkeypatch.setattr(persistence, "patch_config_paths", slow)
        persistence._test_write_started = started
        persistence._test_write_release = release
        return persistence

    async def test_cancelled_write_settles_before_returning(self, config_file, monkeypatch):
        import asyncio

        persistence = self._slow_writer(monkeypatch)
        task = asyncio.create_task(
            persistence.persist_config_paths([(("logging", "level"), "DEBUG")], path=config_file)
        )
        assert await asyncio.to_thread(persistence._test_write_started.wait, 10), (
            "write never started"
        )
        task.cancel()
        persistence._test_write_release.set()
        with pytest.raises(asyncio.CancelledError):
            await task

        # The write COMPLETED before the cancellation propagated: no worker is
        # still holding a stale document to flush after a later writer commits.
        assert "level: DEBUG" in config_file.read_text()
        assert not persistence.config_transaction().locked()

    async def test_later_writer_is_not_overwritten_by_a_cancelled_one(
        self, config_file, monkeypatch
    ):
        import asyncio

        persistence = self._slow_writer(monkeypatch)
        task = asyncio.create_task(
            persistence.persist_config_paths([(("logging", "level"), "DEBUG")], path=config_file)
        )
        assert await asyncio.to_thread(persistence._test_write_started.wait, 10), (
            "write never started"
        )
        task.cancel()
        persistence._test_write_release.set()
        with pytest.raises(asyncio.CancelledError):
            await task

        monkeypatch.undo()
        await persistence.persist_config_paths([(("logging", "level"), "ERROR")], path=config_file)
        # The last writer wins — a cancelled one cannot come back and stomp it.
        assert "level: ERROR" in config_file.read_text()


class TestAliasAwareness:
    """Pydantic accepts legacy spellings via validation_alias
    (search.chromadb_path → search_db_path). A submitted alias is absent from
    the validated dump, so without resolution it is silently dropped — and
    writing the canonical name beside a surviving legacy key means the alias
    wins on reload, reverting the change."""

    def test_submitted_alias_resolves_to_the_canonical_field(self):
        from src.config.schema import Config

        leaves = submitted_leaves(
            {"search": {"chromadb_path": "/new/path"}},
            {"search": {"search_db_path": "/new/path", "enabled": True}},
            Config,
        )
        assert leaves == [(("search", "search_db_path"), "/new/path", ("chromadb_path",))]

    def test_without_the_schema_an_alias_is_still_dropped(self):
        """Documents why the call site must pass the model: no schema, no
        alias resolution."""
        assert (
            submitted_leaves(
                {"search": {"chromadb_path": "/new/path"}},
                {"search": {"search_db_path": "/old", "enabled": True}},
            )
            == []
        )

    def test_schema_owned_mapping_persists_only_submitted_canonicalized_entries(self):
        from src.config.schema import Config

        current = Config(discord={"token": "test"}).model_dump()
        current["openai_codex"]["context_budget_overrides"] = {
            "gpt-5.6-luna": 600_000,
        }
        leaves = submitted_leaves(
            {
                "openai_codex": {
                    "context_budget_overrides": {
                        "codex-auto-review": 600_000,
                    }
                }
            },
            current,
            Config,
        )
        assert leaves == [
            (
                ("openai_codex", "context_budget_overrides", "gpt-5.6-luna"),
                600_000,
            )
        ]

    def test_canonical_key_still_resolves_normally(self):
        from src.config.schema import Config

        leaves = submitted_leaves(
            {"search": {"search_db_path": "/p"}},
            {"search": {"search_db_path": "/p"}},
            Config,
        )
        assert leaves == [(("search", "search_db_path"), "/p", ("chromadb_path",))]

    def test_writer_updates_the_legacy_key_the_file_uses(self, tmp_path):
        path = tmp_path / "config.yml"
        path.write_text("search:\n  chromadb_path: /old/path\n")
        patch_config_paths(
            [(("search", "search_db_path"), "/new/path", ("chromadb_path",))], path=path
        )
        text = path.read_text()
        assert "chromadb_path: /new/path" in text
        assert "search_db_path" not in text, "a canonical sibling would lose to the alias"

    def test_writer_uses_the_canonical_key_when_the_file_has_it(self, tmp_path):
        path = tmp_path / "config.yml"
        path.write_text("search:\n  search_db_path: /old/path\n")
        patch_config_paths(
            [(("search", "search_db_path"), "/new/path", ("chromadb_path",))], path=path
        )
        assert "search_db_path: /new/path" in path.read_text()

    def test_writer_creates_the_canonical_key_when_neither_exists(self, tmp_path):
        path = tmp_path / "config.yml"
        path.write_text("discord:\n  token: x\n")
        patch_config_paths([(("search", "search_db_path"), "/p", ("chromadb_path",))], path=path)
        assert "search_db_path: /p" in path.read_text()

    def test_legacy_config_round_trips_to_the_same_effective_value(self, tmp_path):
        """End to end: a legacy-spelled file edited through this path reloads
        with the operator's new value, not the old one."""
        from ruamel.yaml import YAML

        from src.config.schema import Config

        path = tmp_path / "config.yml"
        path.write_text("discord:\n  token: x\nsearch:\n  chromadb_path: /old\n")
        patch_config_paths([(("search", "search_db_path"), "/new", ("chromadb_path",))], path=path)
        reloaded = Config(**YAML().load(path.read_text()))
        assert reloaded.search.search_db_path == "/new"


class TestTypedPlaceholders:
    """A placeholder holding a non-string scalar must survive a round-trip too.

    The validated model has already coerced it (`true` → True, `3002` → 3002),
    so a plain str() comparison sees "true" vs "True" and flattens the
    placeholder into a literal.
    """

    def test_boolean_placeholder_survives(self, tmp_path, monkeypatch):
        path = tmp_path / "config.yml"
        path.write_text("search:\n  enabled: ${SEARCH_ON}\n")
        monkeypatch.setenv("SEARCH_ON", "true")
        patch_config_paths([(("search", "enabled"), True)], path=path)
        assert "enabled: ${SEARCH_ON}" in path.read_text()

    def test_boolean_placeholder_yields_to_a_real_change(self, tmp_path, monkeypatch):
        path = tmp_path / "config.yml"
        path.write_text("search:\n  enabled: ${SEARCH_ON}\n")
        monkeypatch.setenv("SEARCH_ON", "true")
        patch_config_paths([(("search", "enabled"), False)], path=path)
        assert "enabled: false" in path.read_text().lower()

    def test_yes_no_spelling_is_understood(self, tmp_path, monkeypatch):
        path = tmp_path / "config.yml"
        path.write_text("search:\n  enabled: ${SEARCH_ON}\n")
        monkeypatch.setenv("SEARCH_ON", "yes")
        patch_config_paths([(("search", "enabled"), True)], path=path)
        assert "enabled: ${SEARCH_ON}" in path.read_text()

    def test_float_placeholder_survives(self, tmp_path, monkeypatch):
        path = tmp_path / "config.yml"
        path.write_text("tools:\n  ratio: ${RATIO}\n")
        monkeypatch.setenv("RATIO", "1.50")
        patch_config_paths([(("tools", "ratio"), 1.5)], path=path)
        assert "ratio: ${RATIO}" in path.read_text()


class TestDualSpellings:
    """A file carrying BOTH the canonical key and its legacy alias reverts if
    only one is updated — pydantic's validation_alias wins on reload."""

    def test_both_present_keys_are_updated(self, tmp_path):
        path = tmp_path / "config.yml"
        path.write_text("search:\n  search_db_path: /old\n  chromadb_path: /old\n")
        patch_config_paths([(("search", "search_db_path"), "/new", ("chromadb_path",))], path=path)
        text = path.read_text()
        assert "search_db_path: /new" in text
        assert "chromadb_path: /new" in text

    def test_dual_spelling_file_reloads_with_the_new_value(self, tmp_path):
        from ruamel.yaml import YAML

        from src.config.schema import Config

        path = tmp_path / "config.yml"
        path.write_text(
            "discord:\n  token: x\nsearch:\n  search_db_path: /old\n  chromadb_path: /old\n"
        )
        patch_config_paths([(("search", "search_db_path"), "/new", ("chromadb_path",))], path=path)
        reloaded = Config(**YAML().load(path.read_text()))
        assert reloaded.search.search_db_path == "/new"


class TestAnchorSafety:
    """ruamel keeps ONE object behind an anchor and all its aliases, so setting
    a key through a shared mapping silently rewrites every section sharing it —
    a leaf-only write that isn't. Fail loudly instead of corrupting."""

    ANCHORED = (
        "defaults: &defaults\n  enabled: true\nsearch:\n  <<: *defaults\n  search_db_path: /p\n"
    )

    def test_merge_key_section_is_refused(self, tmp_path):
        path = tmp_path / "config.yml"
        path.write_text(self.ANCHORED)
        with pytest.raises(ConfigPersistError, match="merge key"):
            patch_config_paths([(("search", "enabled"), False)], path=path)
        assert path.read_text() == self.ANCHORED, "the file must be left untouched"

    def test_anchored_section_is_refused(self, tmp_path):
        path = tmp_path / "config.yml"
        source = "defaults: &defaults\n  enabled: true\n"
        path.write_text(source)
        with pytest.raises(ConfigPersistError, match="anchor"):
            patch_config_paths([(("defaults", "enabled"), False)], path=path)
        assert path.read_text() == source

    def test_ordinary_sections_are_unaffected(self, tmp_path):
        path = tmp_path / "config.yml"
        path.write_text(self.ANCHORED)
        patch_config_paths([(("logging", "level"), "DEBUG")], path=path)
        assert "level: DEBUG" in path.read_text()


class TestPersistOutcomeAndMetadata:
    async def test_cancelled_failed_write_reports_both(self):
        import asyncio
        import threading

        import src.config.persistence as persistence

        started = threading.Event()
        release = threading.Event()

        def fail_after_release():
            started.set()
            release.wait()
            raise OSError("disk full")

        task = asyncio.create_task(persistence._run_settled(fail_after_release))
        assert await asyncio.to_thread(started.wait, 10), "write never started"
        task.cancel()
        release.set()
        exc, was_cancelled = await task
        assert isinstance(exc, OSError)
        assert was_cancelled is True

    async def test_cancelled_write_settles_when_loop_is_closing(self, tmp_path):
        import subprocess
        import sys
        import textwrap
        from pathlib import Path

        marker = tmp_path / "settled"
        script = textwrap.dedent(
            f"""
            import asyncio
            import time
            from pathlib import Path
            from src.config.persistence import _run_settled

            marker = Path({str(marker)!r})

            def write():
                time.sleep(0.1)
                marker.write_text("done")

            async def main():
                task = asyncio.create_task(_run_settled(write))
                await asyncio.sleep(0.02)
                task.cancel()
                exc, cancelled = await task
                assert exc is None and cancelled

            asyncio.run(main())
            """
        )
        proc = subprocess.run(
            [sys.executable, "-c", script],
            cwd=Path(__file__).parents[1],
            capture_output=True,
            text=True,
            timeout=10,
        )
        assert proc.returncode == 0, proc.stderr
        assert marker.read_text() == "done"
        assert "Event loop is closed" not in proc.stderr

    def test_mode_and_mtime_survive_metadata_copy_with_fresh_revision(self, config_file):
        import time

        before = config_file.stat()
        os.chmod(config_file, 0o640)
        old_ns = before.st_mtime_ns - 5_000_000_000
        os.utime(config_file, ns=(before.st_atime_ns, old_ns))
        time.sleep(0.01)

        patch_config_paths([(("logging", "level"), "DEBUG")], path=config_file)

        after = config_file.stat()
        assert after.st_mode & 0o777 == 0o640
        assert after.st_mtime_ns > old_ns
        assert (after.st_uid, after.st_gid) == (before.st_uid, before.st_gid)

    def test_user_xattr_survives_atomic_replace(self, config_file):
        if not hasattr(os, "setxattr"):
            pytest.skip("extended attributes unavailable")
        try:
            os.setxattr(config_file, b"user.odin_test", b"keep-me")
        except OSError as exc:
            pytest.skip(f"filesystem does not support user xattrs: {exc}")

        patch_config_paths([(("logging", "level"), "DEBUG")], path=config_file)

        assert os.getxattr(config_file, b"user.odin_test") == b"keep-me"

    def test_ownership_mismatch_that_cannot_be_preserved_fails_cleanly(
        self, config_file, monkeypatch
    ):
        """A fresh inode must never silently change config ownership."""
        from types import SimpleNamespace

        import src.config.persistence as persistence

        original = config_file.read_text()
        real_stat = os.stat

        def mismatched_source_stat(path, *args, **kwargs):
            result = real_stat(path, *args, **kwargs)
            if os.fspath(path) == os.fspath(config_file):
                return SimpleNamespace(
                    st_uid=result.st_uid + 1,
                    st_gid=result.st_gid,
                    st_mode=result.st_mode,
                )
            return result

        patch_module(
            monkeypatch, persistence, "os",
            stat=mismatched_source_stat,
            chown=lambda *_args, **_kwargs: (_ for _ in ()).throw(PermissionError()),
        )

        with pytest.raises(ConfigPersistError, match="preserve config file ownership"):
            persistence._dump_atomic({"logging": {"level": "DEBUG"}}, config_file, 0o640)

        assert config_file.read_text() == original
        assert [p.name for p in config_file.parent.iterdir()] == ["config.yml"]
