"""Unit tests for PromptManagerService init, registry loading, and resource finding."""

import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, mock_open, patch

import yaml

import agentmap.services.prompt_manager_service as pms_mod
from agentmap.services.prompt_manager_service import PromptManagerService
from tests.utils.mock_service_factory import MockServiceFactory


class TestPromptManagerServiceCore(unittest.TestCase):
    """Tests for initialization, registry loading, resource lookup, and embedded fallback."""

    def setUp(self):
        self.addCleanup(setattr, pms_mod, "_prompt_manager", pms_mod._prompt_manager)
        self.mock_logging_service = MockServiceFactory.create_mock_logging_service()
        self.mock_app_config_service = (
            MockServiceFactory.create_mock_app_config_service()
        )
        self.prompts_config = {
            "directory": "test_prompts",
            "registry_file": "test_prompts/registry.yaml",
            "enable_cache": True,
        }
        self.mock_app_config_service.get_prompts_config.return_value = (
            self.prompts_config
        )
        self.temp_dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.temp_dir, ignore_errors=True)
        self.test_prompts_dir = Path(self.temp_dir) / "test_prompts"
        self.test_prompts_dir.mkdir(exist_ok=True)
        with patch("pathlib.Path.mkdir"):
            self.service = PromptManagerService(
                app_config_service=self.mock_app_config_service,
                logging_service=self.mock_logging_service,
            )
        self.mock_registry = {
            "welcome": "Welcome to AgentMap!",
            "error": "An error occurred: {error_message}",
        }

    def test_service_initialization(self):
        self.assertEqual(self.service.config, self.mock_app_config_service)
        self.assertIsNotNone(self.service.logger)
        self.assertEqual(self.service.prompts_dir, Path("test_prompts"))
        self.assertEqual(self.service.registry_path, Path("test_prompts/registry.yaml"))
        self.assertTrue(self.service.enable_cache)
        self.mock_logging_service.get_class_logger.assert_called_once()
        self.assertIsInstance(self.service._cache, dict)

    def test_service_initialization_with_custom_config(self):
        custom_config = {
            "directory": "custom_prompts",
            "registry_file": "custom_prompts/custom_registry.yaml",
            "enable_cache": False,
        }
        mock_config = MockServiceFactory.create_mock_app_config_service()
        mock_config.get_prompts_config.return_value = custom_config
        with patch("pathlib.Path.mkdir"):
            service = PromptManagerService(
                app_config_service=mock_config,
                logging_service=self.mock_logging_service,
            )
        self.assertEqual(service.prompts_dir, Path("custom_prompts"))
        self.assertEqual(
            service.registry_path, Path("custom_prompts/custom_registry.yaml")
        )
        self.assertFalse(service.enable_cache)

    @patch("pathlib.Path.exists")
    @patch("builtins.open", new_callable=mock_open)
    @patch("yaml.safe_load")
    def test_load_registry_from_configured_path(
        self, mock_yaml_load, mock_file_open, mock_exists
    ):
        mock_exists.return_value = True
        mock_yaml_load.return_value = self.mock_registry
        with patch("pathlib.Path.mkdir"):
            service = PromptManagerService(
                app_config_service=self.mock_app_config_service,
                logging_service=self.mock_logging_service,
            )
        self.assertEqual(service._registry, self.mock_registry)
        mock_file_open.assert_called_once()
        mock_yaml_load.assert_called_once()

    @patch("pathlib.Path.exists")
    def test_load_registry_file_not_found(self, mock_exists):
        mock_exists.return_value = False
        with patch.object(PromptManagerService, "_find_resource", return_value=None):
            with patch("pathlib.Path.mkdir"):
                service = PromptManagerService(
                    app_config_service=self.mock_app_config_service,
                    logging_service=self.mock_logging_service,
                )
        self.assertEqual(service._registry, {})

    @patch("pathlib.Path.exists")
    @patch("builtins.open", new_callable=mock_open)
    @patch("yaml.safe_load")
    def test_load_registry_yaml_parse_error(
        self, mock_yaml_load, _mock_file_open, mock_exists
    ):
        mock_exists.return_value = True
        mock_yaml_load.side_effect = yaml.YAMLError("Invalid YAML")
        with patch("pathlib.Path.mkdir"):
            service = PromptManagerService(
                app_config_service=self.mock_app_config_service,
                logging_service=self.mock_logging_service,
            )
        self.assertEqual(service._registry, {})

    @patch("pathlib.Path.exists")
    @patch("builtins.open", new_callable=mock_open)
    @patch("yaml.safe_load")
    def test_load_registry_with_system_fallback(
        self, mock_yaml_load, _mock_file_open, mock_exists
    ):
        mock_exists.side_effect = [False, True]
        mock_yaml_load.return_value = {"system_prompt": "System prompt"}
        with patch.object(PromptManagerService, "_find_resource") as mock_find:
            mock_find.return_value = Path("system/registry.yaml")
            with patch("pathlib.Path.mkdir"):
                service = PromptManagerService(
                    app_config_service=self.mock_app_config_service,
                    logging_service=self.mock_logging_service,
                )
        self.assertEqual(service._registry, {"system_prompt": "System prompt"})

    def test_find_resource_absolute_path_exists(self):
        temp_file = Path(self.temp_dir) / "test_resource.txt"
        temp_file.write_text("test content")
        self.assertEqual(self.service._find_resource(str(temp_file)), temp_file)

    def test_find_resource_local_path_exists(self):
        local_file = self.test_prompts_dir / "local_resource.txt"
        local_file.write_text("local content")
        with patch.object(self.service, "prompts_dir", self.test_prompts_dir):
            self.assertEqual(
                self.service._find_resource("local_resource.txt"), local_file
            )

    def test_find_resource_embedded_resource(self):
        with patch.object(self.service, "_try_get_resource") as mock_try_get:
            mock_embedded = Path("embedded/resource.txt")
            mock_try_get.return_value = mock_embedded
            self.assertEqual(
                self.service._find_resource("nonexistent_local.txt"), mock_embedded
            )
            mock_try_get.assert_called_once_with("nonexistent_local.txt")

    def test_find_resource_not_found_anywhere(self):
        with patch.object(self.service, "_try_get_resource", return_value=None):
            self.assertIsNone(self.service._find_resource("completely_missing.txt"))

    @patch("importlib.resources.files")
    def test_try_get_resource_modern_importlib(self, mock_files):
        mock_resource = Mock()
        mock_resource.is_file.return_value = True
        mock_files.return_value.joinpath.return_value = mock_resource
        self.assertEqual(
            self.service._try_get_resource("test_resource.txt"), mock_resource
        )
        mock_files.assert_called_once_with(self.service.template_location)

    def test_try_get_resource_handles_import_failures_gracefully(self):
        with (
            patch("importlib.resources.files", side_effect=ImportError),
            patch("importlib.util.find_spec", return_value=None),
        ):
            self.assertIsNone(self.service._try_get_resource("missing_resource.txt"))

    def test_try_get_resource_spec_fallback_works(self):
        with (
            patch("importlib.resources.files", side_effect=ImportError),
            patch("importlib.util.find_spec") as mock_find_spec,
            patch("pathlib.Path.exists", return_value=True),
        ):
            mock_spec = Mock()
            mock_spec.origin = "/path/to/package/__init__.py"
            mock_find_spec.return_value = mock_spec
            result = self.service._try_get_resource("resource.txt")
            self.assertIsInstance(result, Path)
            mock_find_spec.assert_called_once()


if __name__ == "__main__":
    unittest.main()
