"""Is this ticket only a policy question? A conservative, deterministic intake rule.

A policy answer must never stand in for a business action, a clarification, or an
incident report. So the rule needs positive evidence. Every sentence must be a
question or a greeting, so a stated problem or a hedged request ("I was hoping
for a refund.") keeps the ticket off this path. Every question must take a
general policy form (what, when, how, which, who, whether something is allowed
or happens), must name a policy topic, and must not describe a live problem: a
"why" question, a present symptom ("down", "stopped", "not working", "right
now") or the customer's own access or service. No sentence may ask for an action
or point at a specific record. Anything else stays on the business,
clarification, incident or handoff paths.

The rule is wording-sensitive by design. Policy cases in the evaluation must be
written as generic questions; this is a recorded limit (ADR 0013 section 12).
"""

from __future__ import annotations

import re
import unicodedata
from typing import Any

_VERBS = (
    r"(?:refund|cancel|stop|terminate|end|close|credit|reimburse|return|reverse|downgrade"
    r"|upgrade|remove|delete|unsubscribe|pause|charge|bill|fix|resolve|send|issue|process"
    r"|schedule|investigate|escalate|compensate|waive|void|undo|change|switch|transfer)"
)
_ACTION = [
    re.compile(rf"^(?:please |kindly |pls |just )?(?:go ahead and )?{_VERBS}\w*\b"),
    re.compile(rf"\b(?:please|kindly|pls)\b[^?.!]{{0,60}}\b{_VERBS}\w*"),
    re.compile(
        rf"\b(?:can|could|would|will|won't) (?:you|someone|anyone|support)\b"
        rf"[^?.!]{{0,40}}\b{_VERBS}"
    ),
    re.compile(
        r"\b(?:i|we)(?:'d| would| do| really)? (?:want|wish|need|demand|expect|request|insist"
        r"|like to|am asking|are asking|have asked|asked)\b"
    ),
    re.compile(r"\b(?:i|we)'(?:d|m) (?:like|asking|requesting|demanding)\b"),
    re.compile(r"\bmoney back\b|\bgo ahead\b|\bmake sure\b|\bhelp (?:me|us) \w+"),
    re.compile(
        r"\b(?:can|could|may|might|do|will|would|should) (?:i|we) (?:still |also )?"
        r"(?:get|have|receive|obtain|claim)(?: (?:a|an|my|our|the|some|any|back))?(?: \w+)?"
        r" (?:refund|credit|money|compensation|reimbursement|discount|waiver|back)\b"
    ),
    re.compile(
        r"\b(?:can|could|may|might|will|would|should) (?:i|we) (?:still |also )?be "
        r"(?:refunded|credited|compensated|reimbursed|paid back|given|issued)\b"
    ),
    re.compile(r"\b(?:for|to) (?:me|us)\b|\b(?:possible|able) (?:to|for) (?:me|us)\b"),
    re.compile(
        r"\b(?:i|we) (?:was|were|got|have been|am|are|been|keep getting|keep being) "
        r"(?:\w+ )?(?:charged|billed|double[- ]?charged|overcharged|refused|locked|debited)"
    ),
    re.compile(r"\b(?:was|were|have|has) (?:i|we) (?:been )?(?:\w+ )?(?:charged|billed|debited)"),
    re.compile(
        r"\b(?:charged|billed) (?:me|us|twice|two times|double)\b"
        r"|\b(?:two|double|duplicate) charges? (?:on|for|to) (?:my|our)\b"
    ),
]
_THINGS = (
    r"(?:account|subscription|plan|invoice|payment|charge|card|order|bill|refund|ticket"
    r"|workspace|seat|license|licence|renewal|transaction|api|service|outage|request"
    r"|access|login|dashboard|integration|site|app)"
)
_RECORD = [
    re.compile(rf"\b(?:my|our|mine|ours)\s+(?:[\w-]+\s+){{0,2}}?{_THINGS}s?\b"),
    re.compile(
        r"\b(?:this|that|these|those|the|last|yesterday's|today's|second|first|other)"
        r"(?: (?:second|first|other|last|latest|recent|duplicate))? "
        r"(?:charge|payment|invoice|refund|bill|transaction|outage|incident)s?\b"
    ),
    re.compile(r"\binv-?\d+|\$|\b\d{3,}\b|\b\d{1,2}:\d{2}\b|\b[0-9a-f]{8}-[0-9a-f]{4}-"),
]


_GREETING = re.compile(
    r"^(?:hi|hello|hey|dear [a-z ]{1,30}|good (?:morning|afternoon|evening)|thanks|thank you"
    r"|many thanks|thanks in advance|cheers|regards|best|best regards|kind regards)"
    r"(?: there| team| all| everyone| support)?[ ,!.]*$"
)
_TOPIC = re.compile(
    r"\b(?:refund\w*|cancel\w*|subscri\w*|plan|plans|renew\w*|invoice\w*|billing|billed"
    r"|charge[sd]?|payment\w*|credit\w*|compensat\w*|incident\w*|outage\w*|downtime"
    r"|failure\w*|sla|policy|policies|data|retention|export\w*|access|period|term|terms"
    r"|support|ticket\w*|handoff|escalat\w*)\b"
)


# A question must open like a general policy question. "Why" asks about something
# that happened, so it is not one of these forms.
_LEAD = re.compile(r"^(?:(?:and|also|so|but|then|quick question|one more thing)[,:]?\s+)+")
_POLICY_FORM = re.compile(
    r"^(?:what|when|whenever|how|which|who|whom|where|if|in what|under what|do|does|is|are|can"
    r"|could"
    r"|may|will|would|should|must|has|have)\b"
)
_NOW = re.compile(
    r"^why\b|\b(?:right now|currently|at the moment|today|this morning|this afternoon"
    r"|tonight|since (?:yesterday|this|last|\d))\b"
    r"|\bstill (?:there|here|available|active|exists?|working|open|on|valid|charged|billed)\b"
)
_SYMPTOM = re.compile(
    r"\b(?:is|are|was|were|has been|have been|keeps?|kept|seems?|went|go(?:es)?|still)"
    r" (?:\w+ ){0,2}(?:down|offline|broken|failing|unavailable|slow|stuck|blocked|locked|gone"
    r"|not working|unreachable|erroring)\b"
    r"|\b(?:has|have|had) (?:\w+ ){0,2}(?:stopped|failed|broken|crashed|disappeared"
    r"|vanished|been (?:cut|suspended|removed|disabled))\b"
    r"|\b(?:stopped working|isn't working|aren't working|doesn't work|don't work"
    r"|not working|can't (?:log|sign|access|reach|connect|use|see|open)"
    r"|cannot (?:log|sign|access|reach|connect|use|see|open)|unable to|won't (?:load|open|work))\b"
)
# Asking when service returns is asking about an incident, not about a policy. A
# condition never makes this hypothetical.
_RECOVERY = re.compile(
    r"\b(?:back (?:up|online|on|working|to normal)|restored|fixed|working again|up again"
    r"|come back|be back|is back|are back|recover(?:ed|s)?)\b"
)
# "and"/"or"/"but" or a semicolon starting a new question: each coordinated
# question is judged on its own, so one cannot lend its policy subject to another.
# A condition ("... or if the API is down") stays with its question.
_COORDINATED = re.compile(
    r";|,?\s+\b(?:and|or|but)\s+(?=(?:what|when|how|which|who|whom|where|why|is|are|was|were"
    r"|do|does|did|can|could|will|would|should|must|may|has|have)\b)"
)
# A condition attaches a symptom to a separate policy question. Without one, the
# symptom is about the service as it is now.
_CONDITIONAL = re.compile(r"\b(?:if|whenever|in case|during|when)\b")
# Main clauses that ask about the state of things, not about a policy.
_STATUS_FRAME = re.compile(
    r"\b(?:know\w*|tell\w*|told|check\w*|ask\w*|see|seen|wonder\w*|sure|certain|confirm\w*"
    r"|find out|aware|hear\w*|said|updat\w*|notif\w*|investigat\w*|let (?:me|us) know"
    r"|any news|any word)\b"
)
# Positive evidence that a main clause asks about a rule: what is owed, paid or
# handled. Service names such as "billing" or "support" are not rules, so they do
# not count; a main clause without one of these is treated as a status question.
_POLICY_SUBJECT = re.compile(
    r"\b(?:refund\w*|cancel\w*|subscri\w*|plans?|renew\w*|invoice\w*|charge[sd]?|payment\w*"
    r"|credit\w*|compensat\w*|sla|polic(?:y|ies)|retention|export\w*|period|terms?"
    r"|escalat\w*|handoff|handl\w*|happen\w*|responsib\w*|appl(?:y|ies)|owed|eligib\w*)\b"
)
_PAST = re.compile(r"\b(?:did|was|were|went|had|has been|have been|yesterday|ago|last)\b")


def _policy_main(text: str) -> bool:
    """Does this main clause ask a general policy question in its own right?"""
    main = _LEAD.sub("", text.strip())
    return (
        bool(_POLICY_FORM.match(main))
        and bool(_POLICY_SUBJECT.search(main))
        and not _STATUS_FRAME.search(main)
    )


def _hypothetical(question: str, start: int, end: int) -> bool:
    """Is the symptom at [start, end) part of a condition on a separate policy question?

    Leading: "If billing is down, who handles it?" The condition opens the question
    and a separate policy question follows its comma. Trailing: "Are credits paid
    if billing is down for an hour?" The part of the same clause before the
    condition is itself a general policy question: it opens like one and names a
    rule, not just a service. Text before a comma, or an earlier coordinated
    question, cannot lend it a rule. A status question such as "Do we know if
    billing is down?" or "Is anyone checking if billing is down?" has no such main
    clause, so its symptom is live. The past tense always means a real event.
    """
    clause = re.split(r"[,;:]", question[:start])[-1]
    markers = list(_CONDITIONAL.finditer(clause))
    if not markers or _PAST.search(clause) or _PAST.search(question[start:end]):
        return False
    # Only the clause holding the condition can be its main clause; text before a
    # comma belongs to another clause or question.
    main = _LEAD.sub("", clause[: markers[-1].start()].strip())
    if main == "":
        rest = re.split(r"[,;:]", question[end:], maxsplit=1)
        return len(rest) == 2 and _policy_main(rest[1])
    return _policy_main(main)


def _live_problem(question: str) -> bool:
    """A question about something happening now, rather than about the policy.

    A present-tense symptom in a condition attached to a separate policy question
    ("are credits paid when the API is down?", "if billing is down, who handles
    it?") is a hypothetical and does not count. "Why", "whether", a status question
    ("do we know if ..."), asking when service returns, the past tense, and words
    like "right now" all mean a real event. Recovery wording counts even inside a
    condition. The caller passes one coordinated question at a time.
    """
    if _NOW.search(question) or _RECOVERY.search(question):
        return True
    return any(
        not _hypothetical(question, match.start(), match.end())
        for match in _SYMPTOM.finditer(question)
    )


def _sentences(messages: list[dict[str, Any]]) -> list[str]:
    found: list[str] = []
    for item in messages:
        text = unicodedata.normalize("NFKC", str(item.get("body") or "")).lower()
        text = text.replace("’", "'").replace("‘", "'")
        for part in re.split(r"(?<=[.?!])\s+|\n+", text):
            part = re.sub(r"\s+", " ", part).strip()
            if part:
                found.append(part)
    return found


def policy_only(messages: list[dict[str, Any]]) -> tuple[bool, str]:
    """(True, "policy_question") only with positive evidence; otherwise the reason."""
    sentences = _sentences(messages)
    if any(pattern.search(line) for line in sentences for pattern in _ACTION):
        return False, "action_request"
    if any(pattern.search(line) for line in sentences for pattern in _RECORD):
        return False, "specific_record"
    questions = [_LEAD.sub("", line) for line in sentences if line.endswith("?")]
    if not questions:
        return False, "no_question"
    if any(not line.endswith("?") and not _GREETING.match(line) for line in sentences):
        return False, "statement_present"
    if any(_live_problem(part) for line in questions for part in _COORDINATED.split(line)):
        return False, "live_problem"
    if any(not _POLICY_FORM.match(line) for line in questions):
        return False, "not_a_policy_form"
    if any(not _TOPIC.search(line) for line in questions):
        return False, "off_topic"
    return True, "policy_question"
