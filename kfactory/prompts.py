from __future__ import annotations

import re
from pathlib import Path


PLACEHOLDER_RE = re.compile(r"{{([A-Z0-9_]+)}}")


class PromptRenderError(RuntimeError):
    pass


class PromptStore:
    def __init__(self, prompts_dir: Path):
        self.prompts_dir = prompts_dir

    def exists(self, name: str) -> bool:
        return (self.prompts_dir / name).exists()

    def load(self, name: str) -> str:
        path = self.prompts_dir / name
        if not path.exists():
            raise PromptRenderError(f"Prompt template not found: {path}")
        return path.read_text()

    def render(self, name: str, values: dict[str, str]) -> str:
        text = self.load(name)
        for key, value in values.items():
            text = text.replace(f"{{{{{key}}}}}", value)
        missing = sorted(set(PLACEHOLDER_RE.findall(text)))
        if missing:
            raise PromptRenderError(
                f"Missing placeholders for {name}: {', '.join(missing)}"
            )
        return text

    def render_optional(self, name: str, values: dict[str, str]) -> str:
        if not self.exists(name):
            return ""
        return self.render(name, values)

    def render_for_backend(
        self, name: str, values: dict[str, str], backend: str | None = None
    ) -> str:
        """Render *name*, trying ``{backend}_{name}`` first when *backend* is given."""
        if backend:
            prefixed = f"{backend}_{name}"
            if self.exists(prefixed):
                return self.render(prefixed, values)
        return self.render(name, values)

    def render_optional_for_backend(
        self, name: str, values: dict[str, str], backend: str | None = None
    ) -> str:
        """Like :meth:`render_for_backend` but returns ``""`` when no file exists."""
        if backend:
            prefixed = f"{backend}_{name}"
            if self.exists(prefixed):
                return self.render(prefixed, values)
        return self.render_optional(name, values)
