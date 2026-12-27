"""Keep a flag mentioned at the end of a quoted shell argument on its own line."""

import re
from collections.abc import Callable, Iterator


# The marker can already be there when a gateway renders a second time.
_LINE_END = re.compile(r"""(['"])(?:\*\*\*|«redacted-secret»)?\r?(?=\n)""")


def _closing_quotes(text: str) -> Iterator[int]:
    """Track quoted segments across lines, including quotes inside a shell word.

    Only a quote pair around a single-line argument can end a flag mention.
    Count other pairs too so their closing quote cannot start a false pair.
    """
    opened = None
    escaped = False
    line_start = 0
    for i, ch in enumerate(text):
        if ch == "\n":
            line_start = i + 1
        if escaped:
            escaped = False
        elif ch == "\\" and (opened is None or text[opened] != "'"):
            escaped = True
        elif opened is not None:
            if ch == text[opened]:
                if opened == line_start or (opened > line_start and text[opened - 1] in " \t=;|&("):
                    yield i
                opened = None
        elif ch in "'\"":
            opened = i


def mask_cli_flags(pattern: re.Pattern[str], text: str, render: Callable[[re.Match[str]], str],
                   mask: Callable[[str], str]) -> str:
    """Resume matching at the next command if a quoted match crossed two shell words.

    A plain regex substitution would consume the next command through its first
    quote. Advance the quote scanner only for potential line boundaries,
    without rescanning the prefix for each flag.
    """
    if "\n" not in text:
        return pattern.sub(render, text)
    pieces = []
    cursor = 0
    closers = _closing_quotes(text)
    closer = -1
    while match := pattern.search(text, cursor):
        start = match.start("value")
        boundary = _LINE_END.match(text, start)
        if boundary:
            while closer < start:
                closer = next(closers, len(text))
        if boundary and closer == start:
            pieces.extend((text[cursor:start + 1], mask("")))
            cursor = boundary.end()
        else:
            pieces.extend((text[cursor:match.start()], render(match)))
            cursor = match.end()
    pieces.append(text[cursor:])
    return "".join(pieces)
