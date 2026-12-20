"""Redact a support-bundle value kept under a credential name the shared table does not list.

The shared redaction reads a credential under a name its table lists, matched by
equality, and ``diagnostics._EXTRA_REDACTIONS`` adds a fixed header list. A bundle is
meant for a public issue, so :func:`redact_names` also redacts the value of:

- an ``X-...`` header whose name ends in a credential word, such as ``X-Acme-Key``;
- an ``env``, ``headers`` or ``*_headers`` (``http_headers``) object, as an MCP
  server's settings write it;
- an upper-case name with a credential suffix, such as ``ACME_CLIENT_KEY`` or
  ``_ACME_TOKEN``, set with ``=``, ``:``, ``:=``, ``::=``, ``?=``, ``+=`` or ``=>``
  (``==`` compares when a blank, a quote, another ``=`` or the line end follows it);
- a quoted member named ``passphrase`` or ending in ``_token``, ``_secret``,
  ``_password`` or ``_passwd``, such as ``"bot_token"`` or ``b'bot_token'``;
- the ``key=`` URL parameter after ``?``, ``&`` or ``;`` (so also after ``&amp;``,
  ``&#38;`` or ``&#x26;``), or after ``x26`` or ``u0026`` (``\\x26``, ``\\u0026``).

A quoted name is read whole, to the next quote of its kind on its line, and only its
suffix (and a header's ``X-``) is tested, so a blank or an escape in it does not hide it.
The rules then read again, taking no name that holds a quote and a separator, so a member
inside a quoted span of the other quote kind is found too. A header or a member is set
with ``:``, ``=`` or ``=>``; a quoted name may close a subscript before a separator
other than ``:`` (``os.environ["ACME_TOKEN"] = ...``). A blank may be an escaped tab,
and around a quoted name's separator a line break, raw or escaped, may come, so its value
can be on the next line.
Every rule, and every rule of ``_EXTRA_REDACTIONS`` the caller passes, reads the text as
written, and all their values are replaced together.

A value starts after the separator and the blanks. After a quoted name, a value that is
one clear item is replaced alone: a string, not empty, with no quote or backslash, or a
bare number, ``null``, ``true`` or ``false`` (``None``, ``True``, ``False``). It is one
item when blanks, commas and closing brackets alone follow it to its line end (raw or
escaped) or the text end and no line continues it (as YAML folds a scalar: the next line
that is not blank continues it unless, past its blanks, it starts a member, a bracket, a
time, a date or the line of ``=``; a member is a quoted name, its quotes raw or escaped,
then a ``:`` and a blank, a line break or the text end, and a line any other quote leads
continues it), or when its name, in ``"`` it does not escape, is a member of the JSON its
line holds from its first ``{`` or ``[``.
Any other value, under any name, is replaced to the end of its log record: up to the next
line that starts a record (:func:`starts_record`: past any colour codes, a time, a date, a
``[LEVEL]`` tag, a kiro-cli JSON event or the line of ``=`` that opens a crash report), or
to the end of the text. So is a value a rule of ``_EXTRA_REDACTIONS`` takes when only
blanks, commas, semicolons or brackets follow it on its line and the next line that is not
blank is indented and continues it. After a quoted name, a replacement with no quotes of
its own is written in the name's quotes. An env or headers object is replaced from its
``{`` to its record end; one whose ``{`` ends its line, or an empty ``{}``, is not matched.
A ``key=`` value runs to the next blank, ``"`` or escaped ``"``, or the text end, whatever
it holds.

A bare ``null``, ``true`` or ``false`` (Python's ``None``, ``True`` or ``False``) stays
only as one clear item after a quoted name (a typed member); under an unquoted name (a
header line, an assignment) it is replaced. Every name rule keeps an earlier pass's tag
and a one-line value the shared classifier reads whole as an Identifier, such as an AWS
access key ID, except a URL (``url.structure``, ``commit.permalink``) and a Git object
name (``git.object_name``).
Inside a longer replaced value, such an Identifier that is the whole of a quoted string
stays and the parts around it are replaced, as the shared redaction never redacts one.
A rule of ``_EXTRA_REDACTIONS`` or ``key=`` keeps none of them, nor does a value that
overlaps one of their matches. The count is of the values replaced; a value that still
holds an earlier pass's tag (``Bearer [REDACTED: credential]``) is replaced but not counted.
"""

from __future__ import annotations

import json
import re

_TAG = "[REDACTED"
_REPLACEMENT = "[REDACTED]"
_QUOTES = "\"'"
_KEPT_LITERALS = frozenset({"null", "true", "false", "None", "True", "False"})
_TAG_ONLY = re.compile(r"\[REDACTED[^\[\]\n]*\]")
_URL_RULES = frozenset({"url.structure", "commit.permalink"})  # whole-URL rows; see _keeps
#: A quote after 0, 1, 3 or 7 backslashes opens a string 0 to 3 serialisations deep.
_MAX_ESCAPES = 7


def _identifiers(value: str) -> list[tuple[int, int]]:
    """Where the shared classifier reads an Identifier in *value* that a name rule keeps."""
    # Deferred: the package builds its rule table on first use (see its docstring).
    from kiro_crew.security.redaction_structured import IDENTIFIER, redact
    from kiro_crew.security.redaction_structured.model import LABEL_BEATS_RULES

    # A row in LABEL_BEATS_RULES reads only an alphabet and a length, and a credential
    # label beats it; every rule here read such a label, and under one a URL is the secret.
    beaten = LABEL_BEATS_RULES | _URL_RULES
    return [
        (s, e) for s, e, rule, tier in redact(value)[1] if tier == IDENTIFIER and rule not in beaten
    ]


def _keeps(value: str) -> bool:
    """Whether a value stays as written: an empty one, an earlier pass's tag, or a
    one-line Identifier (see the module docstring)."""
    if not value or _TAG_ONLY.fullmatch(value):
        return True
    if "\n" in value:
        return False  # not one Identifier, so the classifier is not asked
    return (0, len(value)) in _identifiers(value)


class _Redactor:
    """Collects the replacements the rules find in one text, and counts them. A value may
    be added inside or across one added before: values that overlap are replaced as one."""

    def __init__(self, text: str) -> None:
        self.text = text
        #: ``(start, -end, quote, forced)``; *forced* marks a :meth:`span`.
        self._spans: list[tuple[int, int, str, bool]] = []

    def value(self, start: int, end: int, quote: str = "") -> None:
        """Replace ``text[start:end]``, inside *quote* when the value had none of its own."""
        if not _keeps(self.text[start:end]):
            self._spans.append((start, -end, quote, False))

    def span(self, start: int, end: int) -> None:
        """Replace ``text[start:end]`` whatever it holds."""
        self._spans.append((start, -end, "", True))

    def _merged(self) -> list[tuple[int, int, str, bool]]:
        merged: list[tuple[int, int, str, bool]] = []
        for start, neg_end, quote, forced in sorted(self._spans):
            if merged and start < merged[-1][1]:
                last = merged[-1]
                merged[-1] = (last[0], max(last[1], -neg_end), last[2], last[3] or forced)
                continue
            merged.append((start, -neg_end, quote, forced))
        return merged

    def _kept(self, start: int, end: int) -> list[tuple[int, int]]:
        """The Identifiers in ``text[start:end]`` that stay, each the whole of a quoted
        string. With no quote in the span, the only such string is the whole value, which
        :func:`_keeps` already read."""
        text = self.text
        if not any(q in text[start:end] for q in _QUOTES):
            return []
        kept = []
        for s, e in _identifiers(text[start:end]):
            s, e = s + start, e + start
            quote = text[s - 1] if s else ""
            if quote not in ('"', "'"):
                continue
            before = text[max(0, s - 1 - _MAX_ESCAPES) : s - 1]
            escapes = "\\" * (len(before) - len(before.rstrip("\\")))
            if text.startswith(escapes + quote, e):
                kept.append((s, e))
        return kept

    @property
    def count(self) -> int:
        return sum(_TAG not in self.text[start:end] for start, end, _, _ in self._merged())

    def result(self) -> str:
        parts: list[str] = []
        done = 0
        for start, end, quote, forced in self._merged():
            parts.append(self.text[done:start])
            # A span that a rule of _EXTRA_REDACTIONS or key= took a part of keeps nothing.
            kept = [] if forced else self._kept(start, end)
            if not kept:
                parts.append(quote + _REPLACEMENT + quote)
            at = start
            for s, e in kept:
                parts += [_REPLACEMENT] * (s > at) + [self.text[s:e]]
                at = e
            if kept and at < end:
                parts.append(_REPLACEMENT)
            done = end
        return "".join(parts) + self.text[done:]


#: A blank, or a tab escaped as a JSON string writes it (``\t``, ``\\t`` one string deeper).
_BLANK = rf"(?:[ \t]|\\{{1,{_MAX_ESCAPES}}}t)"
#: ``"env": {...}`` / ``'headers': {...}`` / ``http_headers = {...}``.
_CONFIG_OBJECT = re.compile(
    r"(?i)(?:(?<![\w-])|(?<=\\[nrt]))(?:env|(?:\w*_)?headers)"
    rf"\\{{0,{_MAX_ESCAPES}}}[\"']?{_BLANK}*[:=]{_BLANK}*\{{"
    rf"(?!(?:{_BLANK}|\\{{1,{_MAX_ESCAPES}}}[nr]|\r)*(?:\}}|\n|\Z))"
)
#: A ``key=`` parameter and its value (group ``v``), which ends at a blank, a ``"`` or the
#: backslashes before one; an earlier pass's tag in it is read whole.
_KEY_PARAM = re.compile(
    rf"(?i:(?:(?<=[?&;])|(?<=x26)|(?<=u0026))key)="
    rf"(?P<v>(?:{_TAG_ONLY.pattern}|[^\s\"\\]|(?>\\+)(?!\"))+)"
)


def _line_end(text: str, at: int) -> int:
    end = text.find("\n", at)
    return len(text) if end < 0 else end


def _json_end(text: str, at: int) -> int:
    """Where *at*'s line ends when it parses as JSON from its first ``{`` or ``[``, which
    comes before *at*; else 0."""
    start, end = text.rfind("\n", 0, at) + 1, _line_end(text, at)
    for i in (text.find(c, start, at) for c in "{["):
        try:
            if i >= 0:
                json.loads(text[i:end])
                return end
        except (ValueError, RecursionError):
            pass
    return 0


def _trimmed(text: str, at: int, end: int) -> int:
    """*end* less the whitespace before it, back to *at*."""
    return at + len(text[at:end].rstrip())


def _named(name: str, sep: str, flags: int = 0) -> re.Pattern[str]:
    """*name*, its optional closing quote (group ``nq``) and a subscript's ``]`` after it
    when a separator other than ``:`` follows, *sep* (group ``sep``) and blanks around
    it; around a quoted name's separator, line breaks too, raw or escaped."""
    breaks = rf"(?:\s|\\{{1,{_MAX_ESCAPES}}}[nrt])*"
    gap = rf"(?(nq){breaks}|{_BLANK}*)"
    return re.compile(
        rf"{name}(?:(?P<nq>\\{{0,{_MAX_ESCAPES}}}[\"'])(?:{_BLANK}*\](?={breaks}(?!:){sep}))?)?"
        rf"{gap}(?P<sep>{sep}){gap}",
        flags,
    )


#: A quoted header or member name starts outside a word or after ``\n``, ``\r``, ``\t``;
#: ``b'`` may lead.
_NAME_START = r"(?:(?<![\w-])|(?<=\\[nrt]))(?:[bBrRuU]{1,2}(?=\\?[\"']))?"
#: A character of an HTTP field name (RFC 9110 ``tchar``).
_TCHAR = r"[a-z0-9!#$%&'*+.^_`|~-]"
_CREDENTIAL_WORD = "(?:auth|authorization|key|token|secret|password|signature)"
#: A character of a quoted name (group ``q``). The whole reading takes any character but
#: the closing quote. The inner reading also refuses a quote that a separator follows, so
#: it takes no name that holds a member, and finds that member on its own.
_SPAN_CHAR = r"(?:(?!(?P=q))[^\r\n])"
_NAME_CHAR = rf"(?:(?!(?P=q)|[\"']{_BLANK}*(?::|=>|=(?!=)))[^\r\n])"


def _header(name_char: str) -> re.Pattern[str]:
    """An ``X-`` header name: quoted, read with *name_char*, or unquoted, in tchars.

    An unquoted name starts where a run of tchars does, and its ``X-`` is the last one
    after a punctuation tchar (``foo.X-Acme-Key``), taken atomically: each run is read
    once, whatever its length."""
    return _named(
        rf"(?:{_NAME_START}\\?(?P<q>[\"'])x-{name_char}*?"
        rf"{_CREDENTIAL_WORD}(?=\\{{0,7}}(?P=q))"
        rf"|(?:(?<!{_TCHAR})|(?<=\\[nrt]))(?>(?:{_TCHAR}*[!#$%&'*+.^`|~])?x-)"
        rf"{_TCHAR}*{_CREDENTIAL_WORD}(?!{_TCHAR}))",
        "(?:=>|=(?!=)|:)",
        re.IGNORECASE,
    )


def _member(name_char: str) -> re.Pattern[str]:
    """A quoted member name read with *name_char*."""
    return _named(
        _NAME_START + rf"\\?(?P<q>[\"'])(?:passphrase|{name_char}*"
        r"_(?:secret|password|passwd|token))(?=\\{0,7}(?P=q))",
        "(?:=>|=(?!=)|:)",
        re.IGNORECASE,
    )


#: ``==`` compares when a blank, a quote, another ``=`` or the line end follows it.
_COMPARES = rf"=(?:[ \t\r\n=\"']|\\{{1,{_MAX_ESCAPES}}}[\"'nrt]|$)"
_UPPER_CASE = _named(
    r"(?<![A-Z0-9_])\\?[\"']?_*[A-Z][A-Z0-9_]*"
    r"_(?:KEY|PASS|PASSWD|PASSWORD|PASSPHRASE|SECRET|TOKEN|CREDENTIALS?|AUTH)(?![A-Za-z0-9_])",
    rf"(?:=>|::=|[:?+]?=(?!{_COMPARES})|:)",
)
#: The name rules in order: the quoted names are read whole, then with the inner reading.
_NAME_RULES = (
    _header(_SPAN_CHAR),
    _UPPER_CASE,
    _member(_SPAN_CHAR),
    _header(_NAME_CHAR),
    _member(_NAME_CHAR),
)


#: A member at a line's start: a quoted name, both its quotes raw or after the same
#: backslashes (group ``mq``), blanks, a ``:``, then a blank, a line break (raw or escaped)
#: or the text end. The name holds no quote or backslash, so its run stops at the first.
_MEMBER_START = (
    rf"(?P<mq>\\{{0,{_MAX_ESCAPES}}}[\"'])[^\"'\\\r\n]*(?P=mq){_BLANK}*:"
    rf"(?:[ \t\r\n]|\\{{1,{_MAX_ESCAPES}}}[nrt]|\Z)"
)
#: After an item, past blanks, commas, semicolons and brackets, line breaks (raw or
#: escaped) and other white space: a line that continues it, as YAML folds a plain scalar,
#: unless a member, a bracket or what starts a record leads it. A line any other quote
#: leads, raw or escaped, continues it, as YAML folds a quoted scalar.
_BREAKS = (
    rf"(?>(?:{_BLANK}|[,;)\]}}{{\[])*)"
    rf"(?>(?:(?:\r\n?|\n|\\{{1,{_MAX_ESCAPES}}}[nr])(?:[^\S\r\n]|\\{{1,{_MAX_ESCAPES}}}t)*)+)"
    rf"(?![()\[\]{{}}]|{_MEMBER_START}|\d{{2}}:\d{{2}}:\d{{2}}[ \t,.]"
    r"|\d{4}-\d{2}-\d{2}[T ]|={72}\r?(?:\n|\Z))"
)
#: The same, for a line a blank leads (a folded header or YAML value): what continues a
#: value a rule of ``_EXTRA_REDACTIONS`` takes, which ends at its line end or token end.
_FOLDED = re.compile(_BREAKS + r"(?<=[^\S\r\n]|t)\S")
#: What may follow an item that is the whole value: blanks, commas and closing brackets to
#: the line end, raw or escaped, or the text end, and no line that continues it (one a
#: member, a bracket or a record start leads does not, see ``_BREAKS``).
_ITEM_END = re.compile(
    rf"(?!{_BREAKS}\S)(?:{_BLANK}|[,)\]}}])*(?:[\r\n]|\\{{1,{_MAX_ESCAPES}}}[nr]|$)"
)
#: One clear item: a string with no quote or backslash in it (group ``s``), or a bare
#: number, ``null``, ``true`` or ``false``, also Python's ``None``, ``True`` or ``False``
#: (group ``b``).
_CLEAR = re.compile(
    r"(?P<q>\\*[\"'])(?P<s>[^\"'\\\r\n]*)(?P=q)"
    rf"|(?P<b>-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?|{'|'.join(sorted(_KEPT_LITERALS))})"
)
#: Colour codes at a line's start, with their ESC or without it (the scrub removes it).
_COLOUR = re.compile(r"^(?:\x1b?\[[0-9;]*m)+")
#: A gateway.log time of day, a kiro-chat.log ``[LEVEL]`` tag, or the line of 72 ``=``
#: that opens a crash.log report.
_RECORD_LEAD = re.compile(r"\d{2}:\d{2}:\d{2}[ \t,.]|\[[A-Z]+\] |={72}\r?\Z")


def starts_record(line: str) -> bool:
    """Whether *line*, one line of a log with or without its ``\\n``, starts a log record."""
    # Imported here: diagnostics imports this module.
    from kiro_crew.diagnostics import _record_timestamp

    line = _COLOUR.sub("", line.removesuffix("\n"), count=1)
    return bool(_RECORD_LEAD.match(line)) or _record_timestamp(line) is not None


def _record_end(text: str, at: int) -> int:
    """The line break before the next line that starts a log record, or the text end."""
    end = _line_end(text, at)
    while end < len(text):
        after = _line_end(text, end + 1)
        if starts_record(text[end + 1 : after]):
            break
        end = after
    return end


def _named_pass(text: str, rule: re.Pattern[str], redactor: _Redactor) -> None:
    """Add one rule's values to *redactor*; a name whose value starts in one already
    taken is passed over."""
    done = json_end = 0  # json_end: where the last line read as JSON ends
    for m in rule.finditer(text):
        at = m.end()
        if at <= done:
            continue
        quote = m["nq"] or ""
        clear = _CLEAR.match(text, at) if quote else None
        if clear and not _ITEM_END.match(text, clear.end()):
            # Each line is read once: after one that is not JSON, its record end is taken.
            if quote == '"' and m.start() >= json_end:
                json_end = _json_end(text, m.start())
            clear = clear if quote == '"' and at < json_end else None
        if clear and (clear["s"] or clear["b"]):
            # A string keeps its own quotes; a bare item is written in the name's. A bare
            # literal here is a typed member's, which stays.
            if clear["b"] not in _KEPT_LITERALS:
                item = "s" if clear["b"] is None else "b"
                redactor.value(*clear.span(item), "" if item == "s" else quote)
            done = clear.end()
            continue
        done = _record_end(text, at)
        redactor.value(at, _trimmed(text, at, done), quote)


#: The caller's ``(pattern, replacement)`` rules, ``diagnostics._EXTRA_REDACTIONS``.
_Rules = tuple[tuple[re.Pattern[str], str], ...]


def _shared_spans(text: str, extra: _Rules) -> list[tuple[int, int]]:
    """Where :func:`diagnostics._scrub` replaces *text* with the rules *extra*. A rule there
    reads the text the rules before it wrote, so here it passes over a match that starts
    in a span an earlier rule took and searches again from that span's end."""
    taken: list[tuple[int, int]] = []
    for pattern, _ in extra:
        found: list[tuple[int, int]] = []
        k = at = 0
        while (m := pattern.search(text, at)) is not None:
            while k < len(taken) and taken[k][1] <= m.start():
                k += 1
            if k < len(taken) and taken[k][0] <= m.start():
                at = taken[k][1]
                continue
            found.append((m.end(1) if pattern.groups else m.start(), m.end()))
            at = max(m.end(), m.start() + 1)
        merged: list[tuple[int, int]] = []
        for start, end in sorted(taken + found):
            if merged and start < merged[-1][1]:
                merged[-1] = (merged[-1][0], max(merged[-1][1], end))
            else:
                merged.append((start, end))
        taken = merged
    return taken


def redact_names(text: str, extra: _Rules = ()) -> tuple[str, int]:
    """Apply the rules in the module docstring and *extra*; return ``(clean, values redacted)``.

    *extra* are the caller's rules (``diagnostics._EXTRA_REDACTIONS``): each match, past
    its first group when it has one, is replaced whatever it holds. Every rule reads the
    text as given, so a replacement to a record end cannot remove a name that
    another rule reads with its value on a later line."""
    redactor = _Redactor(text)
    done = 0
    for start, end in _shared_spans(text, extra):
        if end >= done and _FOLDED.match(text, end):
            done = _record_end(text, end)
            end = _trimmed(text, end, done)
        redactor.span(start, end)
    done = 0
    for m in _CONFIG_OBJECT.finditer(text):
        if m.start() < done:
            continue
        done = _record_end(text, m.end())
        redactor.value(m.end(), _trimmed(text, m.end(), done))
    for rule in _NAME_RULES:
        _named_pass(text, rule, redactor)
    for m in _KEY_PARAM.finditer(text):
        redactor.span(*m.span("v"))
    return redactor.result(), redactor.count
