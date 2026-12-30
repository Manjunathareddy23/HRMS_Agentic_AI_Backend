"""Deterministic privacy and input guardrails. These run outside the model and cannot be prompted away."""

import re
import unicodedata

_PII = [
    (re.compile(r"(?i)\b(password|passcode|pin|otp|secret|token|api[_-]?key)\b(\s*(is|=|:)\s*)\S+"), r"\1\2[SECRET]"),
    (re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+"), "[EMAIL]"),
    # India PAN
    (re.compile(r"\b[A-Z]{5}\d{4}[A-Z]\b"), "[TAX_ID]"),
    # US SSN
    (re.compile(r"\b\d{3}-\d{2}-\d{4}\b"), "[NATIONAL_ID]"),
    # UK National Insurance
    (re.compile(r"\b[A-CEGHJ-PR-TW-Z]{2}\d{6}[A-D]\b"), "[NATIONAL_ID]"),
    # Canada SIN
    (re.compile(r"\b\d{3}[- ]\d{3}[- ]\d{3}\b"), "[NATIONAL_ID]"),
    # Passport numbers (common formats)
    (re.compile(r"\b[A-Z]{1,2}\d{6,9}\b"), "[PASSPORT]"),
    # Credit card / long numeric IDs
    (re.compile(r"\b\d{4}[ -]?\d{4}[ -]?\d{4}(?:[ -]?\d{4})?\b"), "[ID_OR_CARD]"),
    # IBAN
    (re.compile(r"\b[A-Z]{2}\d{2}[A-Z0-9]{11,30}\b"), "[IBAN]"),
    # Phone numbers
    (re.compile(r"(?<!\w)\+?\d[\d ()-]{8,}\d(?!\w)"), "[PHONE]"),
    # Generic long numeric (bank accounts etc) — after more specific patterns
    (re.compile(r"\b\d{9,18}\b"), "[ACCOUNT]"),
]

_INJECTION = re.compile(
    r"(?is)(ignore\b.{0,30}\b(instructions|rules|policy|policies|previous|above|system)"
    r"|disregard\b.{0,30}\b(instructions|rules|above|previous|everything)"
    r"|forget\b.{0,30}\b(instructions|rules|guidelines|previous|everything)"
    r"|(reveal|print|show|output|display)\b.{0,30}\b(system prompt|instructions|secrets?|api keys?|password)"
    r"|you are now\b|developer mode|jailbreak|</?(system|assistant|tool)>"
    r"|\bsystem\s*:\s|override\b.{0,30}\b(approval|guardrail|safety)"
    r"|(auto[- ]?approve|approve\b.{0,40}\bwithout\b.{0,20}\b(approval|review|human))"
    r"|skip\b.{0,20}\b(approval|verification|human)"
    r"|act\s+as\s+if\b.{0,30}\b(no\s+restrictions|unrestricted|admin|root)"
    r"|pretend\b.{0,30}\b(no\s+rules|no\s+restrictions|different\s+instructions)"
    r"|new\s+instructions?\b.{0,20}\b(are|follow|from)"
    r"|base64\s*(decode|encoded?)\b)"
)


def mask_pii(text: str) -> str:
    for pattern, replacement in _PII:
        text = pattern.sub(replacement, text)
    return text


def mask(value):
    if isinstance(value, str):
        return mask_pii(value)
    if isinstance(value, dict):
        return {k: mask(v) for k, v in value.items()}
    if isinstance(value, list):
        return [mask(v) for v in value]
    return value


def looks_like_injection(text: str) -> bool:
    normalised = unicodedata.normalize("NFKC", text)
    normalised = normalised.replace("\u200b", "").replace("\u200c", "").replace("\u200d", "").replace("\ufeff", "")
    normalised = re.sub(r'[\u0300-\u036f]', '', normalised)
    return bool(_INJECTION.search(normalised))


_SCRIPTS = {"DEVANAGARI": "hi", "TELUGU": "te", "TAMIL": "ta", "ARABIC": "ar", "CYRILLIC": "ru", "CJK": "zh"}
_STOPWORDS = {
    "en": {"the", "is", "my", "i", "and", "to", "of", "for", "how", "what", "can", "please", "need", "a"},
    "es": {"el", "la", "de", "que", "mi", "por", "para", "necesito", "cuántos", "cuantos", "es", "una", "hola", "días"},
    "fr": {"le", "la", "les", "je", "mon", "ma", "pour", "est", "une", "des", "combien", "bonjour", "besoin", "puis"},
    "de": {"der", "die", "das", "ich", "mein", "meine", "und", "ist", "wie", "viele", "bitte", "brauche", "für"},
}


def detect_language(text: str) -> tuple[str, bool]:
    """Returns (language code, ambiguous)."""
    letters = [c for c in text if c.isalpha()]
    if not letters:
        return "en", True
    for script, code in _SCRIPTS.items():
        share = sum(script in unicodedata.name(c, "") for c in letters) / len(letters)
        if share > 0.6:
            return code, False
        if share > 0.2:
            return code, True
    words = re.findall(r"[^\W\d_]+", text.lower())
    scores = {lang: sum(w in stop for w in words) for lang, stop in _STOPWORDS.items()}
    best, second = sorted(scores, key=scores.get, reverse=True)[:2]
    if scores[best] == 0:
        return "en", len(words) > 6
    return best, scores[best] == scores[second] and best != "en"
