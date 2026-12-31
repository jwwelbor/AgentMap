"""Reference parsing, snapshot assembly, and formatting helpers for PromptManagerService."""

import hashlib
import logging
from dataclasses import dataclass
from importlib.resources.abc import Traversable
from pathlib import Path
from typing import Any, Callable, Dict, Literal, Optional, Tuple, Union

from jinja2 import (
    BaseLoader,
    DictLoader,
    StrictUndefined,
    TemplateError,
    TemplateNotFound,
    TemplateRuntimeError,
    UndefinedError,
)
from jinja2.sandbox import SandboxedEnvironment, SecurityError

from agentmap.exceptions.service_exceptions import (
    PromptFormatError,
    PromptNotFoundError,
    PromptResolutionError,
)
from agentmap.models.prompt_models import PromptInfo
from agentmap.services.prompt_template_utils import (
    is_jinja_file,
    is_jinja_yaml_file,
)
from agentmap.services.protocols.service_protocols import PromptManagerServiceProtocol

ResourceObj = Union[Path, Traversable]
VersionArg = Optional[Union[int, str]]
CollectDepsFn = Callable[
    [SandboxedEnvironment, str], Tuple[Dict[str, str], Dict[str, str]]
]

_ROOT_TEMPLATE_KEY = "\x00__root__"


def build_sandbox_env(loader: BaseLoader) -> SandboxedEnvironment:
    """Create a sandboxed Jinja2 environment with strict undefined handling."""
    return SandboxedEnvironment(
        undefined=StrictUndefined,
        trim_blocks=True,
        lstrip_blocks=True,
        loader=loader,
        autoescape=False,
    )


def create_snapshot_jinja_env(sources: Dict[str, str]) -> SandboxedEnvironment:
    """Create a sandboxed Jinja2 environment backed strictly by an in-memory snapshot."""
    return build_sandbox_env(DictLoader(sources))


def compute_prompt_digest(
    root_key: str, root_content: str, deps: Dict[str, str]
) -> str:
    """Compute a deterministic length-prefixed SHA-256 digest across root and partials."""
    hasher = hashlib.sha256()
    entries = [(root_key, root_content)] + sorted(deps.items())
    for entry_name, entry_content in entries:
        name_bytes = entry_name.encode("utf-8")
        content_bytes = entry_content.encode("utf-8")
        hasher.update(str(len(name_bytes)).encode("ascii"))
        hasher.update(b":")
        hasher.update(name_bytes)
        hasher.update(b"\n")
        hasher.update(str(len(content_bytes)).encode("ascii"))
        hasher.update(b":")
        hasher.update(content_bytes)
        hasher.update(b"\n")
    return hasher.hexdigest()


def render_jinja_template(
    *,
    source: str,
    deps: Dict[str, str],
    values: Dict[str, Any],
    prompt_ref: str,
) -> str:
    """Render a Jinja2 template from an exact in-memory snapshot with fail-loud errors."""
    snapshot = dict(deps)
    snapshot[_ROOT_TEMPLATE_KEY] = source
    env = create_snapshot_jinja_env(snapshot)
    try:
        return env.get_template(_ROOT_TEMPLATE_KEY).render(**values)
    except TemplateNotFound as exc:
        raise PromptNotFoundError(
            f"Template not found while rendering '{prompt_ref}': {exc}"
        ) from exc
    except SecurityError as exc:
        raise PromptFormatError(
            f"Sandbox security violation rendering '{prompt_ref}': {exc}"
        ) from exc
    except UndefinedError as exc:
        raise PromptFormatError(
            f"Undefined variable rendering '{prompt_ref}': {exc}"
        ) from exc
    except (
        ArithmeticError,
        TypeError,
        RecursionError,
        TemplateRuntimeError,
        TemplateError,
    ) as exc:
        raise PromptFormatError(
            f"Error rendering Jinja2 template '{prompt_ref}': {exc}"
        ) from exc
    except (OSError, UnicodeDecodeError) as exc:
        raise PromptFormatError(
            f"Error reading Jinja2 template '{prompt_ref}': {exc}"
        ) from exc


KNOWN_PREFIXES = ("prompt:", "file:", "yaml:")
PromptKind = Literal["prompt", "file", "yaml", "inline"]


@dataclass(frozen=True)
class ParsedPromptRef:
    """Structured representation of a prompt reference string."""

    kind: PromptKind
    raw_ref: str
    path: str
    key_path: Optional[str] = None
    default_format: str = "format"


def is_prompt_reference(value: str) -> bool:
    """Return True if value starts with a supported prompt reference prefix."""
    return value.startswith(KNOWN_PREFIXES)


def _split_yaml_body(yaml_ref: str) -> Tuple[str, str]:
    """Validate and split a '<file_path>#<key.path>' YAML prompt reference once."""
    if "#" not in yaml_ref:
        raise PromptFormatError(f"Invalid YAML reference (missing #key): '{yaml_ref}'")
    file_path, key_path = yaml_ref.split("#", 1)
    if not file_path or not key_path or any(not k for k in key_path.split(".")):
        raise PromptFormatError(f"Invalid YAML prompt reference: '{yaml_ref}'")
    return file_path, key_path


def parse_prompt_ref(prompt_ref: str) -> ParsedPromptRef:
    """Parse and validate a prompt reference once into kind, path, key_path, and format."""
    if prompt_ref.startswith("prompt:"):
        return ParsedPromptRef(kind="prompt", raw_ref=prompt_ref, path=prompt_ref[7:])
    if prompt_ref.startswith("file:"):
        file_part = prompt_ref[5:]
        fmt = "jinja2" if is_jinja_file(file_part) else "format"
        return ParsedPromptRef("file", prompt_ref, file_part, default_format=fmt)
    if prompt_ref.startswith("yaml:"):
        file_part, key_part = _split_yaml_body(prompt_ref[5:])
        fmt = "jinja2" if is_jinja_yaml_file(file_part) else "format"
        return ParsedPromptRef("yaml", prompt_ref, file_part, key_part, fmt)
    return ParsedPromptRef(kind="inline", raw_ref=prompt_ref, path=prompt_ref)


def is_jinja_reference(prompt_ref: str) -> bool:
    """Return True if a prompt reference defaults to Jinja2 template rendering."""
    return parse_prompt_ref(prompt_ref).default_format == "jinja2"


def resolve_template_format(
    parsed: ParsedPromptRef, template_format: Optional[str]
) -> str:
    """Resolve effective template format ('jinja2' or 'format')."""
    if template_format is None:
        return parsed.default_format
    if template_format not in ("jinja2", "format"):
        raise PromptFormatError(
            f"Unsupported template_format '{template_format}': expected 'jinja2' or 'format'"
        )
    return template_format


def relative_template_name(
    prompts_dir: Path, source_path: Optional[str]
) -> Optional[str]:
    """Return POSIX path relative to prompts_dir if source_path resides inside it."""
    if not source_path:
        return None
    try:
        return Path(source_path).resolve().relative_to(prompts_dir.resolve()).as_posix()
    except ValueError:
        return None


def reject_version_pin(version: VersionArg, target_desc: str) -> None:
    """Raise PromptFormatError if a version pin was supplied for an unversionable target."""
    if version is not None:
        raise PromptFormatError(f"Version pinning is not supported for {target_desc}")


def resolve_raw_prompt_source(
    parsed: ParsedPromptRef,
    version: VersionArg,
    prompts_dir: Path,
    resolve_registry: Callable[[str], str],
    resolve_file: Callable[[str, VersionArg], Tuple[str, ResourceObj, Optional[int]]],
    resolve_yaml: Callable[
        [str, str, VersionArg], Tuple[str, ResourceObj, Optional[int]]
    ],
) -> Tuple[str, Optional[str], Optional[int], str]:
    """Resolve raw content, source_path, version, and root_key for a parsed reference."""
    if parsed.kind == "prompt":
        reject_version_pin(version, f"registry reference '{parsed.raw_ref}'")
        return resolve_registry(parsed.path), None, None, parsed.raw_ref
    if parsed.kind == "file":
        content, path_obj, ver = resolve_file(parsed.path, version)
        src = str(path_obj)
        return content, src, ver, relative_template_name(prompts_dir, src) or src
    if parsed.kind == "yaml":
        key_path = parsed.key_path or ""
        content, path_obj, ver = resolve_yaml(parsed.path, key_path, version)
        src = str(path_obj)
        rel = relative_template_name(prompts_dir, src) or src
        return content, src, ver, f"{rel}#{key_path}"
    reject_version_pin(version, "inline prompt text")
    return parsed.raw_ref, None, None, "<inline>"


def build_prompt_snapshot(
    *,
    prompt_ref: str,
    parsed: ParsedPromptRef,
    eff_format: str,
    content: str,
    src: Optional[str],
    ver: Optional[int],
    root_key: str,
    prompts_dir: Path,
    get_jinja_env: Callable[[], SandboxedEnvironment],
    collect_deps: Callable[..., Tuple[Dict[str, str], Dict[str, str]]],
) -> Tuple[PromptInfo, Dict[str, str]]:
    """Build PromptInfo with transitive SHA-256 digest and exact loader source map."""
    canonical_deps: Dict[str, str] = {}
    loader_sources: Dict[str, str] = {}
    if eff_format == "jinja2":
        origin = (
            relative_template_name(prompts_dir, src) if parsed.kind == "file" else None
        )
        canonical_deps, loader_sources = collect_deps(
            get_jinja_env(), content, prompt_ref=prompt_ref, origin_name=origin
        )
    digest = compute_prompt_digest(root_key, content, canonical_deps)
    info = PromptInfo(
        prompt_ref,
        content,
        src,
        ver,
        digest,
        eff_format,
        tuple(sorted(canonical_deps)),
    )
    return info, loader_sources


def format_legacy_template(
    prompt_text: str, values: Dict[str, Any], logger: logging.Logger
) -> str:
    """Format non-Jinja2 templates using legacy {var} substitution."""
    try:
        from langchain_core.prompts import PromptTemplate

        return PromptTemplate(
            template=prompt_text, input_variables=list(values.keys())
        ).format(**values)
    except (ImportError, KeyError, ValueError, IndexError) as exc:
        logger.warning(
            f"Error using LangChain PromptTemplate: {exc}, falling back to standard formatting"
        )
        try:
            return prompt_text.format(**values)
        except (KeyError, ValueError, IndexError) as exc2:
            logger.error(f"Error formatting prompt with standard formatting: {exc2}")
            result = prompt_text
            for key, value in values.items():
                result = result.replace("{" + key + "}", str(value))
            return result


def render_with_snapshot(
    info: PromptInfo,
    loader_sources: Dict[str, str],
    values: Dict[str, Any],
    logger: logging.Logger,
) -> str:
    """Render PromptInfo from its exact snapshot (Jinja2) or legacy {var} formatting."""
    if info.template_format == "jinja2":
        return render_jinja_template(
            source=info.content,
            deps=loader_sources,
            values=values,
            prompt_ref=info.prompt_ref,
        )
    return format_legacy_template(info.content, values, logger)


def render_inline_jinja(
    jinja_env: SandboxedEnvironment,
    text: str,
    values: Dict[str, Any],
    collect_deps: Callable[..., Tuple[Dict[str, str], Dict[str, str]]],
) -> str:
    """Collect dependencies and render an inline Jinja2 prompt snapshot."""
    _, loader_sources = collect_deps(jinja_env, text, prompt_ref="<inline>")
    return render_jinja_template(
        source=text,
        deps=loader_sources,
        values=values,
        prompt_ref="<inline>",
    )


def execute_formatted_prompt_fallback(
    prompt_manager: PromptManagerServiceProtocol,
    primary_prompt: Optional[str],
    template_file: str,
    default_template: str,
    values: Dict[str, Any],
    logger: logging.Logger,
    context_name: str,
) -> str:
    """Try fallback prompt options via prompt_manager, failing loud if all fail."""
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
            logger.debug(f"[{context_name}] Using {desc}")
            return str(prompt_manager.format_prompt(prompt_option, values))
        except (PromptResolutionError, KeyError, ValueError) as exc:
            last_error = exc
            logger.warning(f"[{context_name}] Failed to use {desc}: {exc}")
    message = f"[{context_name}] All prompt formatting methods failed"
    logger.error(message)
    if last_error is not None:
        raise PromptResolutionError(f"{message}: {last_error}") from last_error
    raise PromptResolutionError(message)
