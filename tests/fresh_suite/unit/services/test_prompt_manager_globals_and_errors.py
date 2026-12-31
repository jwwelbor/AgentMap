"""Unit tests for PromptManagerService global helpers, errors, and workflow integration."""

import unittest
from pathlib import Path
from unittest.mock import Mock, mock_open, patch

import agentmap.services.prompt_manager_service as pms_mod
from agentmap.exceptions import (
    PromptFormatError,
    PromptNotFoundError,
    PromptResolutionError,
)
from agentmap.services.prompt_manager_service import (
    PromptManagerService,
    format_prompt,
    get_formatted_prompt,
    get_prompt_manager,
    resolve_prompt,
)
from tests.utils.mock_service_factory import MockServiceFactory


class TestPromptManagerGlobalsAndErrors(unittest.TestCase):
    """Tests for module-level helpers, error paths, scale, and end-to-end flow."""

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

    def test_get_prompt_manager_singleton_behavior(self):
        mock_container = Mock()
        mock_instance = Mock(spec=PromptManagerService)
        mock_container.prompt_manager_service.return_value = mock_instance
        with (patch("agentmap.runtime.runtime_manager.RuntimeManager") as mock_rm,):
            mock_rm.is_initialized.return_value = True
            mock_rm.get_container.return_value = mock_container
            pms_mod._prompt_manager = None
            m1 = get_prompt_manager()
            m2 = get_prompt_manager()
            self.assertIs(m1, m2)
            self.assertIs(m1, mock_instance)
            mock_rm.get_container.assert_called_once()
            mock_container.prompt_manager_service.assert_called_once()

    def test_global_resolve_and_format_helpers(self):
        self.assertEqual(resolve_prompt("Plain text"), "Plain text")
        self.assertIsNone(resolve_prompt(None))
        with patch(
            "agentmap.services.prompt_manager_service.get_prompt_manager"
        ) as mock_get:
            mock_manager = Mock()
            mock_manager.format_prompt.return_value = "Formatted prompt"
            mock_get.return_value = mock_manager
            self.assertEqual(
                format_prompt("Template {var}", {"var": "value"}), "Formatted prompt"
            )
            mock_manager.format_prompt.assert_called_once_with(
                "Template {var}", {"var": "value"}
            )

    def test_get_formatted_prompt_direct_and_fallback_chain(self):
        mock_logger = Mock()
        values = {"key": "value"}
        with patch(
            "agentmap.services.prompt_manager_service.get_prompt_manager"
        ) as mock_get:
            mock_manager = Mock()
            mock_manager.format_prompt.return_value = "Final formatted prompt"
            mock_get.return_value = mock_manager
            result = get_formatted_prompt(
                "Primary template", "fallback.txt", "Default", values, mock_logger, "T"
            )
            self.assertEqual(result, "Final formatted prompt")
            mock_manager.format_prompt.assert_called_once_with(
                "Primary template", values
            )

            mock_manager.format_prompt.side_effect = [
                PromptNotFoundError("Primary missing"),
                "Fallback formatted",
            ]
            result2 = get_formatted_prompt(
                "Primary template", "fallback.txt", "Default", values, mock_logger
            )
            self.assertEqual(result2, "Fallback formatted")

            # PromptFormatError / PromptVersionError must propagate instead of falling back.
            mock_manager.format_prompt.side_effect = PromptFormatError("Sandbox error")
            with self.assertRaises(PromptFormatError):
                get_formatted_prompt(
                    "Primary template", "fallback.txt", "Default", values, mock_logger
                )

    def test_resolve_prompt_unreadable_file_raises_prompt_format_error(self):
        with (
            patch.object(
                self.service,
                "_find_resource_with_confinement",
                return_value=(
                    Path("problematic_file.txt"),
                    None,
                    self.service.prompts_dir,
                ),
            ),
            patch(
                "agentmap.services.prompt_resource_loader.open_prompt_stream",
                side_effect=PermissionError("Access denied"),
            ),
        ):
            with self.assertRaises(PromptFormatError) as ctx:
                self.service.resolve_prompt("file:problematic_file.txt")
        self.assertIsInstance(ctx.exception, PromptResolutionError)
        self.assertIsInstance(ctx.exception.__cause__, PermissionError)
        self.assertIn("problematic_file.txt", str(ctx.exception))
        self.assertIn("Access denied", str(ctx.exception))

    def test_resolve_prompt_yaml_non_scalar_value(self):
        yaml_content = {"config": {"settings": {"complex": {"nested": "object"}}}}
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
            patch("yaml.safe_load", return_value=yaml_content),
        ):
            with self.assertRaises(PromptFormatError) as ctx:
                self.service.resolve_prompt("yaml:test.yaml#config.settings")
        self.assertIsInstance(ctx.exception, PromptResolutionError)
        self.assertIn("expected scalar", str(ctx.exception))

    def test_large_registry_and_repeated_cache_access(self):
        self.service._registry = {f"prompt_{i}": f"Content {i}" for i in range(1000)}
        self.assertEqual(
            self.service.resolve_prompt("prompt:prompt_500"), "Content 500"
        )
        self.assertEqual(len(self.service.get_registry()), 1000)

        self.service.enable_cache = True
        results = [self.service.resolve_prompt("prompt:prompt_1") for _ in range(10)]
        self.assertTrue(all(r == "Content 1" for r in results))
        self.assertIn(("prompt:prompt_1", None), self.service._cache)

    @patch("pathlib.Path.mkdir")
    def test_full_prompt_workflow_integration(self, _mock_mkdir):
        mock_config = MockServiceFactory.create_mock_app_config_service()
        mock_config.get_prompts_config.return_value = {
            "directory": "integration_prompts",
            "registry_file": "integration_prompts/registry.yaml",
            "enable_cache": True,
        }
        service = PromptManagerService(
            app_config_service=mock_config, logging_service=self.mock_logging_service
        )
        service._registry = {
            "user_greeting": "Welcome {username} to {system_name}!",
            "error_template": "Error in {component}: {error_details}",
            "success_message": "Processed {item_count} in {duration}ms",
        }
        self.assertEqual(
            service.format_prompt(
                "prompt:user_greeting", {"username": "TestUser", "system_name": "AM"}
            ),
            "Welcome TestUser to AM!",
        )
        self.assertEqual(
            service.format_prompt(
                "prompt:error_template", {"component": "PM", "error_details": "miss"}
            ),
            "Error in PM: miss",
        )
        self.assertEqual(
            service.format_prompt(
                "prompt:success_message", {"item_count": 150, "duration": 2500}
            ),
            "Processed 150 in 2500ms",
        )
        info = service.get_service_info()
        self.assertEqual(info["registry_size"], 3)
        self.assertEqual(info["cache_size"], 3)


if __name__ == "__main__":
    unittest.main()
