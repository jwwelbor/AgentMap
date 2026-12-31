"""Unit tests for PromptManagerService resolution, caching, and legacy formatting."""

import unittest
from pathlib import Path
from unittest.mock import mock_open, patch

import agentmap.services.prompt_manager_service as pms_mod
from agentmap.exceptions import PromptFormatError, PromptNotFoundError
from agentmap.services.prompt_manager_service import PromptManagerService
from tests.utils.mock_service_factory import MockServiceFactory


class TestPromptManagerResolutionAndFormat(unittest.TestCase):
    """Tests for prompt/file/yaml resolution, caching, formatting, and management."""

    def setUp(self):
        self.addCleanup(setattr, pms_mod, "_prompt_manager", pms_mod._prompt_manager)
        self.mock_logging_service = MockServiceFactory.create_mock_logging_service()
        self.mock_app_config_service = (
            MockServiceFactory.create_mock_app_config_service()
        )
        self.mock_app_config_service.get_prompts_config.return_value = {
            "directory": "test_prompts",
            "registry_file": "test_prompts/registry.yaml",
            "enable_cache": True,
        }
        with patch("pathlib.Path.mkdir"):
            self.service = PromptManagerService(
                app_config_service=self.mock_app_config_service,
                logging_service=self.mock_logging_service,
            )
        self.mock_registry = {
            "welcome": "Welcome to AgentMap!",
            "error": "An error occurred: {error_message}",
            "success": "Operation completed successfully.",
            "complex": "Process {item_count} items with {mode} mode at {timestamp}.",
        }

    def test_resolve_prompt_registry_reference(self):
        self.service._registry = self.mock_registry
        self.assertEqual(
            self.service.resolve_prompt("prompt:welcome"), "Welcome to AgentMap!"
        )

    def test_resolve_prompt_registry_reference_not_found(self):
        self.service._registry = self.mock_registry
        with self.assertRaises(PromptNotFoundError) as ctx:
            self.service.resolve_prompt("prompt:nonexistent")
        self.assertIn("nonexistent", str(ctx.exception))

    def test_resolve_prompt_file_reference(self):
        with (
            patch.object(
                self.service,
                "_find_resource_with_confinement",
                return_value=(Path("test_prompt.txt"), None, self.service.prompts_dir),
            ),
            patch(
                "agentmap.services.prompt_resource_loader.open_prompt_stream",
                mock_open(read_data="File prompt content"),
            ) as mock_stream,
        ):
            result = self.service.resolve_prompt("file:test_prompt.txt")
        self.assertEqual(result, "File prompt content")
        mock_stream.assert_called_once()

    def test_resolve_prompt_file_reference_not_found(self):
        with patch.object(
            self.service,
            "_find_resource_with_confinement",
            return_value=(None, None, None),
        ):
            with self.assertRaises(PromptNotFoundError) as ctx:
                self.service.resolve_prompt("file:missing.txt")
        self.assertIn("missing.txt", str(ctx.exception))

    @patch("yaml.safe_load")
    def test_resolve_prompt_yaml_reference(self, mock_yaml_load):
        mock_yaml_load.return_value = {
            "prompts": {
                "greeting": "Hello from YAML!",
                "nested": {"deep": "Deep YAML value"},
            }
        }
        with (
            patch.object(
                self.service,
                "_find_resource_with_confinement",
                return_value=(Path("test.yaml"), None, self.service.prompts_dir),
            ),
            patch(
                "agentmap.services.prompt_resource_loader.open_prompt_stream",
                mock_open(read_data="ignored"),
            ),
        ):
            self.assertEqual(
                self.service.resolve_prompt("yaml:test.yaml#prompts.greeting"),
                "Hello from YAML!",
            )
            self.assertEqual(
                self.service.resolve_prompt("yaml:test.yaml#prompts.nested.deep"),
                "Deep YAML value",
            )

    @patch("yaml.safe_load")
    def test_resolve_prompt_yaml_reference_key_not_found(self, mock_yaml_load):
        mock_yaml_load.return_value = {"existing": "value"}
        with (
            patch.object(
                self.service,
                "_find_resource_with_confinement",
                return_value=(Path("test.yaml"), None, self.service.prompts_dir),
            ),
            patch(
                "agentmap.services.prompt_resource_loader.open_prompt_stream",
                mock_open(read_data="ignored"),
            ),
        ):
            with self.assertRaises(PromptNotFoundError) as ctx:
                self.service.resolve_prompt("yaml:test.yaml#missing.key")
        self.assertIn("missing.key", str(ctx.exception))

    def test_resolve_prompt_yaml_reference_invalid_format(self):
        with self.assertRaises(PromptFormatError) as ctx:
            self.service.resolve_prompt("yaml:missing_hash_key")
        self.assertIn("missing #key", str(ctx.exception))

    def test_resolve_prompt_plain_and_empty(self):
        self.assertEqual(
            self.service.resolve_prompt("This is just plain text"),
            "This is just plain text",
        )
        self.assertIsNone(self.service.resolve_prompt(None))
        self.assertEqual(self.service.resolve_prompt(""), "")

    def test_resolve_prompt_caching_enabled_and_disabled(self):
        self.service._registry = self.mock_registry
        self.service.enable_cache = True
        self.assertEqual(
            self.service.resolve_prompt("prompt:welcome"), "Welcome to AgentMap!"
        )
        self.assertEqual(
            self.service.resolve_prompt("prompt:welcome"), "Welcome to AgentMap!"
        )
        self.assertEqual(
            self.service._cache[("prompt:welcome", None)], "Welcome to AgentMap!"
        )

        self.service.clear_cache()
        self.service.enable_cache = False
        self.service.resolve_prompt("prompt:welcome")
        self.assertEqual(len(self.service._cache), 0)

    def test_format_prompt_with_langchain(self):
        template = "Hello {name}, you have {count} messages."
        values = {"name": "Alice", "count": 5}
        with patch("langchain_core.prompts.PromptTemplate") as mock_cls:
            mock_cls.return_value.format.return_value = (
                "Hello Alice, you have 5 messages."
            )
            result = self.service.format_prompt(template, values)
        self.assertEqual(result, "Hello Alice, you have 5 messages.")
        mock_cls.assert_called_once_with(
            template=template, input_variables=["name", "count"]
        )
        mock_cls.return_value.format.assert_called_once_with(**values)

    def test_format_prompt_fallbacks(self):
        with patch(
            "langchain_core.prompts.PromptTemplate", side_effect=ImportError("missing")
        ):
            self.assertEqual(
                self.service.format_prompt("Hello {name}", {"name": "Bob"}),
                "Hello Bob",
            )
            partial = self.service.format_prompt(
                "Hello {name}, score {missing}", {"name": "Charlie"}
            )
            self.assertIn("Charlie", partial)
            self.assertIn("{missing}", partial)
            unclosed = self.service.format_prompt(
                "Template with {unclosed", {"var": "value"}
            )
            self.assertIsInstance(unclosed, str)
            self.assertTrue(len(unclosed) > 0)

    def test_format_prompt_with_prompt_reference(self):
        self.service._registry = self.mock_registry
        self.assertEqual(
            self.service.format_prompt("prompt:error", {"error_message": "boom"}),
            "An error occurred: boom",
        )
        self.assertEqual(
            self.service.format_prompt(
                "prompt:complex",
                {"item_count": 42, "mode": "strict", "timestamp": "2024-01-01"},
            ),
            "Process 42 items with strict mode at 2024-01-01.",
        )

    def test_registry_copy_clear_cache_and_service_info(self):
        self.service._registry = self.mock_registry.copy()
        copied = self.service.get_registry()
        self.assertEqual(copied, self.mock_registry)
        self.assertIsNot(copied, self.service._registry)
        copied["new_key"] = "val"
        self.assertNotIn("new_key", self.service._registry)

        self.service._cache = {("prompt:test1", None): "cached"}
        self.service._cache_targets = {("prompt:test1", None): "/tmp/a"}
        info = self.service.get_service_info()
        self.assertEqual(info["service"], "PromptManagerService")
        self.assertEqual(info["cache_size"], 1)
        self.assertEqual(info["supported_prefixes"], ["prompt:", "file:", "yaml:"])

        self.service.clear_cache()
        self.assertEqual(len(self.service._cache), 0)
        self.assertEqual(len(self.service._cache_targets), 0)


if __name__ == "__main__":
    unittest.main()
