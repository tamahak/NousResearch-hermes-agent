"""Conservative correction of escape drift before shared fuzzy matching.

Corrections require the corrected ``old_string`` to appear verbatim in the file.
That evidence cannot establish the intended escaping of newly added code: deliberate
double backslashes look the same as a serialization artifact. Backslash correction
therefore halves only ``old_string`` and requires a backslash-free ``new_string``.
An otherwise verified doubled anchor with replacement backslashes raises an explicit
error; callers must reject it before fuzzy matching can apply the ambiguous text.

Quote correction retains its separate consistency checks. Successful corrections
return a note for the tool result; already-exact anchors are left unchanged.
"""
import bisect
import re
from collections import Counter
from typing import NamedTuple, Optional

_BACKSLASH_RUN_RE = re.compile(r"\\+")


class AmbiguousEscapeDriftError(ValueError):
    """The replacement's intentional backslashes cannot be distinguished from drift."""


def _halve_backslash_runs(s: str) -> str:
    """Replace every maximal run of backslashes with half its length."""
    return _BACKSLASH_RUN_RE.sub(lambda m: "\\" * (len(m.group(0)) // 2), s)


def _all_backslash_runs_even(s: str) -> bool:
    return all(len(run) % 2 == 0 for run in _BACKSLASH_RUN_RE.findall(s))


def maybe_correct_backslash_doubling(old_string: str, new_string: str, content: str) -> tuple[str, str]:
    """Halve a verified doubled anchor only when the replacement has no backslashes.

    Every old_string run must be even and its halved form must occur in the file.
    Replacement backslashes are ambiguous regardless of run length, so raise
    ``AmbiguousEscapeDriftError`` rather than let fuzzy matching apply them.
    """
    if "\\" not in old_string or old_string in content:
        return old_string, new_string
    if not _all_backslash_runs_even(old_string):
        return old_string, new_string

    halved_old = _halve_backslash_runs(old_string)
    if halved_old not in content:
        return old_string, new_string

    if "\\" in new_string:
        raise AmbiguousEscapeDriftError(
            "Escape-drift detected: halving old_string's backslashes matches the file, "
            "but correcting new_string could remove intentional backslashes. "
            "Re-read the file and resend old_string/new_string with their intended escaping."
        )
    return halved_old, new_string


_QUOTE_WITH_BACKSLASHES_RE = {q: re.compile(r"(\\*)" + q) for q in ("'", '"')}


def _strip_spurious_quote_escapes(s: str) -> str:
    """Un-escape a spurious backslash before a quote character: ``\\'`` -> ``'``, ``\\"`` -> ``"``."""
    return s.replace("\\'", "'").replace('\\"', '"')


def _quote_escapes_all_spurious(*strings: str) -> bool:
    """True when every escaped quote in ``strings`` is attributable to the wire artifact.

    The artifact escapes quotes mechanically, so a quote kind it touched is escaped at EVERY
    occurrence across the whole call, by exactly one backslash. A backslash the model meant
    (``"say \\"hi\\""`` in new code) went through the same extra escape and therefore arrives
    as two or more backslashes before the quote, never one. So for each kind that appears as
    ``\\q`` anywhere: every ``q`` in every string must be preceded by exactly one backslash.
    A bare ``q`` beside a ``\\q`` (the kind was not drifted, so the ``\\q`` is real) or a longer
    run (an intended escape) cannot be told apart from the artifact, so it refuses.
    """
    for quote, pattern in _QUOTE_WITH_BACKSLASHES_RE.items():
        if not any("\\" + quote in s for s in strings):
            continue
        if any(len(m.group(1)) != 1 for s in strings for m in pattern.finditer(s)):
            return False
    return True


def maybe_correct_quote_escaping(old_string: str, new_string: str, content: str) -> tuple[str, str]:
    """Return a corrected ``(old_string, new_string)`` if a spurious backslash-before-quote wire
    artifact is detected AND verified against the file's actual content; otherwise unchanged.

    Mirrors ``_detect_escape_drift``'s quote-suspect check: ``\\'`` or ``\\"`` present in BOTH
    old_string and new_string is the signature of an apostrophe/quote that picked up a spurious
    backslash in transit, not a literal escape the model intended. The stripped old_string must
    appear verbatim in content, which verifies old_string (and rules out a file that really
    contains ``\\'``/``\\"``). new_string's added code is not in the file, so it is only
    stripped when ``_quote_escapes_all_spurious`` holds for the whole call; otherwise the call
    is left unchanged for the existing reject-and-ask guard. Raises ``AmbiguousEscapeDriftError``
    when new_string escapes a quote kind that old_string does not.
    """
    has_quote_suspect = (
        ("\\'" in old_string and "\\'" in new_string)
        or ('\\"' in old_string and '\\"' in new_string)
    )
    if not has_quote_suspect or old_string in content:
        return old_string, new_string
    if not _quote_escapes_all_spurious(old_string, new_string):
        return old_string, new_string

    stripped_old = _strip_spurious_quote_escapes(old_string)
    if stripped_old not in content:
        return old_string, new_string
    # Only old_string is checked against the file, so only the quote kinds it escapes are
    # proven drift. A kind escaped only in new_string may be an escape the model meant.
    unproven = [q for q in ("'", '"') if "\\" + q in new_string and "\\" + q not in old_string]
    if unproven:
        shown = " and ".join("\\" + q for q in unproven)
        raise AmbiguousEscapeDriftError(
            "Escape-drift detected: removing the spurious quote escapes in old_string matches "
            f"the file, but new_string also contains {shown}, which old_string gives no evidence "
            "for. Re-read the file and resend old_string/new_string with their intended escaping."
        )

    return stripped_old, _strip_spurious_quote_escapes(new_string)


# The one escape recognizer. Every backslash escape is a single token, so the second half of
# ``\\u4f60`` (a literal backslash + "u4f60") is never read as an escape of its own.
_HEX = "[0-9a-fA-F]"
_ESCAPE_TOKEN_RE = re.compile(
    rf"\\u[dD][89abAB]{_HEX}{{2}}\\u[dD][c-fC-F]{_HEX}{{2}}|\\u{_HEX}{{4}}|\\[\\'\"/bfnrtv0]")
_ODD_BACKSLASH_BEFORE_NON_ASCII_RE = re.compile(r"(?<!\\)(?:\\\\)*\\[^\x00-\x7f]")


class _Decoded(NamedTuple):
    """A source string with its non-ASCII ``\\uXXXX`` escapes decoded. ASCII escapes stay spelled
    out: they are not the drift this repairs and ``\\u0022`` may be deliberate."""
    text: str
    tokens: list[tuple[int, int]]  # source span of every escape token
    escapes: list[tuple[int, int, int]]  # (index in text, source start, source end) of each decoded one
    lone_surrogate: bool

    def source_index(self, index: int) -> int:
        """Where ``text[index]`` starts in the source."""
        k = bisect.bisect_left(self.escapes, (index,))
        if not k:
            return index
        decoded_at, _start, end = self.escapes[k - 1]
        return end + index - decoded_at - 1


def _decode_unicode_escapes(source: str) -> _Decoded:
    parts: list[str] = []
    tokens: list[tuple[int, int]] = []
    escapes: list[tuple[int, int, int]] = []
    lone_surrogate = False
    done = length = 0  # source consumed, text produced
    for match in _ESCAPE_TOKEN_RE.finditer(source):
        start, end = match.span()
        tokens.append((start, end))
        if match.group()[1] != "u":
            continue
        units = [int(digits, 16) for digits in match.group().split("\\u")[1:]]
        if units[0] < 0x80:
            continue
        if len(units) == 1 and 0xD800 <= units[0] <= 0xDFFF:
            lone_surrogate = True
            continue
        char = chr(units[0] if len(units) == 1 else 0x10000 + ((units[0] - 0xD800) << 10) + units[1] - 0xDC00)
        parts += (source[done:start], char)
        length += start - done
        escapes.append((length, start, end))
        length, done = length + 1, end
    return _Decoded("".join([*parts, source[done:]]), tokens, escapes, lone_surrogate)


def _file_spelling(content: str, decoded: str) -> Optional[str]:
    """The single file spelling ``decoded`` occurs as, or None when there is none or it is
    ambiguous: copies spelled differently, a slice that splits an escape token, or a literal
    occurrence the escape-aware walk did not accept (str replacement would edit it too)."""
    file = _decode_unicode_escapes(content)
    spans: list[tuple[int, int]] = []
    at = file.text.find(decoded)
    while at != -1:
        spans.append((file.source_index(at), file.source_index(at + len(decoded))))
        at = file.text.find(decoded, at + len(decoded))
    if not spans:
        return None
    spelling = content[slice(*spans[0])]
    for start, end in spans:
        if content[start:end] != spelling:
            return None
        for offset in (start, end):
            k = bisect.bisect_left(file.tokens, (offset,)) - 1
            if k >= 0 and offset < file.tokens[k][1]:
                return None
    literal = [m.start() for m in re.finditer(re.escape(spelling), content)]
    return spelling if literal == [start for start, _ in spans] else None


def _escape_non_ascii(text: str, upper: bool) -> Optional[str]:
    """``text`` with non-ASCII chars spelled as ``\\uXXXX``; None when a backslash would fuse
    with a generated escape or a char has no UTF-16 form."""
    if _ODD_BACKSLASH_BEFORE_NON_ASCII_RE.search(text):
        return None

    def escape(match: re.Match) -> str:
        digits = match.group().encode("utf-16-be").hex()
        digits = digits.upper() if upper else digits
        return "".join("\\u" + digits[i:i + 4] for i in range(0, len(digits), 4))
    try:
        return re.sub(r"[^\x00-\x7f]", escape, text)
    except UnicodeEncodeError:
        return None


def _spelled_runs(text: str, escaped: bool) -> Counter[str]:
    """Runs of adjacent non-ASCII characters ``text`` spells as escapes, or as literals."""
    if not escaped:
        return Counter(re.findall(r"[^\x00-\x7f]+", text))
    decoded = _decode_unicode_escapes(text)
    runs: list[str] = []
    previous_end = -1
    for at, start, end in decoded.escapes:
        if start == previous_end:
            runs[-1] += decoded.text[at]
        else:
            runs.append(decoded.text[at])
        previous_end = end
    return Counter(runs)


def _adds_text(old_string: str, new_string: str, escaped: bool) -> bool:
    """Whether new_string has more changed non-ASCII runs than old_string gives up. The anchor only
    proves the spelling of text it holds: an added comment, raw string or ``\\u200b`` may be meant as sent."""
    old, new = _spelled_runs(old_string, escaped), _spelled_runs(new_string, escaped)
    return (new - old).total() > (old - new).total()


def unicode_spelling_conflict(region: str, old_string: str, new_string: str) -> bool:
    """Whether a loosely matched ``region`` spells text of old_string the other way (escapes vs
    literal characters) and new_string would carry old_string's spelling into the file."""
    def spelled(text: str) -> tuple[Counter[str], Counter[str]]:
        decoded = _decode_unicode_escapes(text)
        return Counter(decoded.text[at] for at, _, _ in decoded.escapes), Counter(re.findall(r"[^\x00-\x7f]", text))
    (ours_escaped, ours_literal), (old_escaped, old_literal), (new_escaped, new_literal) = map(
        spelled, (region, old_string, new_string))
    return bool((new_escaped and (old_escaped - ours_escaped).keys() & ours_literal.keys())
                or (new_literal and (old_literal - ours_literal).keys() & ours_escaped.keys()))


def maybe_correct_unicode_escapes(old_string: str, new_string: str, content: str) -> tuple[str, str]:
    """Match an anchor whose only difference from the file is how non-ASCII text is spelled:
    ``\\u4f60\\u597d`` in old_string against ``你好`` on disk, or the reverse.

    The recovered anchor must be one unambiguous file slice in one spelling, else both strings
    are returned unchanged. new_string is rewritten into that spelling (escapes keep the file's
    hex case); raises ``AmbiguousEscapeDriftError`` when it cannot be, or when it adds text whose
    spelling the anchor does not prove.
    """
    crlf = "\n" in old_string and "\r" not in old_string and "\r\n" in content
    if old_string in content or (crlf and old_string.replace("\n", "\r\n") in content):
        return old_string, new_string
    old = _decode_unicode_escapes(old_string)
    if old.text.isascii() or (not old.escapes and "\\u" not in content):
        return old_string, new_string
    # An LF anchor matches CRLF rows, as in the exact strategy. Mixed-ending files are left alone.
    crlf = crlf and content.count("\n") == content.count("\r\n")
    spelling = _file_spelling(content, old.text.replace("\n", "\r\n") if crlf else old.text)
    if spelling is None:
        return old_string, new_string
    escapes = _decode_unicode_escapes(spelling).escapes
    if escapes and not spelling.isascii():
        return old_string, new_string
    if escapes:
        digits = "".join(spelling[start:end].replace("\\u", "") for _, start, end in escapes)
        upper = sum(map(str.isupper, digits)) > sum(map(str.islower, digits))
        rewritten = _escape_non_ascii(new_string, upper)
    else:
        new = _decode_unicode_escapes(new_string)
        rewritten = None if new.lone_surrogate else new.text
    if rewritten is None or _adds_text(old_string, new_string, escaped=not escapes):
        raise AmbiguousEscapeDriftError(
            "Escape-drift detected: old_string matches the file only once \\uXXXX escapes and literal "
            "characters are treated as the same text, and new_string cannot be converted to the file's spelling "
            "with certainty (it adds non-ASCII text that old_string does not hold, has an incomplete surrogate "
            "pair, or has a backslash directly before a non-ASCII character). "
            "Nothing was changed. Re-read the file and resend old_string/new_string spelled as the file spells them."
        )
    return spelling, rewritten


def maybe_correct_escape_drift(old_string: str, new_string: str, content: str) -> tuple[str, str, Optional[str]]:
    """Apply whichever escape-drift auto-correction (if any) is verified against the file's
    actual content and report which one fired.

    Tries quote escaping, then backslash correction of the anchor only, then the spelling of
    non-ASCII text. Raises ``AmbiguousEscapeDriftError`` for a verified doubled anchor whose
    replacement contains backslashes, a verified quote correction whose replacement escapes a
    quote kind the anchor does not, or a verified respelled anchor whose replacement has no
    form in the file's spelling; the caller must return an error without matching.

    Returns ``(corrected_old, corrected_new, note)``: ``note`` is a human-readable description
    of the correction that was applied, or ``None`` if none fired. The caller attaches
    ``note`` to the successful result (e.g. ``PatchResult.note``) so a corrected call stays
    distinguishable from one whose arguments never needed correction.
    """
    corrected_old, corrected_new = maybe_correct_quote_escaping(old_string, new_string, content)
    if corrected_old != old_string:
        return corrected_old, corrected_new, (
            "escape-drift auto-corrected: stripped a spurious backslash before a quote/apostrophe "
            "in old_string/new_string (a JSON-double-escaping wire artifact) before matching."
        )

    corrected_old, corrected_new = maybe_correct_backslash_doubling(old_string, new_string, content)
    if corrected_old != old_string:
        return corrected_old, corrected_new, (
            "escape-drift auto-corrected: halved doubled backslash runs in old_string "
            "before matching; new_string has no backslashes and was left unchanged."
        )

    corrected_old, corrected_new = maybe_correct_unicode_escapes(old_string, new_string, content)
    if corrected_old != old_string:
        return corrected_old, corrected_new, (
            "escape-drift auto-corrected: old_string spelled non-ASCII text differently from the "
            "file (\\uXXXX escapes vs literal characters); matched the file's spelling and wrote "
            "new_string in that same spelling."
        )

    return old_string, new_string, None
