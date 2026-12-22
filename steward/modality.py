"""The work arrangement a message states for a job: remote, hybrid, or onsite."""
from __future__ import annotations

import re

_HYBRID = re.compile(r"\bhybrid\b|\bh[ií]brid[oa]\b", re.I)
_REMOTE = re.compile(r"\bremote(?:ly)?\b|\bremot[oa]\b|\bwfh\b|\bwork(?:ing)? from home\b|\bhome[- ]office\b", re.I)
_ONSITE = re.compile(r"\bon-?\s?site\b|\bpresencial\b|\bin[- ]office\b|\bwfo\b|\bwork(?:ing)? from (?:the )?office\b", re.I)
# "3 days onsite", "2-3 days a week in the office", "3 días presencial": part of the week there is hybrid.
_SOME_DAYS = re.compile(r"\b[1-4]\s*(?:(?:-|to|a|or)\s*[2-4]\s*)?(?:days?|d[ií]as?)\b[^.\n]{0,25}?"
                        r"\b(?:on-?\s?site|wfo|(?:in|from|at)[- ](?:the )?office|presencial(?:es)?|en (?:la )?oficina)\b", re.I)
# Not about where the job is done: "no remote", "remote interview", "remote support", "on-site interview".
_NOISE = re.compile(
    r"\b(?:no|not|non|isn't|without|sin)[- ](?:a |an |fully |100% )?(?:remot\w+|hybrid|on-?\s?site)\b"
    r"|\b(?:remote|on-?\s?site|hybrid|in[- ]office)[- ](?:(?!work)\w+ )?(?:interviews?|calls?|meetings?|support|access|desktop|server|"
    r"repositor(?:y|ies)|sensing|monitoring|control|cloud|environments?|infrastructure|systems?|devices?)\b", re.I)


def modality_in(text: str | None) -> str:
    """remote, hybrid, onsite, or "" when the text does not say, or says both remote and onsite."""
    text = text or ""
    if _SOME_DAYS.search(text):
        return "hybrid"
    text = _NOISE.sub(" ", text)
    if _HYBRID.search(text):
        return "hybrid"
    remote, onsite = bool(_REMOTE.search(text)), bool(_ONSITE.search(text))
    return "" if remote == onsite else "remote" if remote else "onsite"
