"""
PromptManagerService for AgentMap.

Provides fail-loud prompt resolution across registry (`prompt:`), file (`file:`),
and YAML (`yaml:`) references, sandboxed Jinja2 (`.j2` / `*.j2.yaml`) rendering,
optional `.v<N>` prompt versioning, and deterministic transitive SHA-256 digests.
"""

import importlib.resources
import importlib.util
import logging
import os
import sys
from importlib.resources.abc import Traversable
from pathlib import Path
from typing import IO, Any, Dict, Optional, Tuple, Union

import yaml
from jinja2.sandbox import SandboxedEnvironment

from agentmap.exceptions.service_exceptions import (
    PromptFormatError,
    PromptNotFoundError,
    PromptResolutionError,
)
from agentmap.models.prompt_models import PromptInfo
from agentmap.services.config.app_config_service import AppConfigService
from agentmap.services.logging_service import LoggingService
from agentmap.services.prompt_template_utils import (
    collect_template_dependencies,
    compute_prompt_digest,
    create_jinja_env,
    extract_version_for_target,
    is_jinja_file,
    is_jinja_yaml_file,
    normalize_version,
    render_jinja_template,
    resolve_versioned_path,
)

_KNOWN_PREFIXES = ("prompt:", "file:", "yaml:")
_SCALAR_TYPES = (str, int, float, bool)


def _open_text_resource(resource: Union[Path, Traversable]) -> IO[str]:
    """Open filesystem paths and importlib resources as text streams."""
    if isinstance(resource, Path):
        return open(resource, "r", encoding="utf-8")
    return resource.open("r", encoding="utf-8")


def _resource_exists(resource: Union[Path, Traversable]) -> bool:
    """Check for filesystem paths and importlib resources."""
    if isinstance(resource, Path):
        return resource.exists()
    return resource.is_file()


def _is_prompt_reference(value: str) -> bool:
    """Return True if value starts with a supported prompt reference prefix."""
    return value.startswith(_KNOWN_PREFIXES)


def _is_jinja_reference(prompt_ref: str) -> bool:
    """Return True if a prompt reference defaults to Jinja2 template rendering."""
    if prompt_ref.startswith("file:"):
        return is_jinja_file(prompt_ref[5:])
    if prompt_ref.startswith("yaml:") and "#" in prompt_ref[5:]:
        file_part = prompt_ref[5:].split("#", 1)[0]
        return is_jinja_yaml_file(file_part)
    return False


class PromptManagerService:
    """
    Service for prompt template loading, resolution, versioning, and formatting.
    """

    def __init__(
        self, app_config_service: AppConfigService, logging_service: LoggingService
    ):
        """Initialize service with dependency injection."""
        self.config = app_config_service
        self.logger = logging_service.get_class_logger(self)

        global _prompt_manager
        _prompt_manager = self

        prompts_config = self.config.get_prompts_config()
        self.prompts_config = prompts_config
        self.prompts_dir = Path(
            prompts_config.get("directory", "agentmap_data/prompts")
        )
        self.registry_path = Path(
            prompts_config.get("registry_file", "agentmap_data/prompts/registry.yaml")
        )
        self.enable_cache = prompts_config.get("enable_cache", True)
        self.template_location = "agentmap.templates.system"
        self._cache: Dict[str, str] = {}
        self._jinja_env: Optional[SandboxedEnvironment] = None
        self._jinja_env_dir: Optional[Path] = None
        self._registry = self._load_registry()

        self.prompts_dir.mkdir(parents=True, exist_ok=True)

        self.logger.info("[PromptManagerService] Initialized")
        self.logger.debug(f"Prompts directory: {self.prompts_dir}")
        self.logger.debug(f"Registry path: {self.registry_path}")
        self.logger.debug(f"Cache enabled: {self.enable_cache}")

    def _get_jinja_env(self) -> SandboxedEnvironment:
        """Return a sandboxed Jinja2 environment synchronized with self.prompts_dir."""
        if self._jinja_env is None or self._jinja_env_dir != self.prompts_dir:
            self._jinja_env = create_jinja_env(self.prompts_dir)
            self._jinja_env_dir = self.prompts_dir
        return self._jinja_env

    def _load_registry(self) -> Dict[str, Any]:
        """Load prompt registry from configured path or system fallback."""
        if self.registry_path.exists():
            try:
                with open(self.registry_path, "r", encoding="utf-8") as f:
                    loaded = yaml.safe_load(f)
                    registry = loaded if isinstance(loaded, dict) else {}
                    self.logger.debug(
                        f"Loaded {len(registry)} prompts from registry at {self.registry_path}"
                    )
                    return registry
            except Exception as e:
                self.logger.error(
                    f"Error loading prompt registry from {self.registry_path}: {e}"
                )

        try:
            system_registry = self._find_resource("registry.yaml")
            if system_registry is not None and _resource_exists(system_registry):
                with _open_text_resource(system_registry) as f:
                    loaded = yaml.safe_load(f)
                    registry = loaded if isinstance(loaded, dict) else {}
                    self.logger.debug(
                        f"Loaded {len(registry)} prompts from system registry"
                    )
                    return registry
            self.logger.debug(
                "No system registry file found, continuing with empty registry"
            )
        except Exception as e:
            self.logger.debug(
                f"Could not load system registry (this is normal if not provided): {e}"
            )

        self.logger.debug("No prompt registry files found, using empty registry")
        return {}

    def _find_resource(self, resource_path: str) -> Optional[Union[Path, Traversable]]:
        """Find resource file in local directory (version-aware) or embedded resources."""
        resolved, _ = self._find_resource_with_version(resource_path, version=None)
        return resolved

    def _find_resource_with_version(
        self, resource_path: str, version: Optional[Union[int, str]] = None
    ) -> Tuple[Optional[Union[Path, Traversable]], Optional[int]]:
        """Resolve local or embedded resource, applying .v<N> rules on filesystem paths."""
        path = Path(resource_path)
        if path.is_absolute():
            resolved, ver = resolve_versioned_path(path, requested_version=version)
            if resolved is not None:
                return resolved, ver
            return None, None

        local_path = self.prompts_dir / path
        resolved, ver = resolve_versioned_path(local_path, requested_version=version)
        if resolved is not None:
            return resolved, ver

        embedded = self._try_get_resource(resource_path)
        if embedded is not None and version is not None:
            norm = normalize_version(version)
            raise PromptNotFoundError(
                f"Requested version v{norm} for embedded unversioned prompt "
                f"'{resource_path}'"
            )
        return embedded, None

    def _try_get_resource(
        self, resource_path: str
    ) -> Optional[Union[Path, Traversable]]:
        """Try to find embedded resource using importlib."""
        parts = resource_path.split("/")
        package = self.template_location
        if len(parts) > 1:
            package = f"{package}.{'.'.join(parts[:-1])}"
        resource_name = parts[-1]

        try:
            if sys.version_info >= (3, 9):
                try:
                    f = importlib.resources.files(package).joinpath(resource_name)
                    return f if f.is_file() else None
                except (ImportError, AttributeError, ValueError):
                    pass
            elif sys.version_info >= (3, 7):
                try:
                    with importlib.resources.path(package, resource_name) as p:
                        return p if p.exists() else None
                except (ImportError, FileNotFoundError):
                    pass

            spec = importlib.util.find_spec(package)
            if spec and spec.origin:
                full_path = Path(os.path.dirname(spec.origin)) / resource_name
                return full_path if full_path.exists() else None
        except Exception as e:
            self.logger.debug(f"Error locating package resource '{resource_path}': {e}")

        return None

    def _lookup_resource(
        self, file_path: str, version: Optional[Union[int, str]]
    ) -> Tuple[Optional[Union[Path, Traversable]], Optional[int]]:
        """Lookup a resource via _find_resource (default) or version-pinned resolver."""
        if version is None:
            path = self._find_resource(file_path)
            if path is None:
                return None, None
            ver = (
                extract_version_for_target(file_path, path.name)
                if isinstance(path, Path)
                else None
            )
            return path, ver
        return self._find_resource_with_version(file_path, version=version)

    def resolve_prompt(
        self, prompt_ref: str, *, version: Optional[Union[int, str]] = None
    ) -> str:
        """Resolve a prompt reference to its raw template text, failing loud on errors."""
        if not prompt_ref or not isinstance(prompt_ref, str):
            return prompt_ref

        if not _is_prompt_reference(prompt_ref):
            return prompt_ref

        cache_key = (
            prompt_ref
            if version is None
            else f"{prompt_ref}@v{normalize_version(version)}"
        )
        if self.enable_cache and cache_key in self._cache:
            self.logger.debug(f"Prompt cache hit: {cache_key}")
            return self._cache[cache_key]

        if prompt_ref.startswith("prompt:"):
            if version is not None:
                raise PromptFormatError(
                    f"Version pinning is not supported for registry reference '{prompt_ref}'"
                )
            result = self._resolve_registry_prompt(prompt_ref[7:])
        elif prompt_ref.startswith("file:"):
            result, _, _ = self._resolve_file_prompt(prompt_ref[5:], version=version)
        else:
            result, _, _ = self._resolve_yaml_prompt(prompt_ref[5:], version=version)

        if self.enable_cache:
            self._cache[cache_key] = result
        return result

    def _resolve_registry_prompt(self, prompt_name: str) -> str:
        """Resolve a scalar prompt from the registry by name."""
        if not prompt_name:
            raise PromptFormatError("Invalid prompt reference: empty prompt name")
        if prompt_name not in self._registry:
            self.logger.warning(f"Prompt '{prompt_name}' not found in registry")
            raise PromptNotFoundError(f"Prompt not found in registry: '{prompt_name}'")
        value = self._registry[prompt_name]
        if not isinstance(value, _SCALAR_TYPES):
            raise PromptFormatError(
                f"Invalid prompt type in registry for '{prompt_name}': "
                f"expected scalar, got {type(value).__name__}"
            )
        self.logger.debug(f"Found prompt '{prompt_name}' in registry")
        return str(value)

    def _resolve_file_prompt(
        self, file_path: str, version: Optional[Union[int, str]] = None
    ) -> Tuple[str, Union[Path, Traversable], Optional[int]]:
        """Resolve prompt text and metadata from a local or embedded file."""
        if not file_path:
            raise PromptFormatError("Invalid file prompt reference: empty file path")
        path, resolved_ver = self._lookup_resource(file_path, version)
        if path is None:
            self.logger.warning(f"Prompt file not found: {file_path}")
            raise PromptNotFoundError(f"Prompt file not found: '{file_path}'")
        try:
            with _open_text_resource(path) as f:
                raw = f.read()
        except (OSError, UnicodeDecodeError) as e:
            self.logger.error(f"Error reading prompt file '{path}': {e}")
            raise PromptFormatError(
                f"Error reading prompt file '{file_path}': {e}"
            ) from e
        content = raw if is_jinja_file(file_path) else raw.strip()
        self.logger.debug(f"Loaded prompt from file: {path} ({len(content)} chars)")
        return content, path, resolved_ver

    def _resolve_yaml_prompt(
        self, yaml_ref: str, version: Optional[Union[int, str]] = None
    ) -> Tuple[str, Union[Path, Traversable], Optional[int]]:
        """Resolve a scalar prompt from a YAML file using dot-delimited key path."""
        if "#" not in yaml_ref:
            self.logger.warning(
                f"Invalid YAML prompt reference (missing #key): {yaml_ref}"
            )
            raise PromptFormatError(
                f"Invalid YAML reference (missing #key): '{yaml_ref}'"
            )

        file_path, key_path = yaml_ref.split("#", 1)
        if not file_path or not key_path or any(not k for k in key_path.split(".")):
            raise PromptFormatError(f"Invalid YAML prompt reference: '{yaml_ref}'")

        path, resolved_ver = self._lookup_resource(file_path, version)
        if path is None:
            self.logger.warning(f"YAML prompt file not found: {yaml_ref}")
            raise PromptNotFoundError(f"YAML prompt file not found: '{file_path}'")

        try:
            with _open_text_resource(path) as f:
                data = yaml.safe_load(f)
        except (OSError, UnicodeDecodeError, yaml.YAMLError) as e:
            self.logger.error(f"Error reading YAML prompt file '{path}': {e}")
            raise PromptFormatError(
                f"Error reading YAML prompt file '{file_path}': {e}"
            ) from e

        value: Any = data
        for key in key_path.split("."):
            if isinstance(value, dict) and key in value:
                value = value[key]
            else:
                self.logger.warning(
                    f"Key '{key}' not found in YAML prompt path: {key_path}"
                )
                raise PromptNotFoundError(
                    f"Key not found in YAML '{file_path}': '{key_path}'"
                )

        if not isinstance(value, _SCALAR_TYPES):
            self.logger.warning(
                f"YAML prompt value is not a scalar type: {type(value)}"
            )
            raise PromptFormatError(
                f"Invalid prompt type in YAML '{file_path}#{key_path}': "
                f"expected scalar, got {type(value).__name__}"
            )

        result = str(value)
        self.logger.debug(
            f"Loaded prompt from YAML: {path}#{key_path} ({len(result)} chars)"
        )
        return result, path, resolved_ver

    def _resolve_template_format(
        self, prompt_ref: str, template_format: Optional[str]
    ) -> str:
        """Resolve effective template format ('jinja2' or 'format')."""
        if template_format is None:
            return "jinja2" if _is_jinja_reference(prompt_ref) else "format"
        if template_format not in ("jinja2", "format"):
            raise PromptFormatError(
                f"Unsupported template_format '{template_format}': expected 'jinja2' or 'format'"
            )
        return template_format

    def _relative_template_name(self, source_path: Optional[str]) -> Optional[str]:
        """Return POSIX path relative to prompts_dir if source_path resides inside it."""
        if not source_path:
            return None
        try:
            rel = Path(source_path).resolve().relative_to(self.prompts_dir.resolve())
            return rel.as_posix()
        except ValueError:
            return None

    def resolve_prompt_info(
        self,
        prompt_ref: str,
        *,
        version: Optional[Union[int, str]] = None,
        template_format: Optional[str] = None,
    ) -> PromptInfo:
        """Resolve prompt content, version metadata, dependencies, and transitive SHA-256 digest."""
        if not prompt_ref or not isinstance(prompt_ref, str):
            raise PromptFormatError("Prompt reference must be a non-empty string")

        eff_format = self._resolve_template_format(prompt_ref, template_format)
        source_path: Optional[str] = None
        resolved_ver: Optional[int] = None
        root_key = "<inline>"

        if prompt_ref.startswith("prompt:"):
            if version is not None:
                raise PromptFormatError(
                    f"Version pinning is not supported for registry reference '{prompt_ref}'"
                )
            content = self._resolve_registry_prompt(prompt_ref[7:])
            root_key = prompt_ref
        elif prompt_ref.startswith("file:"):
            content, path_obj, resolved_ver = self._resolve_file_prompt(
                prompt_ref[5:], version=version
            )
            source_path = str(path_obj)
            root_key = self._relative_template_name(source_path) or source_path
        elif prompt_ref.startswith("yaml:"):
            content, path_obj, resolved_ver = self._resolve_yaml_prompt(
                prompt_ref[5:], version=version
            )
            source_path = str(path_obj)
            key_part = prompt_ref[5:].split("#", 1)[1]
            rel_yaml = self._relative_template_name(source_path) or source_path
            root_key = f"{rel_yaml}#{key_part}"
        else:
            if version is not None:
                raise PromptFormatError(
                    "Version pinning is only supported for file: and yaml: references"
                )
            content = prompt_ref

        deps: Dict[str, str] = {}
        if eff_format == "jinja2":
            env = self._get_jinja_env()
            origin_name = (
                self._relative_template_name(source_path)
                if prompt_ref.startswith("file:")
                else None
            )
            deps = collect_template_dependencies(
                env, content, prompt_ref=prompt_ref, origin_name=origin_name
            )

        digest = compute_prompt_digest(root_key, content, deps)
        return PromptInfo(
            prompt_ref=prompt_ref,
            content=content,
            source_path=source_path,
            version=resolved_ver,
            digest=digest,
            template_format=eff_format,
            dependencies=tuple(sorted(deps)),
        )

    def get_prompt(
        self,
        prompt_ref: str,
        values: Optional[Dict[str, Any]] = None,
        *,
        version: Optional[Union[int, str]] = None,
        template_format: Optional[str] = None,
    ) -> PromptInfo:
        """Resolve a prompt with version/digest metadata and optionally render with values."""
        info = self.resolve_prompt_info(
            prompt_ref, version=version, template_format=template_format
        )
        if values is None:
            return info
        rendered = self._render_info(info, values)
        return PromptInfo(
            prompt_ref=info.prompt_ref,
            content=rendered,
            source_path=info.source_path,
            version=info.version,
            digest=info.digest,
            template_format=info.template_format,
            dependencies=info.dependencies,
        )

    def _render_info(self, info: PromptInfo, values: Dict[str, Any]) -> str:
        """Render resolved PromptInfo using sandboxed Jinja2 or legacy formatting."""
        if info.template_format == "jinja2":
            template_name = (
                self._relative_template_name(info.source_path)
                if info.prompt_ref.startswith("file:")
                else None
            )
            return render_jinja_template(
                self._get_jinja_env(),
                source=info.content,
                values=values,
                prompt_ref=info.prompt_ref,
                template_name=template_name,
            )
        return self._format_legacy_template(info.content, values)

    def _format_legacy_template(self, prompt_text: str, values: Dict[str, Any]) -> str:
        """Format non-Jinja2 templates using legacy {var} substitution."""
        try:
            from langchain_core.prompts import PromptTemplate

            prompt_template = PromptTemplate(
                template=prompt_text, input_variables=list(values.keys())
            )
            return prompt_template.format(**values)
        except Exception as e:
            self.logger.warning(
                f"Error using LangChain PromptTemplate: {e}, falling back to standard formatting"
            )
            try:
                return prompt_text.format(**values)
            except Exception as e2:
                self.logger.error(
                    f"Error formatting prompt with standard formatting: {e2}"
                )
                result = prompt_text
                for key, value in values.items():
                    result = result.replace("{" + key + "}", str(value))
                return result

    def get_registry(self) -> Dict[str, Any]:
        """Get copy of current prompt registry."""
        return self._registry.copy()

    def clear_cache(self) -> None:
        """Clear prompt resolution cache."""
        self._cache.clear()
        self.logger.debug("Cleared prompt cache")

    def format_prompt(
        self,
        prompt_ref_or_text: str,
        values: Dict[str, Any],
        *,
        version: Optional[Union[int, str]] = None,
        template_format: Optional[str] = None,
    ) -> str:
        """Resolve and format a prompt using sandboxed Jinja2 (.j2/*.j2.yaml) or legacy {var}."""
        is_reference = _is_prompt_reference(prompt_ref_or_text)
        eff_format = self._resolve_template_format(prompt_ref_or_text, template_format)

        if eff_format == "jinja2":
            if is_reference:
                info = self.resolve_prompt_info(
                    prompt_ref_or_text, version=version, template_format="jinja2"
                )
                return self._render_info(info, values)
            return render_jinja_template(
                self._get_jinja_env(),
                source=prompt_ref_or_text,
                values=values,
                prompt_ref="<inline>",
            )

        prompt_text = (
            self.resolve_prompt(prompt_ref_or_text, version=version)
            if is_reference
            else prompt_ref_or_text
        )
        return self._format_legacy_template(prompt_text, values)

    def get_service_info(self) -> Dict[str, Any]:
        """Get information about the prompt manager service for debugging."""
        return {
            "service": "PromptManagerService",
            "config_available": self.config is not None,
            "prompts_dir": str(self.prompts_dir),
            "registry_path": str(self.registry_path),
            "cache_enabled": self.enable_cache,
            "cache_size": len(self._cache),
            "registry_size": len(self._registry),
            "supported_prefixes": list(_KNOWN_PREFIXES),
        }


# Global singleton instance for backward compatibility
_prompt_manager: Optional[PromptManagerService] = None


def get_prompt_manager(
    config_path: Optional[Union[str, Path]] = None,
) -> PromptManagerService:
    """Get global PromptManagerService instance."""
    global _prompt_manager
    if _prompt_manager is None:
        try:
            from agentmap.runtime.runtime_manager import RuntimeManager

            if not RuntimeManager.is_initialized():
                normalized_config_path = (
                    str(config_path) if config_path is not None else None
                )
                RuntimeManager.initialize(config_file=normalized_config_path)
            _prompt_manager = RuntimeManager.get_container().prompt_manager_service()
        except Exception:
            if _prompt_manager is None:
                raise
    if _prompt_manager is None:
        raise RuntimeError("Prompt manager service was not initialized")
    return _prompt_manager


def resolve_prompt(prompt_ref: str) -> str:
    """Convenience function to resolve prompt reference."""
    if not prompt_ref or not isinstance(prompt_ref, str):
        return prompt_ref
    if _is_prompt_reference(prompt_ref):
        return get_prompt_manager().resolve_prompt(prompt_ref)
    return prompt_ref


def format_prompt(prompt_ref_or_text: str, values: Dict[str, Any]) -> str:
    """Convenience function to format prompt with values."""
    return get_prompt_manager().format_prompt(prompt_ref_or_text, values)


def get_formatted_prompt(
    primary_prompt: Optional[str],
    template_file: str,
    default_template: str,
    values: Dict[str, Any],
    logger: logging.Logger,
    context_name: str = "Agent",
) -> str:
    """
    Get formatted prompt using fallback options, raising PromptResolutionError if all fail.
    """
    prompt_manager = get_prompt_manager()
    logger.debug(f"[{context_name}] Getting formatted prompt")
    last_error: Optional[Exception] = None

    for prompt_option, desc in [
        (primary_prompt, "primary prompt"),
        (template_file, "file template"),
        (default_template, "default template"),
    ]:
        if not prompt_option:
            continue
        try:
            if _is_jinja_reference(prompt_option):
                logger.debug(f"[{context_name}] Using {desc} (jinja2)")
                return prompt_manager.format_prompt(prompt_option, values)
            resolved_text = resolve_prompt(prompt_option)
            logger.debug(f"[{context_name}] Using {desc}")
            return prompt_manager.format_prompt(resolved_text, values)
        except Exception as e:
            last_error = e
            logger.warning(f"[{context_name}] Failed to use {desc}: {str(e)}")

    message = f"[{context_name}] All prompt formatting methods failed"
    logger.error(message)
    if last_error is not None:
        raise PromptResolutionError(f"{message}: {last_error}") from last_error
    raise PromptResolutionError(message)
