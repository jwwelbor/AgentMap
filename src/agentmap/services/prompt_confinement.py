"""Path confinement, no-follow file opens, and sandboxed Jinja2 loader helpers."""

import errno
import os
import stat
from importlib.resources.abc import Traversable
from pathlib import Path
from typing import IO, Callable, Dict, Optional, Tuple, Union

from jinja2 import (
    BaseLoader,
    DictLoader,
    Environment,
    FileSystemLoader,
    StrictUndefined,
    TemplateError,
    TemplateNotFound,
)
from jinja2.loaders import split_template_path
from jinja2.sandbox import SandboxedEnvironment

from agentmap.exceptions.base_exceptions import PathTraversalError
from agentmap.exceptions.service_exceptions import (
    PromptFormatError,
    PromptNotFoundError,
)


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


def _check_symlink_loop(candidate: Path, resource_path: str) -> None:
    """Detect symlink loops on Python 3.14+ where non-strict resolve() no longer raises."""
    try:
        candidate.resolve(strict=True)
    except RuntimeError as exc:
        raise PromptFormatError(
            f"Symlink loop resolving prompt resource: '{resource_path}'"
        ) from exc
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise PromptFormatError(
                f"Symlink loop resolving prompt resource: '{resource_path}'"
            ) from exc


def ensure_within_dir(root_dir: Path, candidate: Path, resource_path: str) -> Path:
    """Raise PathTraversalError if candidate resolves outside root_dir.

    Raises PromptFormatError on NUL bytes or symlink loops (RuntimeError / ELOOP).
    """
    if "\x00" in resource_path:
        raise PromptFormatError(
            f"Invalid prompt path containing NUL byte: '{resource_path!r}'"
        )
    try:
        root_resolved = root_dir.resolve()
        resolved = candidate.resolve()
    except RuntimeError as exc:
        raise PromptFormatError(
            f"Symlink loop resolving prompt resource: '{resource_path}'"
        ) from exc
    _check_symlink_loop(candidate, resource_path)
    if not resolved.is_relative_to(root_resolved):
        raise PathTraversalError(
            f"Path traversal not allowed for prompt resource: '{resource_path}'"
        )
    return resolved


def resolve_local_path(prompts_dir: Path, resource_path: str) -> Path:
    """Resolve a relative prompt resource path inside prompts_dir, blocking escapes."""
    return ensure_within_dir(prompts_dir, prompts_dir / resource_path, resource_path)


def _verify_fd_within_dir(fd: int, root_dir: Path, resource_path: str) -> None:
    """Ensure an open file descriptor refers to a regular file inside root_dir.

    Post-open path verification relies on ``/proc/self/fd`` (available on Linux);
    on platforms without procfs, only the pre-open resolve and ``S_ISREG`` check run.
    """
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        raise PathTraversalError(
            f"Prompt resource is not a regular file: '{resource_path}'"
        )
    proc_fd = Path(f"/proc/self/fd/{fd}")
    if proc_fd.exists() and not proc_fd.resolve().is_relative_to(root_dir):
        raise PathTraversalError(
            f"Path traversal not allowed for prompt resource: '{resource_path}'"
        )


def open_confined_text(
    resolved: Path, root_dir: Path, resource_path: str, encoding: str = "utf-8"
) -> IO[str]:
    """Open a resolved regular file without following post-resolve symlink swaps."""
    nofollow = getattr(os, "O_NOFOLLOW", None)
    if nofollow is None:
        stream = open(resolved, "r", encoding=encoding)
        try:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                raise PathTraversalError(
                    f"Prompt resource is not a regular file: '{resource_path}'"
                )
        except BaseException:
            stream.close()
            raise
        return stream
    flags = os.O_RDONLY | nofollow | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(resolved, flags)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise PathTraversalError(
                f"Symlink swap blocked for prompt resource: '{resource_path}'"
            ) from exc
        raise
    try:
        _verify_fd_within_dir(fd, root_dir, resource_path)
    except BaseException:
        os.close(fd)
        raise
    return os.fdopen(fd, "r", encoding=encoding)


def open_prompt_stream(
    resource: Union[Path, Traversable],
    file_path: str,
    confinement_root: Optional[Path] = None,
) -> IO[str]:
    """Open a prompt resource as UTF-8, enforcing confinement when root is supplied."""
    if isinstance(resource, Path):
        if confinement_root is not None:
            return open_confined_text(
                resource, confinement_root.resolve(), file_path, "utf-8"
            )
        return open(resource, "r", encoding="utf-8")
    return resource.open("r", encoding="utf-8")


class ConfinedFileSystemLoader(FileSystemLoader):
    """FileSystemLoader confined to its root directory against symlink escapes."""

    def _resolve_confined_path(self, template: str) -> Tuple[Path, Path]:
        if "\x00" in template:
            raise TemplateNotFound(template)
        if template.startswith("/") or ".." in template.replace("\\", "/").split("/"):
            raise PathTraversalError(
                f"Path traversal not allowed for prompt resource: '{template}'"
            )
        pieces = split_template_path(template)
        if not pieces:
            raise TemplateNotFound(template)
        for base in self.searchpath:
            root_dir = Path(base).resolve()
            candidate = root_dir.joinpath(*pieces)
            resolved = ensure_within_dir(root_dir, candidate, template)
            if resolved.is_file():
                return resolved, root_dir
        raise TemplateNotFound(template)

    def _read_confined(self, template: str) -> Tuple[Path, Path, str]:
        resolved, root_dir = self._resolve_confined_path(template)
        with open_confined_text(resolved, root_dir, template, self.encoding) as f:
            return resolved, root_dir, f.read()

    def load_confined_partial(self, template: str) -> Tuple[str, str]:
        """Resolve, verify confinement, and read a partial in a single path resolution."""
        resolved, root_dir, contents = self._read_confined(template)
        return resolved.relative_to(root_dir).as_posix(), contents

    def get_source(
        self, environment: Environment, template: str
    ) -> Tuple[str, str, Callable[[], bool]]:
        """Load source strictly from within searchpath using no-follow file opens."""
        resolved, _, contents = self._read_confined(template)
        return contents, str(resolved), lambda: False


def _fallback_canonical_key(
    env: SandboxedEnvironment, ref_name: str, filename: Optional[str]
) -> str:
    """Derive canonical relative key from loader filename when resolver is absent."""
    searchpath = getattr(env.loader, "searchpath", None)
    if not filename or not searchpath:
        return ref_name
    try:
        return (
            Path(filename)
            .resolve()
            .relative_to(Path(searchpath[0]).resolve())
            .as_posix()
        )
    except ValueError:
        return ref_name


def load_template_partial(
    env: SandboxedEnvironment, ref_name: str, current_name: str
) -> Tuple[str, str]:
    """Load a Jinja2 partial via single-stat confined loader or generic loader fallback."""
    if env.loader is None:
        raise PromptFormatError(f"Jinja2 loader unavailable for '{current_name}'")
    single_loader = getattr(env.loader, "load_confined_partial", None)
    try:
        if single_loader is not None:
            key, source = single_loader(ref_name)
            return str(key), str(source)
        dep_source, filename, _ = env.loader.get_source(env, ref_name)
        return _fallback_canonical_key(env, ref_name, filename), dep_source
    except PathTraversalError:
        raise
    except TemplateNotFound as exc:
        raise PromptNotFoundError(
            f"Referenced Jinja2 template '{ref_name}' not found (from '{current_name}')"
        ) from exc
    except (TemplateError, OSError, UnicodeDecodeError) as exc:
        raise PromptFormatError(
            f"Error loading Jinja2 template '{ref_name}': {exc}"
        ) from exc


def create_jinja_env(prompts_dir: Path) -> SandboxedEnvironment:
    """Create the sandboxed Jinja2 environment rooted at prompts_dir."""
    return build_sandbox_env(ConfinedFileSystemLoader(str(prompts_dir)))
