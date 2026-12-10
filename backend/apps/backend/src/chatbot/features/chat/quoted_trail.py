"""Quoted-trail stripping for the case history (a port, not an import).

Copied from ``agent/app/services/escalation_replies.strip_quoted_trail`` with
the same rules: the two services share no process or package, so the function
is duplicated and ``contracts/quoted_trail.json`` (run by the agent's test, this
service's test and the fork's JS copy) keeps them equal. Change all together.
"""

from __future__ import annotations

import re

_SIMPLE_TRAIL_MARKERS = (
    re.compile(r"^On .{0,200}\bwrote:\s*$", re.MULTILINE),
    re.compile(r"^-{2,}\s*Original Message\s*-{2,}\s*$", re.MULTILINE | re.IGNORECASE),
    re.compile(r"^_{5,}\s*$", re.MULTILINE),
)


def strip_quoted_trail(text: str) -> str:
    """Drop everything from the first quote marker onward.

    If stripping would leave nothing (a top-quote with no new text), the
    original is returned (stripped): dropping the whole message is worse than
    a noisy one.
    """
    cut = len(text)

    for marker in _SIMPLE_TRAIL_MARKERS:
        match = marker.search(text)
        if match and match.start() < cut:
            cut = match.start()

    # "From:" counts only when Sent:/To:/Subject: follows within 4 lines, so a
    # "From: ..." in prose is not cut.
    for match in re.finditer(r"^From: .+$", text, re.MULTILINE):
        lines_after = text[match.end() :].split("\n", 5)
        next_lines = lines_after[1:5]
        has_header = any(line.lstrip().startswith(("Sent:", "To:", "Subject:")) for line in next_lines)
        if has_header and match.start() < cut:
            cut = match.start()

    # A ">" block counts only when it runs to the end of the text; walk back
    # from the end so an isolated early quote is kept.
    lines = text.split("\n")
    last = len(lines) - 1
    while last >= 0 and not lines[last].strip():
        last -= 1
    if last >= 0 and lines[last].lstrip().startswith(">"):
        start = last
        while start > 0:
            prev = lines[start - 1]
            if not prev.strip() or prev.lstrip().startswith(">"):
                start -= 1
            else:
                break
        position = sum(len(lines[i]) for i in range(start)) + start
        if position < cut:
            cut = position

    stripped = text[:cut].strip()
    return stripped or text.strip()
