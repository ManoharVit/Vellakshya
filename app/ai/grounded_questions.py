"""Select text that explicitly supports a question's requested relationship."""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Iterable
from decimal import Decimal

from app.ai.grounded_layout import Passage

_FAQ_PREFIX = re.compile(r"^(?:Q:|Question:)\s*", re.I)
_FAQ_FILLER = re.compile(r"\bwhat (?:should|can|do) (?:i|we) do if\b", re.I)
_FUNCTION_WORDS = frozenset({"a", "an", "the"})
_DURATION_QUESTION = re.compile(
    r"how long (?:does (.+?)(?:\s+(usually|typically))?\s+last|is (?:the )?(.+?)(?: section)?)",
    re.I,
)
_DURATION_VALUE = re.compile(
    r"\d+(?:\.\d+)?(?:\s*(?:-|–|—|to)\s*\d+(?:\.\d+)?)?\s*"
    r"(?:seconds?|secs?|minutes?|mins?|hours?|hrs?|days?|weeks?|months?|years?)\b",
    re.I,
)
_DEADLINE_QUESTION = re.compile(
    r"how many (seconds?|minutes?|hours?|days?|weeks?|months?|years?) after (.+?) "
    r"(?:must|should|do) (?:i|we|you) (?:have to )?(.+)",
    re.I,
)
_UNCONFIRMED = re.compile(
    r"\b(?:about|approximately|expected|proposed|tentative|unconfirmed|pending|subject to|"
    r"may be|if|unless|except|only when)\b",
    re.I,
)
_BLOCKED_FAQ_ANSWER = re.compile(
    r"^(?:see|refer to|this is not (?:stated|available)|not (?:stated|available)|unknown)\b",
    re.I,
)
_SUPERLATIVE_QUESTION = re.compile(
    r"which (.+?) (?:has|carries) (?:the )?highest (\w+)"
    r"(?:,? and what is (?:that|the) \2)?",
    re.I,
)
_PERFORMER_QUESTION = re.compile(r"who (conducts|performs) (?:the )?(.+)", re.I)
_SCORE_QUESTION = re.compile(
    r"what score can (?:i|we|you) (?:get|earn) if (?:i|we|you) use (.+?) during (?:the )?(.+)",
    re.I,
)
_NOTIFICATION_QUESTION = re.compile(r"what (.+?) score triggers (.+?) notification", re.I)
_TABLE_QUESTION = re.compile(r"what is (?:the )?(.+?) for (.+)", re.I)
_PERCENT = r"\d+(?:\.\d+)?%"
_PERCENT_RANGE = r"~?\d+(?:\.\d+)?(?:\s*(?:-|–|—|to)\s*\d+(?:\.\d+)?)?%"
_SCORE_ASSERTION = re.compile(
    rf"(?:^|[.!?]\s+)(?P<tool>[\w /-]+) help (?:gets|earns) (?P<value>{_PERCENT_RANGE})"
    r"(?: of (?:the )?total(?: score)?)?(?=[.!?]|$)",
    re.I,
)
_ACTIVITY_HEADERS = {("section",), ("activity",), ("task",), ("stage",)}


def _tokens(text: str) -> tuple[str, ...]:
    return tuple(
        token for token in re.findall(r"\w+", text.casefold()) if token not in _FUNCTION_WORDS
    )


def _faq_key(text: str) -> tuple[str, ...]:
    return _tokens(_FAQ_FILLER.sub("what if", _FAQ_PREFIX.sub("", text)))


def _unique_value(matches: Iterable[tuple[str, Passage]]) -> list[Passage]:
    choices: dict[str, list[Passage]] = defaultdict(list)
    for value, passage in matches:
        choices[" ".join(value.casefold().split())].append(passage)
    return next(iter(choices.values())) if len(choices) == 1 else []


def _faq(question: str, passages: list[Passage]) -> list[Passage]:
    key = _faq_key(question)
    return _unique_value(
        (passage.text, passage)
        for passage in passages
        if _FAQ_PREFIX.match(passage.heading)
        and _faq_key(passage.heading) == key
        and not _BLOCKED_FAQ_ANSWER.match(passage.text)
    )


def _duration(question: str, passages: list[Passage]) -> list[Passage]:
    match = _DURATION_QUESTION.fullmatch(question)
    if not match:
        return []
    prose_subject, typical, label = match.groups()
    subject = _tokens(prose_subject or label)
    if not subject:
        return []
    if label is not None:
        return _unique_value(
            (cell.text, passage)
            for passage in passages
            if any(
                _tokens(candidate.text) == subject
                and _tokens(candidate.header) in _ACTIVITY_HEADERS
                for candidate in passage.cells
            )
            for cell in passage.cells
            if _tokens(cell.header) in {("time",), ("duration",), ("length",)}
            and _DURATION_VALUE.fullmatch(cell.text)
        )
    subject_words = r"\s+".join(
        re.escape(word) + "s?" if not word.endswith("s") else re.escape(word) for word in subject
    )
    qualifier = (
        r"(?:usually|typically|generally)\s+" if typical else r"(?:(?:usually|typically)\s+)?"
    )
    assertion = re.compile(
        rf"^(?:the\s+)?{subject_words}\s+{qualifier}lasts?\s+(?P<duration>{_DURATION_VALUE.pattern})",
        re.I,
    )
    return _unique_value(
        (asserted["duration"], passage)
        for passage in passages
        if not passage.cells and (asserted := assertion.match(passage.text))
    )


def _deadline(question: str, passages: list[Passage]) -> list[Passage]:
    match = _DEADLINE_QUESTION.fullmatch(question)
    if not match:
        return []
    unit, event, action = match.groups()
    event_words = " ".join(_tokens(event))
    action_words = " ".join(_tokens(action))
    if not event_words or not action_words:
        return []
    assertion = re.compile(
        rf"\b(?:must|shall|required to) {re.escape(action_words)} within "
        rf"(?P<duration>\d+ {unit.rstrip('s')}s?) (?:of|after) {re.escape(event_words)}$",
        re.I,
    )
    return _unique_value(
        (asserted["duration"], passage)
        for passage in passages
        if not passage.cells
        and not _UNCONFIRMED.search(passage.text)
        and (
            asserted := assertion.search(
                " ".join(
                    word for word in _tokens(passage.text) if word not in {"my", "your", "our"}
                )
            )
        )
    )


def _superlative(question: str, passages: list[Passage]) -> list[Passage]:
    match = _SUPERLATIVE_QUESTION.fullmatch(question)
    if not match:
        return []
    category, measure = match.groups()
    category_words = _tokens(category)
    if not category_words:
        return []
    measure = measure.casefold()
    values_by_label: dict[str, set[Decimal]] = defaultdict(set)
    for passage in passages:
        cells = {cell.header.casefold(): cell.text for cell in passage.cells}
        label = cells.get(category.casefold()) or cells.get(category_words[-1])
        if label and (value := cells.get(measure)) and re.fullmatch(_PERCENT, value):
            values_by_label[label.casefold()].add(Decimal(value.removesuffix("%")))
    if not values_by_label or any(len(values) != 1 for values in values_by_label.values()):
        return []
    max_value = max(max(values) for values in values_by_label.values())
    winners = [label for label, values in values_by_label.items() if max_value in values]
    if len(winners) != 1:
        return []
    assertion = re.compile(
        rf"^(?:the\s+)?(?P<label>[^.!?]+?) (?:carries|has) the highest {re.escape(measure)} "
        rf"at (?P<value>{_PERCENT})[.]$",
        re.I,
    )
    return _unique_value(
        (f"{evidence['label']} {evidence['value']}", passage)
        for passage in passages
        if not passage.cells
        and (evidence := assertion.fullmatch(passage.text))
        and evidence["label"].casefold() == winners[0]
        and Decimal(evidence["value"].removesuffix("%")) == max_value
    )


def _performer(question: str, passages: list[Passage]) -> list[Passage]:
    match = _PERFORMER_QUESTION.fullmatch(question)
    if not match:
        return []
    verb, activity = match.groups()
    activity_words = _tokens(activity)
    if not activity_words:
        return []
    subject = " ".join(activity_words)
    stem = subject.removesuffix("s")
    past = {"conducts": "conducted", "performs": "performed"}[verb.casefold()]
    assertion = re.compile(
        rf"^(?:the )?(?:{re.escape(subject)} (?:is|are) {past} by|"
        rf"{re.escape(stem)}(?:er|or)s? (?:is|are)) (?P<actor>[^.!?]+)",
        re.I,
    )
    return _unique_value(
        (evidence["actor"], passage)
        for passage in passages
        if not passage.cells
        and not _UNCONFIRMED.search(passage.text)
        and (evidence := assertion.match(passage.text))
        and not re.match(r"(?:not|unknown|unconfirmed|to be)\b", evidence["actor"], re.I)
    )


def _conditional_score(question: str, passages: list[Passage]) -> list[Passage]:
    match = _SCORE_QUESTION.fullmatch(question)
    if not match:
        return []
    tool, activity = match.groups()
    tool_words = set(_tokens(tool)) - {"tool", "tools"}
    activity_words = _tokens(activity)
    if not tool_words or not activity_words:
        return []
    return _unique_value(
        (evidence["value"], passage)
        for passage in passages
        if any(
            _tokens(cell.header) in _ACTIVITY_HEADERS and _tokens(cell.text) == activity_words
            for cell in passage.cells
        )
        for cell in passage.cells
        for evidence in _SCORE_ASSERTION.finditer(cell.text)
        if tool_words.issubset(_tokens(evidence["tool"]))
    )


def _notice_threshold(question: str, passages: list[Passage]) -> list[Passage]:
    match = _NOTIFICATION_QUESTION.fullmatch(question)
    if not match:
        return []
    exam, result = (" ".join(_tokens(field)) for field in match.groups())
    if not exam or not result:
        return []
    assertion = re.compile(
        rf"\b{re.escape(exam)} scores?\b.*?\b(?:candidates|applicants) scoring "
        rf"(?P<value>(?:above|at least|below|at most) {_PERCENT}) will be (?:informed|notified) "
        rf"of (?:their )?{re.escape(result)}[.]$",
        re.I,
    )
    return _unique_value(
        (evidence["value"], passage)
        for passage in passages
        if not passage.cells
        and not _UNCONFIRMED.search(passage.text)
        and (evidence := assertion.search(passage.text))
    )


def _table_value(question: str, passages: list[Passage]) -> list[Passage]:
    match = _TABLE_QUESTION.fullmatch(question)
    if not match:
        return []
    measure, label = (_tokens(field) for field in match.groups())
    if not measure or not label:
        return []
    return _unique_value(
        (f"{cell.header}: {cell.text}", passage)
        for passage in passages
        if passage.cells and _tokens(passage.cells[0].text) == label
        for cell in passage.cells[1:]
        if measure in {_tokens(cell.header), _tokens(cell.header.partition("(")[0])}
        and not _BLOCKED_FAQ_ANSWER.match(cell.text)
        and not _UNCONFIRMED.search(cell.text)
    )


def explicit_question_evidence(question: str, passages: list[Passage]) -> list[Passage]:
    eligible = [passage for passage in passages if not passage.in_example]
    return (
        _faq(question, eligible)
        or _duration(question, eligible)
        or _deadline(question, eligible)
        or _superlative(question, eligible)
        or _performer(question, eligible)
        or _conditional_score(question, eligible)
        or _notice_threshold(question, eligible)
        or _table_value(question, eligible)
    )
