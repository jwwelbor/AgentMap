"""
Unit tests for CC-007: fail-loud prompt resolution, sandboxed .j2 templates,
YAML .j2.yaml catalogs, prompt versioning (.v<N>), and transitive SHA-256 digests.
"""

import logging
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import yaml

from agentmap.agents.builtins.llm.llm_agent import LLMAgent
from agentmap.agents.builtins.summary_agent import SummaryAgent
from agentmap.exceptions import (
    PromptFormatError,
    PromptNotFoundError,
    PromptResolutionError,
    PromptVersionError,
)
from agentmap.exceptions.base_exceptions import AgentMapException
from agentmap.models.prompt_models import PromptInfo
from agentmap.services.prompt_manager_service import (
    PromptManagerService,
    get_formatted_prompt,
)
from tests.utils.mock_service_factory import MockServiceFactory


class TestPromptManagerJ2AndVersioning(unittest.TestCase):
    """Comprehensive tests for CC-007 capabilities."""

    def setUp(self):
        self.temp_dir = Path(tempfile.mkdtemp())
        self.prompts_dir = self.temp_dir / "prompts"
        self.prompts_dir.mkdir(parents=True)
        self.registry_path = self.prompts_dir / "registry.yaml"
        self.registry_path.write_text(
            yaml.dump(
                {
                    "legacy_greeting": "Hello {name}!",
                    "jinja_greeting": "Hello {{ name }}!",
                    "bad_list": ["not", "scalar"],
                }
            ),
            encoding="utf-8",
        )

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

    # -------------------------------------------------------------------------
    # 1. Fail-loud typed exceptions & caller propagation
    # -------------------------------------------------------------------------

    def test_exception_hierarchy(self):
        self.assertTrue(issubclass(PromptResolutionError, AgentMapException))
        self.assertTrue(issubclass(PromptNotFoundError, PromptResolutionError))
        self.assertTrue(issubclass(PromptFormatError, PromptResolutionError))
        self.assertTrue(issubclass(PromptVersionError, PromptResolutionError))

    def test_empty_and_malformed_references_fail_loud(self):
        malformed_refs = [
            "prompt:",
            "file:",
            "yaml:no_hash.yaml",
            "yaml:#only_key",
            "yaml:catalog.yaml#",
            "yaml:catalog.yaml#a..b",
        ]
        for ref in malformed_refs:
            with self.subTest(ref=ref):
                with self.assertRaises(PromptFormatError):
                    self.service.resolve_prompt(ref)

    def test_non_scalar_registry_value_fails_loud(self):
        with self.assertRaises(PromptFormatError):
            self.service.resolve_prompt("prompt:bad_list")

    def test_corrupt_yaml_file_fails_loud(self):
        bad_yaml = self.prompts_dir / "broken.yaml"
        bad_yaml.write_text("key: [unclosed\n", encoding="utf-8")
        with self.assertRaises(PromptFormatError):
            self.service.resolve_prompt("yaml:broken.yaml#key")

    def test_llm_agent_propagates_prompt_resolution_error(self):
        with self.assertRaises(PromptNotFoundError):
            LLMAgent(
                name="test_llm",
                prompt="file:does_not_exist.txt",
                prompt_manager_service=self.service,
            )

    def test_llm_agent_configure_prompt_service_propagates_error(self):
        agent = LLMAgent(name="test_llm_late", prompt="prompt:nonexistent_ref")
        with self.assertRaises(PromptNotFoundError):
            agent.configure_prompt_service(self.service)

    def test_summary_agent_propagates_prompt_resolution_error(self):
        with self.assertRaises(PromptNotFoundError):
            SummaryAgent(
                name="test_summary",
                prompt="yaml:missing.yaml#section.prompt",
                prompt_manager_service=self.service,
            )

    def test_get_formatted_prompt_raises_when_all_options_fail(self):
        logger = logging.getLogger("test_get_formatted_prompt_fail")
        with patch(
            "agentmap.services.prompt_manager_service._prompt_manager",
            self.service,
        ):
            with self.assertRaises(PromptResolutionError):
                get_formatted_prompt(
                    primary_prompt="prompt:missing_primary",
                    template_file="file:missing_file.txt",
                    default_template="",
                    values={"x": 1},
                    logger=logger,
                    context_name="TestCtx",
                )

    def test_get_formatted_prompt_renders_j2_file_reference(self):
        tpl = self.prompts_dir / "helper.md.j2"
        tpl.write_text(
            "{% if loud %}{{ msg | upper }}{% else %}{{ msg }}{% endif %}",
            encoding="utf-8",
        )
        logger = logging.getLogger("test_get_formatted_prompt_j2")
        with patch(
            "agentmap.services.prompt_manager_service._prompt_manager",
            self.service,
        ):
            rendered = get_formatted_prompt(
                primary_prompt="file:helper.md.j2",
                template_file="",
                default_template="",
                values={"loud": True, "msg": "hello"},
                logger=logger,
            )
        self.assertEqual(rendered, "HELLO")

    # -------------------------------------------------------------------------
    # 2. Sandboxed Jinja2 (.j2) rendering & YAML .j2.yaml catalogs
    # -------------------------------------------------------------------------

    def test_j2_conditionals_loops_and_trim_blocks(self):
        tpl = self.prompts_dir / "review.md.j2"
        tpl.write_text(
            "Role: {{ role }}\n"
            "{% if strict %}\n"
            "STRICT MODE\n"
            "{% endif %}\n"
            "Items:\n"
            "{% for item in items %}\n"
            "- {{ item }}\n"
            "{% endfor %}\n",
            encoding="utf-8",
        )
        rendered = self.service.format_prompt(
            "file:review.md.j2",
            {"role": "reviewer", "strict": True, "items": ["a", "b"]},
        )
        self.assertEqual(rendered, "Role: reviewer\nSTRICT MODE\nItems:\n- a\n- b\n")

    def test_j2_preserves_json_braces_without_escaping(self):
        tpl = self.prompts_dir / "json_out.md.j2"
        tpl.write_text(
            'Return {"name": "{{ name }}", "ok": true}',
            encoding="utf-8",
        )
        rendered = self.service.format_prompt("file:json_out.md.j2", {"name": "Alice"})
        self.assertEqual(rendered, 'Return {"name": "Alice", "ok": true}')

    def test_j2_include_and_extends_support(self):
        partials = self.prompts_dir / "partials"
        partials.mkdir()
        (partials / "rules.j2").write_text("Rule: be concise.", encoding="utf-8")
        (self.prompts_dir / "base.j2").write_text(
            "HEADER\n{% block body %}{% endblock %}\n\n{% include 'partials/rules.j2' %}",
            encoding="utf-8",
        )
        (self.prompts_dir / "child.md.j2").write_text(
            "{% extends 'base.j2' %}\n{% block body %}Hello {{ user }}{% endblock %}",
            encoding="utf-8",
        )
        rendered = self.service.format_prompt("file:child.md.j2", {"user": "Sam"})
        self.assertEqual(rendered, "HEADER\nHello Sam\nRule: be concise.")

    def test_j2_strict_undefined_raises_prompt_format_error(self):
        tpl = self.prompts_dir / "strict.md.j2"
        tpl.write_text("Hello {{ missing_name }}!", encoding="utf-8")
        with self.assertRaises(PromptFormatError) as ctx:
            self.service.format_prompt("file:strict.md.j2", {})
        self.assertIn("missing_name", str(ctx.exception))

    def test_j2_missing_include_raises_prompt_not_found_error(self):
        tpl = self.prompts_dir / "broken_inc.md.j2"
        tpl.write_text("{% include 'partials/nope.j2' %}", encoding="utf-8")
        with self.assertRaises(PromptNotFoundError):
            self.service.format_prompt("file:broken_inc.md.j2", {})

    def test_j2_syntax_error_raises_prompt_format_error(self):
        tpl = self.prompts_dir / "syntax.md.j2"
        tpl.write_text("{% if unclosed %}hi", encoding="utf-8")
        with self.assertRaises(PromptFormatError):
            self.service.format_prompt("file:syntax.md.j2", {})

    def test_j2_sandbox_blocks_unsafe_attribute_access(self):
        tpl = self.prompts_dir / "unsafe.md.j2"
        tpl.write_text("{{ ''.__class__.__mro__ }}", encoding="utf-8")
        with self.assertRaises(PromptFormatError) as ctx:
            self.service.format_prompt("file:unsafe.md.j2", {})
        self.assertIn("sandbox", str(ctx.exception).lower())

    def test_j2_sandbox_blocks_path_traversal_include(self):
        secret = self.temp_dir / "secret.txt"
        secret.write_text("TOP SECRET", encoding="utf-8")
        tpl = self.prompts_dir / "traversal.md.j2"
        tpl.write_text("{% include '../secret.txt' %}", encoding="utf-8")
        with self.assertRaises(PromptResolutionError):
            self.service.format_prompt("file:traversal.md.j2", {})

    def test_legacy_non_j2_formats_still_use_brace_substitution(self):
        txt = self.prompts_dir / "legacy.txt"
        txt.write_text("Hi {who}!", encoding="utf-8")
        self.assertEqual(
            self.service.format_prompt("file:legacy.txt", {"who": "Dev"}), "Hi Dev!"
        )
        self.assertEqual(
            self.service.format_prompt("prompt:legacy_greeting", {"name": "Dev"}),
            "Hello Dev!",
        )

    def test_j2_yaml_catalog_renders_through_sandboxed_jinja2(self):
        partials = self.prompts_dir / "partials"
        partials.mkdir()
        (partials / "footer.j2").write_text("END-{{ code }}", encoding="utf-8")

        catalog = self.prompts_dir / "catalog.j2.yaml"
        catalog.write_text(
            yaml.dump(
                {
                    "reader": {
                        "system": (
                            "{% if brief %}Brief{% else %}Full{% endif %}\n\n"
                            "{% include 'partials/footer.j2' %}"
                        ),
                        "other": "Unrelated sibling prompt",
                    }
                }
            ),
            encoding="utf-8",
        )
        rendered = self.service.format_prompt(
            "yaml:catalog.j2.yaml#reader.system", {"brief": True, "code": 7}
        )
        self.assertEqual(rendered, "Brief\nEND-7")

    def test_explicit_template_format_jinja2_on_registry_and_yaml(self):
        plain_yaml = self.prompts_dir / "plain.yaml"
        plain_yaml.write_text(
            yaml.dump({"greet": "Hi {{ who | upper }}!"}), encoding="utf-8"
        )
        self.assertEqual(
            self.service.format_prompt(
                "prompt:jinja_greeting", {"name": "Ada"}, template_format="jinja2"
            ),
            "Hello Ada!",
        )
        self.assertEqual(
            self.service.format_prompt(
                "yaml:plain.yaml#greet", {"who": "ada"}, template_format="jinja2"
            ),
            "Hi ADA!",
        )

    def test_unsupported_template_format_raises(self):
        with self.assertRaises(PromptFormatError):
            self.service.format_prompt(
                "prompt:legacy_greeting", {"name": "Ada"}, template_format="mustache"
            )

    # -------------------------------------------------------------------------
    # 3. Version resolution (.v<N>) & transitive SHA-256 content digests
    # -------------------------------------------------------------------------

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

    def test_version_resolution_fails_when_unversioned_and_versioned_coexist(self):
        (self.prompts_dir / "ambig.md.j2").write_text("unversioned", encoding="utf-8")
        (self.prompts_dir / "ambig.v1.md.j2").write_text("v1", encoding="utf-8")
        with self.assertRaises(PromptVersionError):
            self.service.resolve_prompt_info("file:ambig.md.j2")
        with self.assertRaises(PromptVersionError):
            self.service.get_prompt("file:ambig.md.j2", version=1)
        with self.assertRaises(PromptVersionError):
            self.service.resolve_prompt("file:ambig.md.j2")

    def test_version_resolution_missing_version_and_invalid_version(self):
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

    def test_version_resolution_duplicate_integer_versions_fail_loud(self):
        (self.prompts_dir / "dup.v1.md.j2").write_text("one", encoding="utf-8")
        (self.prompts_dir / "dup.v01.md.j2").write_text("zero-one", encoding="utf-8")
        with self.assertRaises(PromptVersionError):
            self.service.resolve_prompt_info("file:dup.md.j2")

    def test_version_resolution_explicit_versioned_filename(self):
        (self.prompts_dir / "pinned.v2.md.j2").write_text("two", encoding="utf-8")
        info = self.service.resolve_prompt_info("file:pinned.v2.md.j2")
        self.assertEqual(info.version, 2)
        with self.assertRaises(PromptVersionError):
            self.service.resolve_prompt_info("file:pinned.v2.md.j2", version=1)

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
            "{% extends 'base.j2' %}{% block b %}ROOT{% endblock %}",
            encoding="utf-8",
        )

        info1 = self.service.resolve_prompt_info("file:root.md.j2")
        info1_repeat = self.service.resolve_prompt_info("file:root.md.j2")
        self.assertEqual(info1.digest, info1_repeat.digest)
        self.assertEqual(
            set(info1.dependencies),
            {"base.j2", "partials/mid.j2", "partials/leaf.j2"},
        )

        # Modify deeply nested leaf partial -> digest must change
        leaf.write_text("LEAF-2", encoding="utf-8")
        info2 = self.service.resolve_prompt_info("file:root.md.j2")
        self.assertNotEqual(info1.digest, info2.digest)

        # Modify base template -> digest must change again
        base.write_text(
            "BASE-MOD {% include 'partials/mid.j2' %} {% block b %}{% endblock %}",
            encoding="utf-8",
        )
        info3 = self.service.resolve_prompt_info("file:root.md.j2")
        self.assertNotEqual(info2.digest, info3.digest)

    def test_transitive_digest_handles_circular_includes(self):
        a = self.prompts_dir / "a.j2"
        b = self.prompts_dir / "b.j2"
        a.write_text("{% if false %}{% include 'b.j2' %}{% endif %}A", encoding="utf-8")
        b.write_text("{% if false %}{% include 'a.j2' %}{% endif %}B", encoding="utf-8")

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

        # Changing unrelated sibling does not alter target's digest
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

        # Changing included partial DOES alter target's digest
        shared.write_text("SHARED-2", encoding="utf-8")
        info3 = self.service.resolve_prompt_info("yaml:cat.j2.yaml#target")
        self.assertNotEqual(info1.digest, info3.digest)


if __name__ == "__main__":
    unittest.main()
