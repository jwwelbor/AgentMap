"""Unit tests for CC-007: prompt versioning (.v<N>), cache safety, and snapshot digests."""

import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import yaml

import agentmap.services.prompt_manager_service as pms_mod
from agentmap.exceptions import (
    PromptNotFoundError,
    PromptVersionError,
)
from agentmap.models.prompt_models import PromptInfo
from agentmap.services.prompt_manager_service import PromptManagerService
from agentmap.services.prompt_template_utils import split_template_filename
from tests.utils.mock_service_factory import MockServiceFactory


class TestPromptManagerVersioningAndCache(unittest.TestCase):
    """Tests for .v<N> resolution, digest/render snapshot parity, and cache keys."""

    def setUp(self):
        self.addCleanup(setattr, pms_mod, "_prompt_manager", pms_mod._prompt_manager)
        self.temp_dir = Path(tempfile.mkdtemp())
        self.prompts_dir = self.temp_dir / "prompts"
        self.prompts_dir.mkdir(parents=True)
        self.registry_path = self.prompts_dir / "registry.yaml"
        self.registry_path.write_text(yaml.dump({"greeting": "hi"}), encoding="utf-8")

        self.mock_logging_service = MockServiceFactory.create_mock_logging_service()
        self.mock_app_config_service = (
            MockServiceFactory.create_mock_app_config_service()
        )
        self.mock_app_config_service.get_prompts_config.return_value = {
            "directory": str(self.prompts_dir),
            "registry_file": str(self.registry_path),
            "enable_cache": False,
        }
        self.service = PromptManagerService(
            app_config_service=self.mock_app_config_service,
            logging_service=self.mock_logging_service,
        )

    def tearDown(self):
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def _create_cached_service(self) -> PromptManagerService:
        config = MockServiceFactory.create_mock_app_config_service()
        config.get_prompts_config.return_value = {
            "directory": str(self.prompts_dir),
            "registry_file": str(self.registry_path),
            "enable_cache": True,
        }
        return PromptManagerService(
            app_config_service=config,
            logging_service=self.mock_logging_service,
        )

    def test_split_template_filename_handles_plain_and_compound_versions(self):
        cases = [
            ("foo.v2.j2", ("foo.v2", ".j2")),
            ("foo.v10.j2", ("foo.v10", ".j2")),
            ("foo.v2.md.j2", ("foo.v2", ".md.j2")),
            ("foo.md.j2", ("foo", ".md.j2")),
            ("foo.v3.j2.yaml", ("foo.v3", ".j2.yaml")),
            ("foo.j2.yml", ("foo", ".j2.yml")),
            ("foo_v1.txt", ("foo_v1", ".txt")),
        ]
        for filename, expected in cases:
            with self.subTest(filename=filename):
                self.assertEqual(split_template_filename(filename), expected)

    def test_plain_v_n_j2_version_selection_and_conflict(self):
        (self.prompts_dir / "foo.v2.j2").write_text("v2 {{ x }}", encoding="utf-8")
        (self.prompts_dir / "foo.v10.j2").write_text("v10 {{ x }}", encoding="utf-8")

        latest = self.service.get_prompt("file:foo.j2", {"x": "ok"})
        self.assertEqual(latest.version, 10)
        self.assertEqual(latest.content, "v10 ok")

        explicit = self.service.resolve_prompt_info("file:foo.v2.j2")
        self.assertEqual(explicit.version, 2)
        self.assertTrue(explicit.source_path.endswith("foo.v2.j2"))

        with self.assertRaises(PromptVersionError):
            self.service.resolve_prompt_info("file:foo.v2.j2", version=1)

    def test_legacy_underscore_v1_txt_stays_unversioned(self):
        (self.prompts_dir / "legacy_v1.txt").write_text("legacy", encoding="utf-8")
        info = self.service.resolve_prompt_info("file:legacy_v1.txt")
        self.assertIsNone(info.version)
        with self.assertRaises(PromptNotFoundError):
            self.service.resolve_prompt_info("file:legacy_v1.txt", version=1)

    def test_version_resolution_selects_highest_integer_version(self):
        (self.prompts_dir / "extract.v1.md.j2").write_text(
            "v1 {{ x }}", encoding="utf-8"
        )
        (self.prompts_dir / "extract.v2.md.j2").write_text(
            "v2 {{ x }}", encoding="utf-8"
        )
        (self.prompts_dir / "extract.v10.md.j2").write_text(
            "v10 {{ x }}", encoding="utf-8"
        )
        info = self.service.get_prompt("file:extract.md.j2", {"x": "ok"})
        self.assertIsInstance(info, PromptInfo)
        self.assertEqual(info.version, 10)
        self.assertEqual(info.content, "v10 ok")
        self.assertTrue(info.source_path.endswith("extract.v10.md.j2"))
        self.assertEqual(len(info.digest), 64)

    def test_version_resolution_explicit_pin_int_and_string(self):
        (self.prompts_dir / "extract.v1.md.j2").write_text(
            "v1 {{ x }}", encoding="utf-8"
        )
        (self.prompts_dir / "extract.v2.md.j2").write_text(
            "v2 {{ x }}", encoding="utf-8"
        )
        info_int = self.service.get_prompt("file:extract.md.j2", {"x": "a"}, version=1)
        self.assertEqual(info_int.version, 1)
        self.assertEqual(info_int.content, "v1 a")

        info_str = self.service.resolve_prompt_info("file:extract.md.j2", version="v2")
        self.assertEqual(info_str.version, 2)
        self.assertEqual(info_str.content, "v2 {{ x }}")

    def test_version_resolution_ambiguity_missing_invalid_and_duplicates(self):
        (self.prompts_dir / "ambig.md.j2").write_text("unversioned", encoding="utf-8")
        (self.prompts_dir / "ambig.v1.md.j2").write_text("v1", encoding="utf-8")
        for fn in (
            lambda: self.service.resolve_prompt_info("file:ambig.md.j2"),
            lambda: self.service.get_prompt("file:ambig.md.j2", version=1),
            lambda: self.service.resolve_prompt("file:ambig.md.j2"),
        ):
            with self.assertRaises(PromptVersionError):
                fn()

        (self.prompts_dir / "only_one.v1.md.j2").write_text("v1", encoding="utf-8")
        with self.assertRaises(PromptNotFoundError) as ctx:
            self.service.resolve_prompt_info("file:only_one.md.j2", version=9)
        self.assertIn("v1", str(ctx.exception))

        for bad_ver in ("abc", -1, True):
            with self.subTest(version=bad_ver):
                with self.assertRaises(PromptVersionError):
                    self.service.resolve_prompt_info(
                        "file:only_one.md.j2", version=bad_ver
                    )

        (self.prompts_dir / "dup.v1.md.j2").write_text("one", encoding="utf-8")
        (self.prompts_dir / "dup.v01.md.j2").write_text("zero-one", encoding="utf-8")
        with self.assertRaises(PromptVersionError):
            self.service.resolve_prompt_info("file:dup.md.j2")

    def test_versioned_j2_yaml_catalog_resolution(self):
        (self.prompts_dir / "cat.v1.j2.yaml").write_text(
            yaml.dump({"p": "v1 {{ k }}"}), encoding="utf-8"
        )
        (self.prompts_dir / "cat.v3.j2.yaml").write_text(
            yaml.dump({"p": "v3 {{ k }}"}), encoding="utf-8"
        )
        info = self.service.get_prompt("yaml:cat.j2.yaml#p", {"k": "Z"})
        self.assertEqual(info.version, 3)
        self.assertEqual(info.content, "v3 Z")
        self.assertEqual(info.template_format, "jinja2")

    def test_cache_key_does_not_alias_pinned_version_and_literal_at_suffix(self):
        (self.prompts_dir / "foo.v1.j2").write_text("PINNED-V1", encoding="utf-8")
        (self.prompts_dir / "foo.j2@v1").write_text("LITERAL-AT-V1", encoding="utf-8")

        # Order 1: pinned first, literal second
        svc1 = self._create_cached_service()
        self.assertEqual(svc1.resolve_prompt("file:foo.j2", version=1), "PINNED-V1")
        self.assertEqual(svc1.resolve_prompt("file:foo.j2@v1"), "LITERAL-AT-V1")
        # Normalized version forms share the same entry
        self.assertEqual(svc1.resolve_prompt("file:foo.j2", version="v1"), "PINNED-V1")

        # Order 2: literal first, pinned second
        svc2 = self._create_cached_service()
        self.assertEqual(svc2.resolve_prompt("file:foo.j2@v1"), "LITERAL-AT-V1")
        self.assertEqual(svc2.resolve_prompt("file:foo.j2", version=1), "PINNED-V1")

    def test_render_uses_captured_snapshot_not_subsequent_disk_revision(self):
        partials = self.prompts_dir / "partials"
        partials.mkdir()
        part = partials / "p.j2"
        part.write_text("OLD", encoding="utf-8")
        root = self.prompts_dir / "snap.md.j2"
        root.write_text("{% include 'partials/p.j2' %}", encoding="utf-8")
        baseline = self.service.resolve_prompt_info("file:snap.md.j2").digest

        def mutate_after_collect(
            env, source, *, prompt_ref, origin_name=None, load_partial
        ):
            result = original_collect(
                env,
                source,
                prompt_ref=prompt_ref,
                origin_name=origin_name,
                load_partial=load_partial,
            )
            # Simulate concurrent modification on disk after hashing snapshot.
            part.write_text("NEW", encoding="utf-8")
            root.write_text("NEW-ROOT", encoding="utf-8")
            return result

        original_collect = pms_mod.collect_template_dependencies
        with patch.object(
            pms_mod, "collect_template_dependencies", side_effect=mutate_after_collect
        ):
            info = self.service.get_prompt("file:snap.md.j2", {})
        self.assertEqual(info.content, "OLD")
        self.assertEqual(info.digest, baseline)
        new_digest = self.service.resolve_prompt_info("file:snap.md.j2").digest
        self.assertNotEqual(new_digest, baseline)

    def test_txt_with_template_format_jinja2_has_whitespace_parity(self):
        txt = self.prompts_dir / "padded.txt"
        txt.write_text("  Hello {{ who }}!  \n", encoding="utf-8")

        raw_info = self.service.resolve_prompt_info(
            "file:padded.txt", template_format="jinja2"
        )
        rendered_info = self.service.get_prompt(
            "file:padded.txt", {"who": "Ada"}, template_format="jinja2"
        )
        self.assertEqual(raw_info.content, "Hello {{ who }}!")
        self.assertEqual(rendered_info.content, "Hello Ada!")
        self.assertEqual(raw_info.digest, rendered_info.digest)

    def test_transitive_sha256_digest_tracks_nested_includes_and_extends(self):
        partials = self.prompts_dir / "partials"
        partials.mkdir()
        leaf = partials / "leaf.j2"
        mid = partials / "mid.j2"
        base = self.prompts_dir / "base.j2"
        root = self.prompts_dir / "root.md.j2"

        leaf.write_text("LEAF-1", encoding="utf-8")
        mid.write_text("{% include 'partials/leaf.j2' %}", encoding="utf-8")
        base.write_text(
            "BASE {% include 'partials/mid.j2' %} {% block b %}{% endblock %}",
            encoding="utf-8",
        )
        root.write_text(
            "{% extends 'base.j2' %}{% block b %}ROOT{% endblock %}", encoding="utf-8"
        )

        info1 = self.service.resolve_prompt_info("file:root.md.j2")
        info1_repeat = self.service.resolve_prompt_info("file:root.md.j2")
        self.assertEqual(info1.digest, info1_repeat.digest)
        self.assertEqual(
            set(info1.dependencies), {"base.j2", "partials/mid.j2", "partials/leaf.j2"}
        )

        leaf.write_text("LEAF-2", encoding="utf-8")
        info2 = self.service.resolve_prompt_info("file:root.md.j2")
        self.assertNotEqual(info1.digest, info2.digest)

        base.write_text(
            "BASE-MOD {% include 'partials/mid.j2' %} {% block b %}{% endblock %}",
            encoding="utf-8",
        )
        info3 = self.service.resolve_prompt_info("file:root.md.j2")
        self.assertNotEqual(info2.digest, info3.digest)

    def test_transitive_digest_handles_circular_includes(self):
        (self.prompts_dir / "a.j2").write_text(
            "{% if false %}{% include 'b.j2' %}{% endif %}A", encoding="utf-8"
        )
        (self.prompts_dir / "b.j2").write_text(
            "{% if false %}{% include 'a.j2' %}{% endif %}B", encoding="utf-8"
        )
        info = self.service.resolve_prompt_info("file:a.j2")
        self.assertEqual(len(info.digest), 64)
        self.assertIn("b.j2", info.dependencies)

    def test_j2_yaml_digest_tracks_includes_and_ignores_unrelated_siblings(self):
        partials = self.prompts_dir / "partials"
        partials.mkdir()
        shared = partials / "shared.j2"
        shared.write_text("SHARED-1", encoding="utf-8")

        catalog = self.prompts_dir / "cat.j2.yaml"
        catalog.write_text(
            yaml.dump(
                {
                    "target": "T {% include 'partials/shared.j2' %}",
                    "sibling": "S-1",
                }
            ),
            encoding="utf-8",
        )
        info1 = self.service.resolve_prompt_info("yaml:cat.j2.yaml#target")
        self.assertEqual(info1.dependencies, ("partials/shared.j2",))

        catalog.write_text(
            yaml.dump(
                {
                    "target": "T {% include 'partials/shared.j2' %}",
                    "sibling": "S-2-changed",
                }
            ),
            encoding="utf-8",
        )
        info2 = self.service.resolve_prompt_info("yaml:cat.j2.yaml#target")
        self.assertEqual(info1.digest, info2.digest)

        shared.write_text("SHARED-2", encoding="utf-8")
        info3 = self.service.resolve_prompt_info("yaml:cat.j2.yaml#target")
        self.assertNotEqual(info1.digest, info3.digest)


if __name__ == "__main__":
    unittest.main()
