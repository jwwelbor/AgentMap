"""Unit tests for CC-007: fail-loud prompt resolution, sandboxed .j2, and YAML catalogs."""

import logging
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import yaml

import agentmap.services.prompt_manager_service as pms_mod
from agentmap.agents.builtins.llm.llm_agent import LLMAgent
from agentmap.agents.builtins.summary_agent import SummaryAgent
from agentmap.exceptions import (
    PromptFormatError,
    PromptNotFoundError,
    PromptResolutionError,
    PromptVersionError,
)
from agentmap.exceptions.base_exceptions import AgentMapException, PathTraversalError
from agentmap.services.prompt_manager_service import (
    PromptManagerService,
    get_formatted_prompt,
)
from tests.utils.mock_service_factory import MockServiceFactory


class TestPromptManagerFailLoudAndJ2(unittest.TestCase):
    """Tests for fail-loud resolution, sandboxed Jinja2 rendering, and security guards."""

    def setUp(self):
        self.addCleanup(setattr, pms_mod, "_prompt_manager", pms_mod._prompt_manager)
        self.temp_dir = Path(tempfile.mkdtemp())
        self.prompts_dir = self.temp_dir / "prompts"
        self.prompts_dir.mkdir(parents=True)
        self.registry_path = self.prompts_dir / "registry.yaml"
        self.registry_path.write_text(
            yaml.dump(
                {
                    "legacy_greeting": "Hello {name}!",
                    "jinja_greeting": "Hello {{ name }}!",
                    "literal_prefix": "file:should_not_redispatch.txt",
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

    def test_non_scalar_registry_and_corrupt_yaml_fail_loud(self):
        with self.assertRaises(PromptFormatError):
            self.service.resolve_prompt("prompt:bad_list")
        bad_yaml = self.prompts_dir / "broken.yaml"
        bad_yaml.write_text("key: [unclosed\n", encoding="utf-8")
        with self.assertRaises(PromptFormatError):
            self.service.resolve_prompt("yaml:broken.yaml#key")

    def test_agents_propagate_prompt_resolution_error(self):
        with self.assertRaises(PromptNotFoundError):
            LLMAgent(
                name="test_llm",
                prompt="file:does_not_exist.txt",
                prompt_manager_service=self.service,
            )
        agent = LLMAgent(name="test_llm_late", prompt="prompt:nonexistent_ref")
        with self.assertRaises(PromptNotFoundError):
            agent.configure_prompt_service(self.service)
        with self.assertRaises(PromptNotFoundError):
            SummaryAgent(
                name="test_summary",
                prompt="yaml:missing.yaml#section.prompt",
                prompt_manager_service=self.service,
            )

    def test_get_formatted_prompt_fallback_and_unexpected_errors(self):
        logger = logging.getLogger("test_get_formatted_prompt")
        with patch(
            "agentmap.services.prompt_manager_service._prompt_manager", self.service
        ):
            with self.assertRaises(PromptResolutionError) as ctx:
                get_formatted_prompt(
                    primary_prompt="prompt:missing_primary",
                    template_file="file:missing_file.txt",
                    default_template="",
                    values={"x": 1},
                    logger=logger,
                    context_name="TestCtx",
                )
            self.assertIsInstance(ctx.exception.__cause__, PromptNotFoundError)

            # Resolved text starting with 'file:' is not re-dispatched as a reference.
            self.assertEqual(
                get_formatted_prompt(
                    primary_prompt="prompt:literal_prefix",
                    template_file="",
                    default_template="fallback",
                    values={},
                    logger=logger,
                ),
                "file:should_not_redispatch.txt",
            )

            # Unexpected bugs propagate rather than silently falling back.
            with patch.object(
                self.service, "format_prompt", side_effect=TypeError("boom")
            ):
                with self.assertRaises(TypeError):
                    get_formatted_prompt(
                        primary_prompt="prompt:legacy_greeting",
                        template_file="",
                        default_template="fallback",
                        values={"name": "Ada"},
                        logger=logger,
                    )

    def test_get_formatted_prompt_renders_j2_file_reference(self):
        (self.prompts_dir / "helper.md.j2").write_text(
            "{% if loud %}{{ msg | upper }}{% else %}{{ msg }}{% endif %}",
            encoding="utf-8",
        )
        with patch(
            "agentmap.services.prompt_manager_service._prompt_manager", self.service
        ):
            rendered = get_formatted_prompt(
                primary_prompt="file:helper.md.j2",
                template_file="",
                default_template="",
                values={"loud": True, "msg": "hello"},
                logger=logging.getLogger("test_j2"),
            )
        self.assertEqual(rendered, "HELLO")

    def test_j2_conditionals_loops_trim_and_json_braces(self):
        (self.prompts_dir / "review.md.j2").write_text(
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

        (self.prompts_dir / "json_out.md.j2").write_text(
            'Return {"name": "{{ name }}", "ok": true}', encoding="utf-8"
        )
        self.assertEqual(
            self.service.format_prompt("file:json_out.md.j2", {"name": "Alice"}),
            'Return {"name": "Alice", "ok": true}',
        )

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

    def test_j2_errors_strict_missing_syntax_sandbox_and_utf8(self):
        (self.prompts_dir / "strict.md.j2").write_text(
            "Hello {{ missing_name }}!", encoding="utf-8"
        )
        with self.assertRaises(PromptFormatError) as ctx:
            self.service.format_prompt("file:strict.md.j2", {})
        self.assertIn("missing_name", str(ctx.exception))

        (self.prompts_dir / "broken_inc.md.j2").write_text(
            "{% include 'partials/nope.j2' %}", encoding="utf-8"
        )
        with self.assertRaises(PromptNotFoundError):
            self.service.format_prompt("file:broken_inc.md.j2", {})

        (self.prompts_dir / "syntax.md.j2").write_text(
            "{% if unclosed %}hi", encoding="utf-8"
        )
        with self.assertRaises(PromptFormatError):
            self.service.format_prompt("file:syntax.md.j2", {})

        (self.prompts_dir / "unsafe.md.j2").write_text(
            "{{ ''.__class__.__mro__ }}", encoding="utf-8"
        )
        with self.assertRaises(PromptFormatError) as sandbox_ctx:
            self.service.format_prompt("file:unsafe.md.j2", {})
        self.assertIn("sandbox", str(sandbox_ctx.exception).lower())

        # Invalid UTF-8 partial must raise PromptFormatError (NB8).
        (self.prompts_dir / "bad_bytes.j2").write_bytes(b"\xff\xfe\x00invalid")
        (self.prompts_dir / "uses_bad.md.j2").write_text(
            "{% include 'bad_bytes.j2' %}", encoding="utf-8"
        )
        with self.assertRaises(PromptFormatError):
            self.service.format_prompt("file:uses_bad.md.j2", {})

    def test_j2_dynamic_include_and_extends_rejected(self):
        (self.prompts_dir / "dyn_inc.md.j2").write_text(
            "{% include partial_name %}", encoding="utf-8"
        )
        (self.prompts_dir / "dyn_ext.md.j2").write_text(
            "{% extends base_name %}", encoding="utf-8"
        )
        for ref in ("file:dyn_inc.md.j2", "file:dyn_ext.md.j2"):
            with self.subTest(ref=ref):
                with self.assertRaises(PromptFormatError) as ctx:
                    self.service.resolve_prompt_info(ref)
                self.assertIn("dynamic", str(ctx.exception).lower())

    def test_j2_unconditional_include_cycle_raises_prompt_format_error(self):
        (self.prompts_dir / "loop_a.j2").write_text(
            "{% include 'loop_b.j2' %}", encoding="utf-8"
        )
        (self.prompts_dir / "loop_b.j2").write_text(
            "{% include 'loop_a.j2' %}", encoding="utf-8"
        )
        with self.assertRaises(PromptFormatError):
            self.service.format_prompt("file:loop_a.j2", {})

    def test_path_traversal_blocked_on_root_refs_and_symlinks_and_includes(self):
        secret = self.temp_dir / "secret.txt"
        secret.write_text("TOP SECRET", encoding="utf-8")
        secret_yaml = self.temp_dir / "secret.yaml"
        secret_yaml.write_text(yaml.dump({"k": "SECRET"}), encoding="utf-8")

        with self.assertRaises(PathTraversalError):
            self.service.resolve_prompt("file:../secret.txt")
        with self.assertRaises(PathTraversalError):
            self.service.resolve_prompt("yaml:../secret.yaml#k")

        link = self.prompts_dir / "escape_link.txt"
        link.symlink_to(secret)
        with self.assertRaises(PathTraversalError):
            self.service.resolve_prompt("file:escape_link.txt")

        # Include traversal inside .j2 is also blocked by ConfinedFileSystemLoader.
        (self.prompts_dir / "traversal.md.j2").write_text(
            "{% include '../secret.txt' %}", encoding="utf-8"
        )
        with self.assertRaises(PathTraversalError):
            self.service.format_prompt("file:traversal.md.j2", {})

        # Explicit absolute paths remain supported.
        self.assertEqual(self.service.resolve_prompt(f"file:{secret}"), "TOP SECRET")

    def test_legacy_non_j2_and_explicit_jinja2_format(self):
        (self.prompts_dir / "legacy.txt").write_text("Hi {who}!", encoding="utf-8")
        self.assertEqual(
            self.service.format_prompt("file:legacy.txt", {"who": "Dev"}), "Hi Dev!"
        )
        self.assertEqual(
            self.service.format_prompt("prompt:legacy_greeting", {"name": "Dev"}),
            "Hello Dev!",
        )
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
        with self.assertRaises(PromptFormatError):
            self.service.format_prompt(
                "prompt:legacy_greeting", {"name": "Ada"}, template_format="mustache"
            )

    def test_j2_yaml_catalog_renders_through_sandboxed_jinja2(self):
        partials = self.prompts_dir / "partials"
        partials.mkdir()
        (partials / "footer.j2").write_text("END-{{ code }}", encoding="utf-8")
        (self.prompts_dir / "catalog.j2.yaml").write_text(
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


if __name__ == "__main__":
    unittest.main()
