"""Load runtime prompts from the vault (Prompts/Runtime/*.md). Never hardcode prompt text.

File format: YAML frontmatter (version, tier, schema, ...), then `> ` blockquote note lines
for humans (stripped), then the prompt body with {{variables}}.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

import yaml

# task name -> vault file (without .md). Tasks absent here have no prompt yet.
PROMPT_FILES: dict[str, str] = {
    "summarise_resume": "Resume summariser",
    "extract_requirements": "Requirements extractor",
    "score": "Scorer",
    "tailor_resume": "Tailor",
    "screening_answers": "Screening answers",
    "cover_letter": "Cover letter",
    "map_form_field": "Form field mapper",
    "drive_form": "Form filler",
    "is_confirmation_page": "Confirmation checker",
    "validate_answer": "Answer validator",
    "classify_reply": "Reply classifier",
    "extract_profile": "Profile extractor",
    "resume_to_markdown": "Resume to markdown",
    # classify_function has no prompt of its own: use the extractor's `function` field
    "classify_function": "Requirements extractor",
}

_FRONTMATTER = re.compile(r"\A---\n(.*?)\n---\n", re.S)
_VAR = re.compile(r"\{\{\s*(\w+)\s*\}\}")


class MissingPrompt(KeyError):
    pass


@dataclass
class Prompt:
    task: str
    version: int
    tier: list[str]
    schema: str
    body: str
    meta: dict = field(default_factory=dict)

    @property
    def variables(self) -> list[str]:
        return list(dict.fromkeys(_VAR.findall(self.body)))

    def render(self, payload: dict[str, object]) -> str:
        return render(self.body, payload)

    def split_static(self) -> tuple[str, str]:
        """(static instructions, variable tail). The static part becomes the cacheable system
        prompt; the split is at the first line containing a {{variable}}."""
        lines = self.body.split("\n")
        for i, line in enumerate(lines):
            if _VAR.search(line):
                return "\n".join(lines[:i]).rstrip(), "\n".join(lines[i:])
        return "", self.body


def render(body: str, payload: dict[str, object]) -> str:
    """Substitute {{var}}; every variable must be present (explicit beats silent blanks)."""
    missing = [v for v in dict.fromkeys(_VAR.findall(body)) if v not in payload]
    if missing:
        raise KeyError(f"prompt missing variables: {missing}")
    return _VAR.sub(lambda m: str(payload[m.group(1)]), body)


def parse_prompt(task: str, text: str) -> Prompt:
    m = _FRONTMATTER.match(text)
    if not m:
        raise ValueError(f"prompt '{task}': no YAML frontmatter")
    meta = yaml.safe_load(m.group(1)) or {}
    rest = text[m.end() :].split("\n")
    # strip leading blockquote notes and blank lines
    i = 0
    while i < len(rest) and (rest[i].strip() == "" or rest[i].startswith(">")):
        i += 1
    body = "\n".join(rest[i:]).strip() + "\n"
    tier = meta.get("tier") or []
    return Prompt(
        task=task,
        version=int(meta["version"]),
        tier=list(tier) if isinstance(tier, list) else [str(tier)],
        schema=str(meta.get("schema", "")),
        body=body,
        meta=meta,
    )


# Shipped with the repo so a fresh clone runs: used for any prompt your vault doesn't have.
BUNDLED_DIR = Path(__file__).resolve().parents[2] / "vault" / "Prompts" / "Runtime"


class PromptStore:
    def __init__(self, vault_path: Path, fallback: Path | None = BUNDLED_DIR):
        self.dir = vault_path / "Prompts" / "Runtime"
        self.fallback = fallback
        self._prompts: dict[str, Prompt] = {}
        self.reload()

    def reload(self) -> None:
        loaded: dict[str, Prompt] = {}
        for task, name in PROMPT_FILES.items():
            for d in (self.dir, self.fallback):  # your vault wins, the bundled copy fills gaps
                f = d / f"{name}.md" if d else None
                if f and f.exists():
                    loaded[task] = parse_prompt(task, f.read_text())
                    break
        self._prompts = loaded

    def get(self, task: str) -> Prompt:
        try:
            return self._prompts[task]
        except KeyError:
            raise MissingPrompt(f"no runtime prompt for task '{task}' in {self.dir}") from None

    def tasks(self) -> list[str]:
        return sorted(self._prompts)
