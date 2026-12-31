"""Data-only models for prompt resolution metadata."""

from dataclasses import dataclass
from typing import Optional, Tuple


@dataclass(frozen=True)
class PromptInfo:
    """Resolved prompt content together with versioning and digest metadata."""

    prompt_ref: str
    content: str
    source_path: Optional[str] = None
    version: Optional[int] = None
    digest: str = ""
    template_format: str = "format"
    dependencies: Tuple[str, ...] = ()
