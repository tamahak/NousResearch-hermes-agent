"""Edits whose only drift is how non-ASCII text is spelled: literal characters or \\uXXXX escapes."""
import json

import pytest

from tools.builtin.files.escapes import maybe_correct_escape_drift
from tools.builtin.files.tool import patch_tool


def _patch(path, old, new):
    return json.loads(patch_tool(path=str(path), old_string=old, new_string=new, task_id="t-unicode"))


@pytest.fixture
def target(tmp_path, monkeypatch):
    monkeypatch.setenv("TERMINAL_CWD", str(tmp_path))
    return tmp_path / "u.txt"


@pytest.mark.parametrize("content,old,new,expected", [
    ('label = "你好"\n', r'label = "\u4f60\u597d"', r'label = "\u518d\u89c1"', 'label = "再见"\n'),
    ('{"l": "\\u4F60\\u597D"}\n', '"l": "你好"', '"l": "再见"', '{"l": "\\u518D\\u89C1"}\n'),
    ('e = "\\ud83d\\ude00"\n', 'e = "😀"', 'e = "😁"', 'e = "\\ud83d\\ude01"\n'),
    # an escaped backslash before u4f60 is not an escape, so this anchor has one spelling
    ('a = "你"  # \\\\u4f60\n', r'a = "\u4f60"  # \\u4f60', r'a = "\u518d"  # \\u4f60', 'a = "再"  # \\\\u4f60\n'),
    # an LF anchor against a CRLF file, both directions
    ('x = 1\r\na = "你"\r\n', 'x = 1\na = "\\u4f60"\n', 'x = 2\na = "\\u518d"\n', 'x = 2\r\na = "再"\r\n'),
    ('x = 1\r\na = "\\u4f60"\r\n', 'x = 1\na = "你"\n', 'x = 2\na = "再"\n', 'x = 2\r\na = "\\u518d"\r\n'),
], ids=["escaped_anchor_plain_file", "plain_anchor_escaped_file_keeps_hex_case", "surrogate_pair",
        "literal_backslash_u_in_anchor", "crlf_plain_file", "crlf_escaped_file"])
def test_drift_is_matched_and_written_in_the_files_spelling(target, content, old, new, expected):
    target.write_bytes(content.encode())
    r = _patch(target, old, new)
    assert r["success"] is True and "escape-drift auto-corrected" in r["note"]
    assert target.read_bytes().decode() == expected


@pytest.mark.parametrize("content,old,new", [
    ('a="你好"\nb="\\u4f60\\u597d"\n', '="\\u4f60\\u597d"', '="x"'),  # two spellings; exact copy wins
    ('a="你好"\nb="\\u4F60\\u597d"\n', '="\\u4f60\\u597d"', '="x"'),  # two spellings: ambiguous
    ('s = "\\\\u4f60"\n', 's = "你"', 's = "x"'),                     # escaped backslash, not an escape
    ('x = "\\n\\u4f60"\n', 'n你', 'z'),                               # slice would split an escape
    ('q = "\\u0041"\n', 'q = "A"', 'q = "B"'),                        # ASCII escapes are never decoded
], ids=["exact_wins", "mixed_spellings", "literal_backslash_u", "split_token", "ascii_escape"])
def test_unsafe_slices_are_left_alone(content, old, new):
    assert maybe_correct_escape_drift(old, new, content) == (old, new, None)


@pytest.mark.parametrize("content,old,new", [
    ('greeting_label = "你好"\n', r'greeting_label = "\u4f60\u597d"', r'greeting_label = "\u518d\ud800"'),
    ('greeting_label = "\\u4f60"\n', 'greeting_label = "你"', 'greeting_label = "\\你"'),
    # added text: the anchor does not prove how it was meant to be spelled
    ('greeting_label = "\\u4f60"\n', 'greeting_label = "你"', 'greeting_label = "你"  # 问候语'),
    ('greeting_label = "你"\n', r'greeting_label = "\u4f60"', r'greeting_label = "\u4f60".strip("\u200b")'),
    # the anchor also has whitespace drift, so only a loose match finds it
    ('    greeting_label_for_page = "你"\n    y = 1\n', 'greeting_label_for_page =  "\\u4f60"\ny = 1',
     'greeting_label_for_page =  "\\u518d"\ny = 1'),
    ('    greeting_label_for_page = "\\u4f60"\n    y = 1\n', 'greeting_label_for_page =  "你"\ny = 1',
     'greeting_label_for_page =  "再"\ny = 1'),
], ids=["lone_surrogate", "backslash_would_fuse", "added_comment", "added_escape", "loose_plain_file",
        "loose_escaped_file"])
def test_unprovable_spelling_is_refused_not_written(target, content, old, new):
    target.write_text(content, encoding="utf-8")
    r = _patch(target, old, new)
    assert not r.get("success") and "Escape-drift detected" in r["error"]
    assert target.read_text(encoding="utf-8") == content
