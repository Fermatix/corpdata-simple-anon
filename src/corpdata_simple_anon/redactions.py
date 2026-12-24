"""Deterministic masking shared by model input and final output."""

import re

from ahocorasick_rs import AhoCorasick

from .identifiers import LABELED

_DOCUMENT_NUMBER = next(regex for kind, regex in LABELED if kind == "NUMBER")
ISSUE_KEY = re.compile(r"(?<!\w)[A-Z][A-Z0-9_]*-\d+(?!\w)")
WORD = re.compile(r"\w+")
SECRET_FIELDS = {
    "password",
    "passwd",
    "pwd",
    "passphrase",
    "secret",
    "clientsecret",
    "apikey",
    "xapikey",
    "token",
    "accesstoken",
    "refreshtoken",
    "authtoken",
    "youtracktoken",
    "authorization",
    "cookie",
    "cookies",
    "setcookie",
    "privatekey",
    "пароль",
    "токен",
    "signature",
    "xamzsignature",
    "xgoogsignature",
    "sessionid",
    "accesskeyid",
    "secretaccesskey",
}
_ASSIGNMENT = re.compile(
    r"""(?ix)(?<![^\W_])(?:password|passwd|pwd|passphrase|secret|client[_-]?secret|api[_-]?key|
    (?:access[_-]?|refresh[_-]?|auth[_-]?|youtrack[_-]?)?token|authorization|пароль|токен|
    session[_-]?id|signature|sign|sig|x-amz-credential|x-goog-credential|secret[_-]?access[_-]?key)
    ["']?[ \t]*[:=][ \t]*(?:(?:bearer|basic)[ \t]+)?
    (?P<value>"(?:[^"\\\r\n]|\\.)*"|'(?:[^'\\\r\n]|\\.)*'|[^\s,;&"'<>]+)"""
)
_COOKIE = re.compile(r"(?im)\b(?:set-)?cookie[ \t]*[:=][ \t]*(?P<value>[^\r\n]+)")
_CREDENTIAL = re.compile(
    r"\b(?:(?i:bearer[ \t]+)|perm[-:]|gh[pousr]_|github_pat_|sk-)[a-zA-Z0-9._~+/=-]{8,}"
    r"|(?<=://)[^\s/:@]+:[^\s/@]+@"
)
_PRIVATE_IP = re.compile(
    r"(?<![\w.])(?:10\.\d{1,3}|192\.168|172\.(?:1[6-9]|2\d|3[01]))\.\d{1,3}\.\d{1,3}(?!\w|\.\d)"
)
_HOST = re.compile(r"(?i)(?<![\w.-])(?:[a-z0-9_-]+\.)+(?:internal|local|lan|corp|intranet)(?![\w-]|\.\w)")


def issue_keys(text, project_keys):
    documents = None
    for match in ISSUE_KEY.finditer(text):
        if match[0].rsplit("-", 1)[0] not in project_keys:
            if documents is None:
                documents = {doc.span(1) for doc in _DOCUMENT_NUMBER.finditer(text)}
            if match.span() in documents:
                continue
        yield match


def key_spans(text, project_keys):
    if "-" in text:
        for match in issue_keys(text, project_keys):
            yield match.span()
    if project_keys:
        for match in WORD.finditer(text):
            if match[0] in project_keys:
                yield match.span()


def mask_field(value):
    if isinstance(value, dict):
        return {key: mask_field(child) for key, child in value.items()}
    if isinstance(value, list):
        return [mask_field(child) for child in value]
    return value if value is None or value == "" else "SECRET_REDACTED"


def _matches(text):
    if ":" in text or "=" in text:
        for pattern in (_ASSIGNMENT, _COOKIE):
            for match in pattern.finditer(text):
                start, end = match.span("value")
                if text[start] in "\"'" and text[end - 1] == text[start]:
                    start, end = start + 1, end - 1
                if start < end and text[start:end] != "SECRET_REDACTED":
                    yield start, end, "SECRET_REDACTED", "SECRET"
    credential_hosts = set()
    if "-" in text or "_" in text or ":" in text or "bearer" in text.lower():
        for match in _CREDENTIAL.finditer(text):
            if match.group().endswith("@"):
                credential_hosts.add(match.end())
            if match.group().lower().split() != ["bearer", "secret_redacted"]:
                yield match.start(), match.end(), "SECRET_REDACTED", "SECRET"
    if "." in text:
        for match in _PRIVATE_IP.finditer(text):
            if all(int(octet) <= 255 for octet in match.group().split(".")):
                yield match.start(), match.end(), "IP_REDACTED", "IP"
        for match in _HOST.finditer(text):
            if match.start() and text[match.start() - 1] == "@" and match.start() not in credential_hosts:
                continue  # Let the email detector cover the whole address.
            yield match.start(), match.end(), "HOST_REDACTED", "HOST"


class SecretIndex:
    """Find copies of structured credentials without storing them in persistent state."""

    def __init__(self):
        self.values = set()
        self.matcher = None

    def remember(self, value):
        if isinstance(value, (list, dict)):
            for child in value.values() if isinstance(value, dict) else value:
                self.remember(child)
        elif isinstance(value, str) and len(value.strip()) >= 6 and value != "SECRET_REDACTED":
            if value not in self.values:
                self.values.add(value)
                self.matcher = None

    def matches(self, text):
        if not self.values or len(text) < 6:
            return
        if self.matcher is None:
            self.matcher = AhoCorasick(list(self.values))
        # Return overlapping hits so sensitive_spans can mask their entire union.
        for _, start, end in self.matcher.find_matches_as_indexes(text, overlapping=True):
            yield start, end, "SECRET_REDACTED", "SECRET"


def sensitive_spans(text, secrets=None):
    matches = list(_matches(text))
    if secrets is not None:
        matches.extend(secrets.matches(text))
    merged = []
    for start, end, token, kind in sorted(matches):
        if merged and start < merged[-1][1]:
            previous = merged[-1]
            merged[-1] = (previous[0], max(end, previous[1]), "SECRET_REDACTED", "SECRET")
        else:
            merged.append((start, end, token, kind))
    return merged
