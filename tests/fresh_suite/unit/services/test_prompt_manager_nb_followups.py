"""Regression tests for CC-007 deferred NB items (NB1, NB3, NB7, NB8, NB10, NB15, NB16)."""

import errno
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

import yaml

import agentmap.services.prompt_manager_service as pms_mod
from agentmap.agents.builtins.llm.llm_agent import LLMAgent
from agentmap.agents.builtins.summary_agent import SummaryAgent
from agentmap.exceptions import (
    PromptFormatError,
    PromptNotFoundError,
    PromptVersionError,
)
from agentmap.services.prompt_manager_service import PromptManagerService
from agentmap.services.prompt_resolution_helpers import format_legacy_template
from agentmap.services.prompt_resource_loader import load_registry_data
from tests.utils.mock_service_factory import MockServiceFactory


class TestPromptManagerNBFollowups(unittest.TestCase):
    """Focused coverage for NB1, NB3, NB7, NB8, NB10, NB15, and NB16."""

    def setUp(self):
        self.addCleanup(setattr, pms_mod, "_prompt_manager", pms_mod._prompt_manager)
        self.temp_dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.temp_dir, ignore_errors=True)
        self.prompts_dir = self.temp_dir / "prompts"
        self.prompts_dir.mkdir(parents=True)
        self.registry_path = self.prompts_dir / "registry.yaml"
        self.registry_path.write_text(yaml.dump({"greet": "hi"}), encoding="utf-8")

        self.mock_logging = MockServiceFactory.create_mock_logging_service()
        self.mock_config = MockServiceFactory.create_mock_app_config_service()
        self.mock_config.get_prompts_config.return_value = {
            "directory": str(self.prompts_dir),
            "registry_file": str(self.registry_path),
            "enable_cache": True,
        }
        self.service = PromptManagerService(self.mock_config, self.mock_logging)

    def test_nb1_include_fallback_list_and_ignore_missing(self):
        (self.prompts_dir / "real.j2").write_text("REAL", encoding="utf-8")
        (self.prompts_dir / "fb.md.j2").write_text(
            "{% include ['missing.j2', 'real.j2'] %}", encoding="utf-8"
        )
        info1 = self.service.get_prompt("file:fb.md.j2", {})
        self.assertEqual(info1.content, "REAL")
        self.assertEqual(info1.dependencies, ("real.j2",))

        # Adding higher-priority fallback switches rendered output and digest.
        (self.prompts_dir / "missing.j2").write_text("OVERRIDE", encoding="utf-8")
        info2 = self.service.get_prompt("file:fb.md.j2", {})
        self.assertEqual(info2.content, "OVERRIDE")
        self.assertNotEqual(info1.digest, info2.digest)

        (self.prompts_dir / "ign.md.j2").write_text(
            "A{% include 'absent.j2' ignore missing %}B", encoding="utf-8"
        )
        self.assertEqual(self.service.format_prompt("file:ign.md.j2", {}), "AB")

        (self.prompts_dir / "dyn_list.md.j2").write_text(
            "{% include ['real.j2', dyn_var] %}", encoding="utf-8"
        )
        with self.assertRaises(PromptFormatError):
            self.service.resolve_prompt_info("file:dyn_list.md.j2")

    def test_nb3_warm_cache_detects_new_version_and_ambiguity(self):
        (self.prompts_dir / "doc.v1.txt").write_text("V1", encoding="utf-8")
        self.assertEqual(self.service.resolve_prompt("file:doc.txt"), "V1")

        (self.prompts_dir / "doc.v2.txt").write_text("V2", encoding="utf-8")
        self.assertEqual(self.service.resolve_prompt("file:doc.txt"), "V2")

        (self.prompts_dir / "doc.txt").write_text("UNVER", encoding="utf-8")
        with self.assertRaises(PromptVersionError):
            self.service.resolve_prompt("file:doc.txt")

    def test_nb7_llm_and_summary_agents_render_j2_system_prompt(self):
        (self.prompts_dir / "hdr.j2").write_text("HDR", encoding="utf-8")
        (self.prompts_dir / "sys.md.j2").write_text(
            "{% include 'hdr.j2' %}:{{ role }}", encoding="utf-8"
        )
        llm_service = Mock()
        llm_service.call_llm.return_value = "ok"

        llm_agent = LLMAgent(
            name="llm_j2",
            prompt="file:sys.md.j2",
            context={"provider": "openai", "input_fields": ["role", "user_msg"]},
            logger=self.mock_logging.get_class_logger(self),
            prompt_manager_service=self.service,
        )
        llm_agent.configure_llm_service(llm_service)
        llm_agent.process({"role": "analyst", "user_msg": "hello"})
        sent_messages = llm_service.call_llm.call_args.kwargs["messages"]
        self.assertEqual(sent_messages[0]["content"], "HDR:analyst")

        with self.assertRaises(PromptFormatError):
            llm_agent.process({"user_msg": "missing role"})

        summary_agent = SummaryAgent(
            name="sum_j2",
            prompt="file:sys.md.j2",
            context={"llm": "openai", "input_fields": ["role", "text"]},
            logger=self.mock_logging.get_class_logger(self),
            prompt_manager_service=self.service,
        )
        summary_agent.configure_llm_service(llm_service)
        summary_agent.process({"role": "editor", "text": "body"})
        sum_messages = llm_service.call_llm.call_args.kwargs["messages"]
        self.assertEqual(sum_messages[0]["content"], "HDR:editor")

        with self.assertRaises(PromptFormatError):
            summary_agent.process({"text": "missing role"})

        # Without PromptManagerService, init succeeds for two-step injection,
        # and runtime process() fails loud on unrendered .j2 references.
        late_agent = LLMAgent(
            name="no_pm",
            prompt="file:sys.md.j2",
            context={"provider": "openai", "input_fields": ["role", "user_msg"]},
            logger=self.mock_logging.get_class_logger(self),
            prompt_manager_service=None,
        )
        late_agent.configure_llm_service(llm_service)
        with self.assertRaises(PromptFormatError):
            late_agent.process({"role": "analyst", "user_msg": "hello"})

    def test_nb8_corrupt_configured_registry_does_not_fall_back(self):
        bad_reg = self.temp_dir / "bad_registry.yaml"
        bad_reg.write_text(":\n  - [unclosed", encoding="utf-8")
        finder = Mock(return_value=self.registry_path)
        result = load_registry_data(
            bad_reg, finder, self.mock_logging.get_class_logger(self)
        )
        self.assertEqual(result, {})
        finder.assert_not_called()

    def test_nb10_unexpected_error_in_format_legacy_propagates(self):
        class Boom:
            def __str__(self):
                raise RuntimeError("boom str")

        with self.assertRaises(RuntimeError) as ctx:
            format_legacy_template(
                "Hi {x}", {"x": Boom()}, self.mock_logging.get_class_logger(self)
            )
        self.assertIn("boom str", str(ctx.exception))

    def test_nb15_symlink_loop_raises_prompt_format_error(self):
        a = self.prompts_dir / "loop_a.j2"
        b = self.prompts_dir / "loop_b.j2"
        a.symlink_to(b)
        b.symlink_to(a)
        with self.assertRaises(PromptFormatError) as ctx:
            self.service.resolve_prompt("file:loop_a.j2")
        cause = ctx.exception.__cause__
        self.assertTrue(
            isinstance(cause, RuntimeError)
            or (isinstance(cause, OSError) and cause.errno == errno.ELOOP),
            f"Unexpected cause for symlink loop: {cause!r}",
        )

    def test_nb16_empty_inline_string_rejects_version_pin(self):
        self.assertEqual(self.service.resolve_prompt(""), "")
        with self.assertRaises(PromptFormatError):
            self.service.resolve_prompt("", version=1)
        with self.assertRaises(PromptFormatError):
            self.service.format_prompt("", {}, version=1)
        with self.assertRaises(PromptFormatError):
            self.service.resolve_prompt_info("", version=1)

    def test_nb1_missing_include_still_raises_when_not_ignored(self):
        (self.prompts_dir / "missing_inc.md.j2").write_text(
            "{% include ['nope1.j2', 'nope2.j2'] %}", encoding="utf-8"
        )
        with self.assertRaises(PromptNotFoundError):
            self.service.format_prompt("file:missing_inc.md.j2", {})


if __name__ == "__main__":
    unittest.main()
