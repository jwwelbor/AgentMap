"""Regression tests for CC-007 deep-review round 1 blockers and high-value fixes."""

import asyncio
import shutil
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import yaml

import agentmap.services.prompt_manager_service as pms_mod
from agentmap.agents.builtins.llm.anthropic_agent import AnthropicAgent
from agentmap.agents.builtins.llm.google_agent import GoogleAgent
from agentmap.agents.builtins.llm.llm_agent import LLMAgent
from agentmap.agents.builtins.llm.openai_agent import OpenAIAgent
from agentmap.exceptions import PromptFormatError, PromptNotFoundError
from agentmap.exceptions.base_exceptions import PathTraversalError
from agentmap.services.prompt_manager_service import PromptManagerService
from tests.utils.mock_service_factory import MockServiceFactory


class TestPromptManagerDeepReviewFixes(unittest.TestCase):
    """Covers c-01, c-02, e-02, G5, G6, G9, G10, G15, G18, and cache eviction."""

    def setUp(self):
        self.addCleanup(setattr, pms_mod, "_prompt_manager", pms_mod._prompt_manager)
        self.temp_dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.temp_dir, ignore_errors=True)
        self.prompts_dir = self.temp_dir / "prompts"
        self.prompts_dir.mkdir(parents=True)
        self.registry_path = self.prompts_dir / "registry.yaml"
        self.registry_path.write_text(yaml.dump({"greet": "hi"}), encoding="utf-8")

        self.mock_logging = MockServiceFactory.create_mock_logging_service()
        self.logger = self.mock_logging.get_class_logger(self)
        self.mock_config = MockServiceFactory.create_mock_app_config_service()
        self.mock_config.get_prompts_config.return_value = {
            "directory": str(self.prompts_dir),
            "registry_file": str(self.registry_path),
            "enable_cache": True,
        }
        self.service = PromptManagerService(self.mock_config, self.mock_logging)

    def test_c01_llm_subclasses_accept_prompt_manager_and_render_j2(self):
        (self.prompts_dir / "sub.md.j2").write_text("Role={{ role }}", encoding="utf-8")
        llm_service = Mock()
        llm_service.call_llm.return_value = "ok"
        for agent_cls in (AnthropicAgent, OpenAIAgent, GoogleAgent):
            with self.subTest(agent_cls=agent_cls.__name__):
                agent = agent_cls(
                    name=f"{agent_cls.__name__}_j2",
                    prompt="file:sub.md.j2",
                    context={"input_fields": ["role", "q"]},
                    logger=self.logger,
                    prompt_manager_service=self.service,
                )
                agent.configure_llm_service(llm_service)
                agent.process({"role": "reviewer", "q": "hi"})
                msgs = llm_service.call_llm.call_args.kwargs["messages"]
                self.assertEqual(msgs[0]["content"], "Role=reviewer")

        # Two-step PromptCapableAgent late injection still works for .j2.
        late = LLMAgent(
            name="late_j2",
            prompt="file:sub.md.j2",
            context={"provider": "openai", "input_fields": ["role", "q"]},
            logger=self.logger,
        )
        late.configure_prompt_service(self.service)
        late.configure_llm_service(llm_service)
        late.process({"role": "late", "q": "hi"})
        self.assertEqual(
            llm_service.call_llm.call_args.kwargs["messages"][0]["content"],
            "Role=late",
        )

    def test_c02_failed_j2_render_does_not_poison_inputs_memory(self):
        (self.prompts_dir / "need_role.md.j2").write_text(
            "Role={{ role }}", encoding="utf-8"
        )
        llm_service = Mock()
        llm_service.call_llm.return_value = "ok"
        agent = LLMAgent(
            name="retry_j2",
            prompt="file:need_role.md.j2",
            context={"provider": "openai", "input_fields": ["role", "q"]},
            logger=self.logger,
            prompt_manager_service=self.service,
        )
        agent.configure_llm_service(llm_service)
        shared_inputs = {"q": "hello"}
        with self.assertRaises(PromptFormatError):
            agent.process(shared_inputs)
        self.assertNotIn("memory", shared_inputs)

        shared_inputs["role"] = "analyst"
        agent.process(shared_inputs)
        self.assertEqual(
            llm_service.call_llm.call_args.kwargs["messages"][0]["content"],
            "Role=analyst",
        )

    def test_e02_llm_agent_process_async_renders_j2_and_fails_loud(self):
        (self.prompts_dir / "async_sys.md.j2").write_text(
            "Async={{ role }}", encoding="utf-8"
        )
        llm_service = Mock()
        llm_service.call_llm_async = AsyncMock(
            return_value=SimpleNamespace(text="done", text_status="ok")
        )
        agent = LLMAgent(
            name="async_j2",
            prompt="file:async_sys.md.j2",
            context={"provider": "openai", "input_fields": ["role", "q"]},
            logger=self.logger,
            prompt_manager_service=self.service,
        )
        agent.configure_llm_service(llm_service)
        bad_inputs = {"q": "hi"}
        with self.assertRaises(PromptFormatError):
            asyncio.run(agent.process_async(bad_inputs))
        self.assertNotIn("memory", bad_inputs)

        asyncio.run(agent.process_async({"role": "ops", "q": "hi"}))
        msgs = llm_service.call_llm_async.call_args.kwargs["messages"]
        self.assertEqual(msgs[0]["content"], "Async=ops")

    def test_g5_yaml_prose_without_hash_passes_through_without_service(self):
        prose = "yaml: respond with valid YAML only"
        agent = LLMAgent(
            name="prose_yaml",
            prompt=prose,
            context={"provider": "openai", "input_fields": ["q"]},
            logger=self.logger,
            prompt_manager_service=None,
        )
        llm_service = Mock()
        llm_service.call_llm.return_value = "ok"
        agent.configure_llm_service(llm_service)
        agent.process({"q": "hi"})
        self.assertEqual(
            llm_service.call_llm.call_args.kwargs["messages"][0]["content"], prose
        )

    def test_g6_render_jinja_allows_self_key(self):
        (self.prompts_dir / "self_key.md.j2").write_text(
            "hi={{ name }}", encoding="utf-8"
        )
        self.assertEqual(
            self.service.format_prompt(
                "file:self_key.md.j2", {"self": "alice", "name": "bob"}
            ),
            "hi=bob",
        )

    def test_g9_g10_g15_g18_security_and_contract_edges(self):
        (self.prompts_dir / "ign_trav.md.j2").write_text(
            "{% include '../secret.txt' ignore missing %}", encoding="utf-8"
        )
        with self.assertRaises(PathTraversalError):
            self.service.format_prompt("file:ign_trav.md.j2", {})

        with self.assertRaises(PromptFormatError):
            self.service.resolve_prompt("file:bad\x00name.txt")
        with self.assertRaises(PromptFormatError):
            self.service.format_prompt(None, {})  # type: ignore[arg-type]
        with self.assertRaises(PromptFormatError):
            self.service.resolve_prompt(None, version=1)  # type: ignore[arg-type]

        (self.prompts_dir / "foo.v1.md.j2").write_text("v1", encoding="utf-8")
        a = self.prompts_dir / "foo.v2.md.j2"
        b = self.prompts_dir / "loop_target.j2"
        a.symlink_to(b)
        b.symlink_to(a)
        with self.assertRaises(PromptFormatError):
            self.service.resolve_prompt("file:foo.md.j2")

    def test_cache_eviction_removes_stale_and_deleted_entries(self):
        doc_v1 = self.prompts_dir / "doc.v1.txt"
        doc_v1.write_text("v1", encoding="utf-8")
        key = ("file:doc.txt", None)

        self.assertEqual(self.service.resolve_prompt("file:doc.txt"), "v1")
        self.assertIn(key, self.service._cache)
        self.assertEqual(self.service._cache_targets[key], str(doc_v1.resolve()))

        doc_v2 = self.prompts_dir / "doc.v2.txt"
        doc_v2.write_text("v2", encoding="utf-8")
        self.assertEqual(self.service.resolve_prompt("file:doc.txt"), "v2")
        self.assertEqual(self.service._cache_targets[key], str(doc_v2.resolve()))

        doc_v1.unlink()
        doc_v2.unlink()
        with self.assertRaises(PromptNotFoundError):
            self.service.resolve_prompt("file:doc.txt")
        self.assertNotIn(key, self.service._cache)
        self.assertNotIn(key, self.service._cache_targets)


if __name__ == "__main__":
    unittest.main()
