"""
Template rendering, versioning, and transitive digest helpers for PromptManagerService.
"""

import hashlib
import re
from collections import deque
from pathlib import Path
from typing import Any, Dict, Optional, Set, Tuple, Union

from jinja2 import (
    FileSystemLoader,
    StrictUndefined,
    TemplateError,
    TemplateNotFound,
    UndefinedError,
    meta,
)
from jinja2.sandbox import SandboxedEnvironment, SecurityError

from agentmap.exceptions.service_exceptions import (
    PromptFormatError,
    PromptNotFoundError,
    PromptVersionError,
)

_EXPLICIT_VERSION_RE = re.compile(r"^(?P<base>.+)\.v(?P<ver>\d+)$")
_VERSION_STRING_RE = re.compile(r"^v?(\d+)$")
_JINJA_YAML_SUFFIXES = (".j2.yaml", ".j2.yml")


def is_jinja_file(path_str: str) -> bool:
    """Return True if the file path targets a Jinja2 (.j2) template."""
    return path_str.lower().endswith(".j2")


def is_jinja_yaml_file(path_str: str) -> bool:
    """Return True if the file path targets a Jinja2 YAML prompt catalog."""
    return path_str.lower().endswith(_JINJA_YAML_SUFFIXES)


def normalize_version(version: Union[int, str]) -> int:
    """Validate and normalize a version selector to a non-negative integer."""
    if isinstance(version, bool):
        raise PromptVersionError(
            f"Invalid prompt version '{version}': must be int >= 0"
        )
    if isinstance(version, int):
        if version < 0:
            raise PromptVersionError(
                f"Invalid prompt version '{version}': must be >= 0"
            )
        return version
    if isinstance(version, str):
        match = _VERSION_STRING_RE.match(version.strip())
        if match:
            return int(match.group(1))
    raise PromptVersionError(
        f"Invalid prompt version '{version}': expected non-negative int or 'v<N>'"
    )


def split_template_filename(filename: str) -> Tuple[str, str]:
    """Split a template filename into (stem, extension), preserving compound suffixes."""
    suffixes = Path(filename).suffixes
    if len(suffixes) >= 2:
        last_two = "".join(s.lower() for s in suffixes[-2:])
        if suffixes[-1].lower() == ".j2" or last_two in _JINJA_YAML_SUFFIXES:
            ext = "".join(suffixes[-2:])
            return filename[: len(filename) - len(ext)], ext
    if suffixes:
        ext = suffixes[-1]
        return filename[: len(filename) - len(ext)], ext
    return filename, ""


def extract_version_for_target(
    requested_path: str, resolved_name: str
) -> Optional[int]:
    """Infer integer .v<N> version if resolved_name is a versioned sibling of requested_path."""
    req_stem, req_ext = split_template_filename(Path(requested_path).name)
    explicit = _EXPLICIT_VERSION_RE.match(req_stem)
    if explicit:
        return int(explicit.group("ver"))
    pattern = re.compile(rf"^{re.escape(req_stem)}\.v(\d+){re.escape(req_ext)}$")
    match = pattern.match(resolved_name)
    return int(match.group(1)) if match else None


def resolve_versioned_path(
    target: Path, requested_version: Optional[Union[int, str]] = None
) -> Tuple[Optional[Path], Optional[int]]:
    """Resolve an exact or .v<N>-versioned prompt file with fail-loud ambiguity checks."""
    normalized = (
        normalize_version(requested_version) if requested_version is not None else None
    )
    stem, ext = split_template_filename(target.name)

    explicit = _EXPLICIT_VERSION_RE.match(stem)
    if explicit:
        explicit_ver = int(explicit.group("ver"))
        if normalized is not None and normalized != explicit_ver:
            raise PromptVersionError(
                f"Requested version v{normalized} conflicts with explicit "
                f"versioned prompt '{target.name}' (v{explicit_ver})"
            )
        return (target, explicit_ver) if target.is_file() else (None, None)

    has_unversioned = target.is_file()
    versioned = _scan_versioned_siblings(target.parent, stem, ext, target.name)

    if has_unversioned and versioned:
        found = ", ".join(p.name for _, p in sorted(versioned.items()))
        raise PromptVersionError(
            f"Ambiguous prompt '{target.name}': unversioned file coexists with "
            f"versioned files ({found})"
        )

    if versioned:
        if normalized is None:
            newest = max(versioned)
            return versioned[newest], newest
        if normalized in versioned:
            return versioned[normalized], normalized
        available = ", ".join(f"v{v}" for v in sorted(versioned))
        raise PromptNotFoundError(
            f"Prompt version v{normalized} not found for '{target.name}'. "
            f"Available versions: {available}"
        )

    if has_unversioned:
        if normalized is not None:
            raise PromptNotFoundError(
                f"Requested version v{normalized} for unversioned prompt '{target.name}'"
            )
        return target, None

    return None, None


def _scan_versioned_siblings(
    directory: Path, stem: str, ext: str, display_name: str
) -> Dict[int, Path]:
    """Scan directory for <stem>.v<N><ext> files and fail on duplicate integer versions."""
    versioned: Dict[int, Path] = {}
    if not directory.is_dir():
        return versioned

    pattern = re.compile(rf"^{re.escape(stem)}\.v(\d+){re.escape(ext)}$")
    for entry in sorted(directory.iterdir(), key=lambda p: p.name):
        if not entry.is_file():
            continue
        match = pattern.match(entry.name)
        if not match:
            continue
        ver = int(match.group(1))
        if ver in versioned:
            raise PromptVersionError(
                f"Duplicate prompt version v{ver} for '{display_name}': "
                f"'{versioned[ver].name}' and '{entry.name}'"
            )
        versioned[ver] = entry
    return versioned


def create_jinja_env(prompts_dir: Path) -> SandboxedEnvironment:
    """Create the sandboxed Jinja2 environment rooted at prompts_dir."""
    return SandboxedEnvironment(
        undefined=StrictUndefined,
        trim_blocks=True,
        lstrip_blocks=True,
        loader=FileSystemLoader(str(prompts_dir)),
        autoescape=False,
    )


def collect_template_dependencies(
    env: SandboxedEnvironment,
    source: str,
    *,
    prompt_ref: str,
    origin_name: Optional[str] = None,
) -> Dict[str, str]:
    """Collect transitively referenced Jinja2 partial sources (cycles safe)."""
    if env.loader is None:
        raise PromptFormatError(f"Jinja2 loader unavailable for '{prompt_ref}'")

    visited: Set[str] = {origin_name.replace("\\", "/")} if origin_name else set()
    deps: Dict[str, str] = {}
    queue: deque[Tuple[str, str]] = deque([(prompt_ref, source)])

    while queue:
        current_name, current_source = queue.popleft()
        try:
            ast = env.parse(current_source)
        except TemplateError as exc:
            raise PromptFormatError(
                f"Syntax error in Jinja2 template '{current_name}': {exc}"
            ) from exc

        for ref_name in meta.find_referenced_templates(ast):
            if ref_name is None:
                continue
            dep_key = ref_name.replace("\\", "/")
            if dep_key in visited:
                continue
            visited.add(dep_key)
            try:
                dep_source, _, _ = env.loader.get_source(env, ref_name)
            except TemplateNotFound as exc:
                raise PromptNotFoundError(
                    f"Referenced Jinja2 template '{ref_name}' not found "
                    f"(from '{current_name}')"
                ) from exc
            except TemplateError as exc:
                raise PromptFormatError(
                    f"Error loading Jinja2 template '{ref_name}': {exc}"
                ) from exc
            deps[dep_key] = dep_source
            queue.append((dep_key, dep_source))

    return deps


def compute_prompt_digest(
    root_key: str, root_content: str, deps: Dict[str, str]
) -> str:
    """Compute a deterministic length-prefixed SHA-256 digest across root and partials."""
    hasher = hashlib.sha256()
    entries = [(root_key, root_content)] + sorted(deps.items(), key=lambda kv: kv[0])
    for entry_name, entry_content in entries:
        name_bytes = entry_name.encode("utf-8")
        content_bytes = entry_content.encode("utf-8")
        header = f"{len(name_bytes)}:{entry_name}\n{len(content_bytes)}:".encode(
            "utf-8"
        )
        hasher.update(header)
        hasher.update(content_bytes)
        hasher.update(b"\n")
    return hasher.hexdigest()


def render_jinja_template(
    env: SandboxedEnvironment,
    *,
    source: str,
    values: Dict[str, Any],
    prompt_ref: str,
    template_name: Optional[str] = None,
) -> str:
    """Render a Jinja2 template in the sandboxed environment with fail-loud errors."""
    try:
        template = (
            env.get_template(template_name)
            if template_name is not None
            else env.from_string(source)
        )
        return template.render(**values)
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
    except TemplateError as exc:
        raise PromptFormatError(
            f"Error rendering Jinja2 template '{prompt_ref}': {exc}"
        ) from exc
