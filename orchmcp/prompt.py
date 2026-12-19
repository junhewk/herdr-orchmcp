"""A prompt in a worker's pane (trust this folder, allow this command): read its options off the screen.

Agents number and order their options differently, and which one is selected at first differs too (in Claude Code's
folder prompt it is "No, exit"). So nothing is assumed: Manager.answer_prompt moves the cursor and presses Enter only
once the screen shows it on the wanted option.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

MARKERS = "❯›"  # Claude Code, Codex
_NUMBER = re.compile(r"(\d+)[.)]\s+")
_HINT = re.compile(r"\s*\([^()]{1,9}\)$")  # the key that also picks it: "(y)", "(esc)"


@dataclass
class Option:
    text: str       # its first line, without the number
    number: str = ""
    more: str = ""  # further lines: the rest of a long option, or a description

    def names(self) -> set[str]:
        whole = f"{self.text} {self.more}".strip()
        out = {self.text, whole, _HINT.sub("", self.text), _HINT.sub("", whole)}
        if self.number:
            out |= {f"{self.number}. {n}" for n in out} | {self.number}
        return {_plain(n) for n in out}

    def __str__(self) -> str:
        return (f"{self.number}. " if self.number else "") + f"{self.text} {self.more}".strip()


def menu(screen: str) -> tuple[list[Option], int] | None:
    """The options of the prompt on the screen, and which one the cursor is on."""
    lines = [l.replace("│", " ").rstrip() for l in screen.splitlines()]
    marked = [i for i, l in enumerate(lines) if l.lstrip()[:1] in tuple(MARKERS) and l.lstrip()[1:].strip()]
    if not marked:
        return None
    at = marked[-1]
    marker = _indent(lines[at])
    left = marker + 1 + _indent(lines[at][marker + 1:])  # where every option's text starts
    lines[at] = " " * left + lines[at][left:]
    first = last = at
    while first and lines[first - 1] and _indent(lines[first - 1]) >= left:
        first -= 1
    while last + 1 < len(lines) and lines[last + 1] and _indent(lines[last + 1]) >= left:
        last += 1
    options: list[Option] = []
    cursor = 0
    for i in range(first, last + 1):
        text = lines[i].strip()
        if _indent(lines[i]) > left:
            if options:
                options[-1].more = f"{options[-1].more} {text}".strip()
            continue
        n = _NUMBER.match(text)
        options.append(Option(text[n.end():], n.group(1)) if n else Option(text))
        if i == at:
            cursor = len(options) - 1
    return (options, cursor) if len(options) > 1 else None


def pick(options: list[Option], choice: str) -> int:
    """The option meant, by its whole text or the number shown with it. Never a guess: this may be a permission."""
    found = [i for i, o in enumerate(options) if _plain(choice) in o.names()]
    if len(found) != 1:
        raise ValueError(f"{choice!r} is not one of the options; give one as it is shown: " + " | ".join(map(str, options)))
    return found[0]


def same(a: str, b: str) -> bool:
    """Whether two screens show the same prompt, wherever the cursor is and however the lines wrap."""
    return _bare(a) == _bare(b) != ""


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip())


def _plain(text: str) -> str:
    return " ".join(text.split()).casefold()


def _bare(screen: str) -> str:
    return re.sub(rf"[\s{MARKERS}│─╭╮╰╯]", "", screen or "")
