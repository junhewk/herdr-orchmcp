"""A prompt in a worker's pane (trust this folder, allow this command): read its options off the screen.

Agents number and order their options differently, and which one is selected at first differs too (in Claude Code's
folder prompt it is "No, exit"). So nothing is assumed: Manager.answer_prompt moves the cursor and presses Enter only
once the screen shows it on the wanted option.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

MARKERS = "❯›"  # Claude Code, Codex
_AGY = ">"  # Antigravity CLI marks its option with a plain ">", and only below its own footer
_AGY_FOOTER = "↑/↓N"  # its menu footer, without whitespace: on a narrow pane it may be cut off ("↑/↓ Navi")
_NUMBER = re.compile(r"(\d+)[.)]\s+")
_HINT = re.compile(r"\s*\([^()]{1,9}\)$")  # the key that also picks it: "(y)", "(esc)"
_BOX_CHARS = set("─━═╌┄╭╮╰╯")  # a line of only these (and spaces) is a separator, its length is the pane's
_STATUS = set("●○⏺•◦")  # a status mark at the start of a line, which agents let blink
_NEEDS = re.compile(r"·?⚑\d+needsyou(·alt\+\[(agents)?)?")  # the "⚑ N needs you" badge of agy's status bar
_DIGITS = re.compile(r"\d+")
_HINT_PART = re.compile(r"^(esc|tab|enter|space|shift\+tab|ctrl\+\S+( \S)?|↑/↓|↑↓) to [a-z-]+( [a-z-]+){0,4}$", re.I)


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
    found = _menu(screen)
    return (found[0], found[1]) if found else None


def _menu(screen: str) -> tuple[list[Option], int, int] | None:
    """As `menu`, with the line numbers of the first and the line after the last option as well."""
    lines = [l.replace("│", " ").rstrip() for l in screen.splitlines()]
    marked = [i for i, l in enumerate(lines)
              if (l.lstrip()[:1] in tuple(MARKERS) and l.lstrip()[1:].strip()) or _agy(lines, i)]
    if not marked:
        return None
    at = marked[-1]
    marker = _indent(lines[at])
    agy = lines[at][marker:marker + 1] == _AGY
    left = marker + 1 + _indent(lines[at][marker + 1:])  # where every option's text starts
    lines[at] = " " * left + lines[at][left:]
    if agy:
        return _agy_menu(lines, at, left, numbered=bool(_NUMBER.match(lines[at][left:])))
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
    return (options, cursor, first, last + 1) if len(options) > 1 else None


def still(a: str, b: str) -> bool:
    """Whether two complete screens show the same prompt with the cursor moved, old first: the same options and
    head, and below the menu only key hints may differ (an agent that has exited leaves a shell prompt there)."""
    ma, mb = _menu(a), _menu(b)
    if not ma or not mb or ma[0] != mb[0]:
        return False
    if _head(a, ma[2]) != _head(b, mb[2]):
        return False
    old, new = _below_parts(a, ma[3]), _below_parts(b, mb[3])
    return all(part in old or _HINT_PART.fullmatch(part) for part in new)


def _head(screen: str, first: int) -> list[str]:
    """The normalised lines of a prompt from the top of the screen up to the line before its first option."""
    lines = _drop_cursor(_bar(screen or "")).splitlines()
    threshold = _prompt_at(lines) or 0
    out = []
    for i, line in enumerate(lines[:first]):
        line = _norm_line(line)
        if line:
            out.append(_fuzzy(line, i < threshold))
    return out


def _fuzzy(line: str, above: bool) -> str:
    """Above the last ─ line, a run of digits counts as equal ("12s" and "13s"); from that line on, digits are exact."""
    return _DIGITS.sub("\0", line) if above else line  # a character that can't be on a screen, so a literal "#" stays apart


def _below_parts(screen: str, after: int) -> list[str]:
    """The parts below the last option, split at line ends and at "·" and stripped."""
    parts = []
    for line in _bar(screen or "").splitlines()[after:]:
        for part in line.split("·"):
            if part.strip():
                parts.append(part.strip())
    return parts


def pick(options: list[Option], choice: str) -> int:
    """The option meant, by its whole text or the number shown with it. Never a guess: this may be a permission."""
    found = [i for i, o in enumerate(options) if _plain(choice) in o.names()]
    if len(found) != 1:
        raise ValueError(f"{choice!r} is not one of the options; give one as it is shown: " + " | ".join(map(str, options)))
    return found[0]


def excerpt(screen: str) -> str:
    """All non-blank lines of the screen, nothing cut off: the start of a prompt cannot be found safely."""
    return "\n".join(l for l in (screen or "").splitlines() if l.strip())


def focused_excerpt(screen: str, max_lines: int = 24) -> str:
    """Show the prompt and its options with a bounded amount of screen text."""
    if max_lines <= 0:
        return ""
    lines = (screen or "").splitlines()
    start = _prompt_at(lines)
    if start is None:
        at = _cursor_at(lines)
        if at is None:
            at = _footer_at(lines)
        start = max(0, at - 8) if at is not None else 0
    shown = [line for line in lines[start:] if line.strip()]
    return "\n".join(shown[-max_lines:])


def _cursor_at(lines: list[str]) -> int | None:
    """The line `menu` takes as the cursor: its last marked line."""
    return max((i for i, l in enumerate(lines)
                if (l.lstrip()[:1] in tuple(MARKERS) and l.lstrip()[1:].strip()) or _agy(lines, i)), default=None)


def _prompt_at(lines: list[str]) -> int | None:
    """The last line above the cursor that is only ─, at least 10 of them, starting at column 0, or None."""
    at = _cursor_at(lines)
    if at is None:
        return None
    for j in range(at - 1, -1, -1):
        if lines[j].startswith("─") and len(lines[j]) >= 10 and set(lines[j]) == {"─"}:
            return j
    return None


def same(a: str, b: str) -> bool:
    """Whether two screens show the same prompt, wherever the cursor is and however the lines wrap."""
    x, y = _shown(a), _shown(b)
    if len(x) == len(y):
        return bool(x) and x == y  # the same number of lines: compared line by line, so "rm a b" is not "rm ab"
    return _bare(a) == _bare(b) != ""  # a different number: the pane was resized, or the text wraps differently


def _shown(screen: str) -> list[str]:
    """All lines of a screen for comparing it, exactly and line by line: a status mark and a cursor marker at the
    first non-blank place become one space (their column stays), a box-only line drops out, and a │ drops out
    only as the first or last non-blank character. Above the last ─ line, digit runs count as equal."""
    out = []
    lines = _drop_cursor(_bar(screen or "")).splitlines()
    threshold = _prompt_at(lines) or 0
    for i, line in enumerate(lines):
        line = _norm_line(line)
        if line:
            out.append(_fuzzy(line, i < threshold))
    return out


def _norm_line(line: str) -> str:
    if line and line[0] in _STATUS:
        line = " " + line[1:]
    if line.strip() and set(line.strip()) <= _BOX_CHARS:
        return ""
    indent = len(line) - len(line.lstrip())
    if indent < len(line) and line[indent] in MARKERS:
        line = line[:indent] + " " + line[indent + 1:]
    indent = len(line) - len(line.lstrip())
    if indent < len(line) and line[indent] == "│":
        line = line[:indent] + line[indent + 1:]
    line = line.rstrip()
    if line.endswith("│"):
        line = line[:-1].rstrip()
    return line.rstrip()


def ready(screen: str) -> bool:
    """Positive evidence that agy shows its input line and waits for typing: the screen's last ─ line closes a
    strict input box, no menu footer appears from that box's top on, and at most a status bar follows it. An
    empty screen, a menu, a shell prompt: false."""
    lines = (screen or "").splitlines()
    last = max((i for i, l in enumerate(lines) if _rule(lines, i)), default=None)
    if last is None:
        return False
    top = _box_top(lines, last)
    return (top is not None and _AGY_FOOTER not in _squeeze("".join(lines[top:]))
            and sum(1 for l in lines[last + 1:] if l.strip()) <= 6)


def _rule(lines: list[str], i: int) -> bool:
    """Whether line i is one of the ─ lines agy draws its input box with: only ─, and at least 10 of them."""
    line = lines[i].strip()
    return len(line) >= 10 and set(line) == {"─"}


def _box_top(lines: list[str], i: int) -> int | None:
    """The top ─ line of the input box line i closes, or None: a ─ line, a ">" line directly below it, then only
    blank or two-space-indented draft lines, then line i. Anything else in between — another ─ line, output,
    a "Command" title — means it is not an input box."""
    for j in range(i - 2, -1, -1):
        if _rule(lines, j) and lines[j + 1].startswith(">") and \
                all(not l.strip() or l.startswith("  ") for l in lines[j + 2:i]):
            return j
    return None


def _squeeze(text: str) -> str:
    return re.sub(r"\s+", "", text)


def _agy_menu(lines: list[str], at: int, left: int, numbered: bool) -> tuple[list[Option], int] | None:
    """agy's menu, numbered or not: options start at the cursor's column, and any other line goes to the option
    above it, whatever its indentation, until the blank lines end the menu. Numbered options carry "N. ", and the
    scan upwards stops at option 1 — the line right above it is the question, not an option. An unnumbered menu
    must have every line belong to an option: one that belongs to none means we cannot be sure where it starts."""
    def start(i: int):
        """(number, text) if the line starts an option, else None: it continues the one above."""
        if _indent(lines[i]) != left:
            return None
        m = _NUMBER.match(lines[i][left:]) if numbered else None
        if numbered and not m:
            return None
        return (int(m.group(1)) if m else 0), lines[i][left + (m.end() if m else 0):].strip()

    down, i = [], at
    while i < len(lines) and lines[i].strip():
        if s := start(i):
            down.append([s[0], s[1], ""])
        elif down:
            down[-1][2] = f"{down[-1][2]} {lines[i].strip()}".strip()
        i += 1
    after = i  # the first line below the last option: the scan below stops at a blank line
    first = at
    up, buf, i = [], [], at - 1
    while i >= 0 and lines[i].strip():
        if s := start(i):
            up.append([s[0], s[1], " ".join(reversed(buf))])
            first = i
            if numbered and s[0] == 1:
                break  # the line right above option 1 is the question, not an option
            buf = []
        else:
            buf.append(lines[i].strip())  # the wrapped line of the option below it, not found yet
        i -= 1
    if buf and not numbered:
        return None  # a line above the first option that belongs to none
    opts = up[::-1] + down
    if len(opts) < 2 or (numbered and [o[0] for o in opts] != list(range(1, len(opts) + 1))):
        return None  # the numbers must be exactly 1, 2, 3, ... in order
    return [Option(text, str(num) if numbered else "", more) for num, text, more in opts], len(up), first, after, i


def waiting(screen: str) -> bool:
    """Whether agy is showing a menu right now: its footer is on the screen — it wraps over two lines when the pane
    is narrow — and no input box starts below it; one there means agy is back to its prompt line, or the menu is gone."""
    lines = (screen or "").splitlines()
    at = _footer_at(lines)
    if at is None:
        return False
    return not any((top := _box_top(lines, i)) is not None and top > at
                   for i in range(len(lines)) if _rule(lines, i))


def _footer_at(lines: list[str]) -> int | None:
    """The last line where agy's footer begins: the squeezed text from there contains "↑/↓Navigate", which a
    footer broken over two lines still satisfies, but "↑/↓ to navigate" (other agents) does not."""
    return max((i for i in range(len(lines)) if _AGY_FOOTER in _squeeze("".join(lines[i:]))), default=None)


def _agy(lines: list[str], i: int) -> bool:
    """Whether line i is agy's menu cursor: a plain ">" with its footer somewhere below — the footer can wrap over
    two lines, so the lines below are compared without their whitespace — and not a shell redirect."""
    return lines[i].lstrip()[:1] == _AGY and _AGY_FOOTER in _squeeze("".join(lines[i + 1:]))


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip())


def _plain(text: str) -> str:
    return " ".join(text.split()).casefold()


def _bare(screen: str) -> str:
    return re.sub(r"\s+", "", "\n".join(_shown(screen or "")))


def _bar(screen: str) -> str:
    """Take out of what is below agy's last footer the parts of its status bar that change by themselves — "esc to
    cancel" and the "⚑ N needs you" badge — so they do not make the prompt look changed. Everything else there
    counts: a shell prompt below, once agy has exited, is news."""
    lines = (screen or "").splitlines()
    at = _footer_at(lines)
    if at is None:
        return screen
    below = _NEEDS.sub("", _squeeze("".join(lines[at + 1:])).replace("esctocancel", ""))
    return "\n".join([*lines[:at + 1], below] if below else lines[:at + 1])


def _drop_cursor(screen: str) -> str:
    """Take out the ">" that is agy's menu cursor — the last line marked as one, the one menu() takes — and leave
    every other: a wrapped line that happens to start with ">" is content, and still counts."""
    lines = screen.splitlines()
    at = max((i for i, l in enumerate(lines) if _agy(lines, i)), default=None)
    if at is not None:
        lines[at] = " " + lines[at].lstrip()[1:]
    return "\n".join(lines)
