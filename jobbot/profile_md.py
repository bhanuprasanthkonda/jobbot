"""profile.md as a form. Generic by design: every `- Label: value` line under a `## Section` is a
field, and a section with no such lines (free paragraph, bullet list) is one text block. Nothing
here knows the field list, so new lines in the template show up on their own.

`render()` only touches lines whose value actually changed, so frontmatter, headings, blockquotes,
comments and line order survive and an unchanged save is byte-identical."""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field

_FIELD = re.compile(r"^(- ([^:\n]+?):)(.*)$")  # group 1 = "- Label:" prefix, 2 = label, 3 = rest
_HINT = re.compile(r"\(.*\)")  # a value that is only "(yes/no)" is a placeholder, not an answer
_NOTE = (">", "<!--")  # leading lines of a text section that are notes, not content


def _content(line: str) -> bool:
    s = line.strip()
    return bool(s) and not s.startswith(_NOTE)


@dataclass
class Field:
    line: int
    prefix: str  # "- Label:" exactly as written
    label: str
    value: str
    hint: str = ""


@dataclass
class Section:
    heading: str
    line: int
    fields: list[Field] = field(default_factory=list)
    span: tuple[int, int] = (0, 0)  # text sections: [start, end) content lines (empty = none yet)
    text: str = ""

    @property
    def is_text(self) -> bool:
        return not self.fields


@dataclass
class ProfileDoc:
    lines: list[str]
    sections: list[Section]

    @property
    def empty_count(self) -> int:
        return sum(not f.value for s in self.sections for f in s.fields) + sum(
            not s.text.strip("-* \n") for s in self.sections if s.is_text
        )


def signature(text: str) -> str:
    return hashlib.sha1(text.encode()).hexdigest()[:12]


def parse(text: str) -> ProfileDoc:
    lines = text.split("\n")
    start = 0
    if lines and lines[0].strip() == "---":
        start = next((i + 1 for i in range(1, len(lines)) if lines[i].strip() == "---"), 0)
    heads = [i for i in range(start, len(lines)) if lines[i].startswith("## ")]
    sections: list[Section] = []
    for n, h in enumerate(heads):
        end = heads[n + 1] if n + 1 < len(heads) else len(lines)
        sec = Section(heading=lines[h][3:].strip(), line=h)
        first = next((i for i in range(h + 1, end) if _content(lines[i])), None)
        # field section iff its first content line is `- Label: ...`
        if first is not None and _FIELD.match(lines[first].rstrip("\r")):
            for i in range(h + 1, end):
                m = _FIELD.match(lines[i].rstrip("\r"))
                if m:
                    raw = m.group(3).strip()
                    hint = raw if _HINT.fullmatch(raw) else ""
                    sec.fields.append(Field(i, m.group(1), m.group(2).strip(), "" if hint else raw, hint))
        else:
            a = h + 1
            while a < end and not _content(lines[a]):
                a += 1
            b = end
            while b > a and not lines[b - 1].strip():
                b -= 1
            if a >= b:  # nothing there yet: insert after the first blank line under the heading
                a = b = h + 2 if h + 1 < end and not lines[h + 1].strip() else h + 1
            sec.span = (a, b)
            sec.text = "\n".join(x.rstrip("\r") for x in lines[a:b])
        sections.append(sec)
    return ProfileDoc(lines, sections)


def _one_line(v: str) -> str:
    return " ".join(v.split())


def render(doc: ProfileDoc, values: dict[str, str]) -> str:
    """values: `f<si>_<fi>` -> field value, `t<si>` -> text block, `nl<si>_<k>`/`n<si>_<k>` -> label
    and value of a line to append to section si. Missing or unchanged keys leave their lines
    exactly as they were."""
    lines = list(doc.lines)
    edits: list[tuple[int, int, list[str]]] = []  # text-block replacements, applied bottom-up
    for si, sec in enumerate(doc.sections):
        for fi, f in enumerate(sec.fields):
            new = _one_line(values.get(f"f{si}_{fi}", f.value))
            if new == f.value:
                continue
            eol = "\r" if lines[f.line].endswith("\r") else ""
            lines[f.line] = f"{f.prefix} {new or f.hint}".rstrip() + eol
        added = []  # new lines (`nl<si>_<k>` label + `n<si>_<k>` value), after the section's last field
        while f"nl{si}_{len(added)}" in values:
            k = len(added)
            val = _one_line(values.get(f"n{si}_{k}", ""))
            label = _one_line(values[f"nl{si}_{k}"]).rstrip(":")
            added.append(f"- {label}: {val}" if val and label else "")
        added = [x for x in added if x]
        if added and sec.fields:
            edits.append((sec.fields[-1].line + 1, sec.fields[-1].line + 1, added))
        key = f"t{si}"
        if sec.is_text and key in values:
            new = values[key].replace("\r\n", "\n").replace("\r", "\n").strip("\n")
            if new != sec.text:
                a, b = sec.span
                body = new.split("\n") if new else []
                if a == b and body:  # inserting into an empty section: keep a blank line after
                    body = [*body, ""] if a < len(lines) and lines[a].startswith("## ") else body
                    if a == sec.line + 1:
                        body = ["", *body]
                edits.append((a, b, body))
    for a, b, body in sorted(edits, reverse=True):
        lines[a:b] = body
    return "\n".join(lines)


def _demo() -> None:
    """ponytail self-check: unchanged -> identical; one edit -> one line changes."""
    src = "---\nversion: 1\n---\n# P\n\n> note\n\n## A\n- Name: \n- Ok: (yes/no)\n- Keep:  x \n"
    src += "\n## B\n\n\n## C\n- one\n"
    d = parse(src)
    assert render(d, {}) == src and render(d, {"f0_2": "x", "t1": d.sections[1].text}) == src
    out = render(d, {"f0_0": "Jo", "t1": "hello"}).split("\n")
    assert "- Name: Jo" in out and "hello" in out
    print("profile_md self-check OK")


if __name__ == "__main__":
    _demo()
