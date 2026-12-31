"""Filesystem, path-traversal, embedded-resource, and YAML/file I/O helpers for prompts."""

import importlib.resources
import importlib.util
import logging
import os
from importlib.resources.abc import Traversable
from pathlib import Path
from typing import IO, Any, Callable, Dict, Optional, Tuple, Union

import yaml

from agentmap.exceptions.base_exceptions import PathTraversalError
from agentmap.exceptions.service_exceptions import (
    PromptFormatError,
    PromptNotFoundError,
)
from agentmap.services.prompt_template_utils import (
    is_jinja_file,
    normalize_version,
    resolve_versioned_path,
)

SCALAR_TYPES = (str, int, float, bool)


def open_text_resource(resource: Union[Path, Traversable]) -> IO[str]:
    """Open filesystem paths and importlib resources as UTF-8 text streams."""
    if isinstance(resource, Path):
        return open(resource, "r", encoding="utf-8")
    return resource.open("r", encoding="utf-8")


def resource_exists(resource: Union[Path, Traversable]) -> bool:
    """Check existence for filesystem paths and importlib resources."""
    return resource.exists() if isinstance(resource, Path) else resource.is_file()


def ensure_within_dir(root_dir: Path, candidate: Path, resource_path: str) -> Path:
    """Raise PathTraversalError if candidate resolves outside root_dir."""
    root_resolved = root_dir.resolve()
    resolved = candidate.resolve()
    if not resolved.is_relative_to(root_resolved):
        raise PathTraversalError(
            f"Path traversal not allowed for prompt resource: '{resource_path}'"
        )
    return resolved


def resolve_local_path(prompts_dir: Path, resource_path: str) -> Path:
    """Resolve a relative prompt resource path inside prompts_dir, blocking escapes."""
    return ensure_within_dir(prompts_dir, prompts_dir / resource_path, resource_path)


def try_get_embedded_resource(
    template_location: str, resource_path: str, logger: logging.Logger
) -> Optional[Union[Path, Traversable]]:
    """Locate an embedded package resource via importlib.resources or find_spec."""
    parts = resource_path.split("/")
    package = (
        f"{template_location}.{'.'.join(parts[:-1])}"
        if len(parts) > 1
        else template_location
    )
    resource_name = parts[-1]
    try:
        try:
            resource = importlib.resources.files(package).joinpath(resource_name)
            return resource if resource.is_file() else None
        except (ImportError, AttributeError, ValueError):
            pass
        spec = importlib.util.find_spec(package)
        if spec and spec.origin:
            full_path = Path(os.path.dirname(spec.origin)) / resource_name
            return full_path if full_path.exists() else None
    except Exception as exc:
        logger.debug(f"Error locating package resource '{resource_path}': {exc}")
    return None


def find_resource_with_version(
    prompts_dir: Path,
    resource_path: str,
    version: Optional[Union[int, str]],
    try_embedded: Callable[[str], Optional[Union[Path, Traversable]]],
) -> Tuple[Optional[Union[Path, Traversable]], Optional[int]]:
    """Resolve local or embedded resource with .v<N> rules and traversal checks."""
    path = Path(resource_path)
    if path.is_absolute():
        resolved, ver = resolve_versioned_path(path, requested_version=version)
        return (resolved, ver) if resolved is not None else (None, None)

    local_path = resolve_local_path(prompts_dir, resource_path)
    resolved, ver = resolve_versioned_path(local_path, requested_version=version)
    if resolved is not None:
        ensure_within_dir(prompts_dir, resolved, resource_path)
        return resolved, ver

    embedded = try_embedded(resource_path)
    if embedded is not None and version is not None:
        raise PromptNotFoundError(
            f"Requested version v{normalize_version(version)} for embedded "
            f"unversioned prompt '{resource_path}'"
        )
    return embedded, None


def read_prompt_file_text(path: Union[Path, Traversable], file_path: str) -> str:
    """Read a prompt file as UTF-8, preserving whitespace for .j2 files."""
    try:
        with open_text_resource(path) as f:
            raw = f.read()
    except (OSError, UnicodeDecodeError) as exc:
        raise PromptFormatError(
            f"Error reading prompt file '{file_path}': {exc}"
        ) from exc
    return raw if is_jinja_file(file_path) else raw.strip()


def coerce_scalar_prompt(value: Any, source_label: str) -> str:
    """Validate that a resolved prompt value is a scalar and return its string form."""
    if not isinstance(value, SCALAR_TYPES):
        raise PromptFormatError(
            f"Invalid prompt type in {source_label}: "
            f"expected scalar, got {type(value).__name__}"
        )
    return str(value)


def resolve_yaml_key_path(
    data: Any, file_path: str, key_path: str, logger: logging.Logger
) -> Any:
    """Traverse a dot-delimited key path within parsed YAML data."""
    value: Any = data
    for key in key_path.split("."):
        if isinstance(value, dict) and key in value:
            value = value[key]
        else:
            logger.warning(f"Key '{key}' not found in YAML prompt path: {key_path}")
            raise PromptNotFoundError(
                f"Key not found in YAML '{file_path}': '{key_path}'"
            )
    return value


def read_yaml_prompt_value(
    path: Union[Path, Traversable],
    file_path: str,
    key_path: str,
    logger: logging.Logger,
) -> str:
    """Load a YAML file and return the validated scalar value at key_path."""
    try:
        with open_text_resource(path) as f:
            data = yaml.safe_load(f)
    except (OSError, UnicodeDecodeError, yaml.YAMLError) as exc:
        raise PromptFormatError(
            f"Error reading YAML prompt file '{file_path}': {exc}"
        ) from exc
    value = resolve_yaml_key_path(data, file_path, key_path, logger)
    return coerce_scalar_prompt(value, f"YAML '{file_path}#{key_path}'")


def load_registry_data(
    registry_path: Path,
    find_resource: Callable[[str], Optional[Union[Path, Traversable]]],
    logger: logging.Logger,
) -> Dict[str, Any]:
    """Load prompt registry from configured path or embedded system fallback."""
    if registry_path.exists():
        try:
            with open(registry_path, "r", encoding="utf-8") as f:
                loaded = yaml.safe_load(f)
                return loaded if isinstance(loaded, dict) else {}
        except Exception as exc:
            logger.error(f"Error loading prompt registry from {registry_path}: {exc}")
    try:
        system_registry = find_resource("registry.yaml")
        if system_registry is not None and resource_exists(system_registry):
            with open_text_resource(system_registry) as f:
                loaded = yaml.safe_load(f)
                return loaded if isinstance(loaded, dict) else {}
    except Exception as exc:
        logger.debug(
            f"Could not load system registry (this is normal if not provided): {exc}"
        )
    return {}
