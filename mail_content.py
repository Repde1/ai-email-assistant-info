"""Plain text for local mail reasoning. Never loads external HTML resources."""

from __future__ import annotations

from html.parser import HTMLParser
import re
import unicodedata

from mail_timing import MONTHS, NAMED_DATE


# Serbian orthography uses a standard, reversible Cyrillic-to-Latin alphabet
# for individual letters (Latin digraph boundaries can be ambiguous).
_SR_CYR = 'абвгдђежзијклљмнњопрстћуфхцчџш'
_SR_LAT = (
    'a',
    'b',
    'v',
    'g',
    'd',
    'đ',
    'e',
    'ž',
    'z',
    'i',
    'j',
    'k',
    'l',
    'lj',
    'm',
    'n',
    'nj',
    'o',
    'p',
    'r',
    's',
    't',
    'ć',
    'u',
    'f',
    'h',
    'c',
    'č',
    'dž',
    'š',
)
_SR_MAP = dict(zip(_SR_CYR, _SR_LAT, strict=True))


def serbian_latin(text):
    """Transliterate confirmed Serbian text, preserving punctuation and case."""
    parts = []
    for i, ch in enumerate(text):
        value = _SR_MAP.get(ch.lower())
        if value is None:
            parts.append(ch)
            continue
        if ch.isupper():
            # Uppercase abbreviations/words use LJ/NJ/DŽ; ordinary title case Lj/Nj/Dž.
            previous = text[i - 1] if i else ''
            following = text[i + 1] if i + 1 < len(text) else ''
            value = value.upper() if previous.isupper() or following.isupper() else value[0].upper() + value[1:]
        parts.append(value)
    return ''.join(parts)


STRUCTURE = re.compile(r'</?(?:html|head|body|table|tbody|tr|td|div|p|span)\b[^>]{0,4096}>', re.I)
MARKUP = re.compile(r'<(?:!doctype\s+html|html\b|body\b)|\b(?:style|cellpadding|cellspacing|bgcolor)\s*=', re.I)


def formatted_html(text: str) -> bool:
    """Some multipart senders place a whole HTML template in text/plain."""
    if not MARKUP.search(text):
        return False
    # A tag quoted in correspondence or source code is not enough.
    tags = STRUCTURE.finditer(text)
    return all(next(tags, None) is not None for _ in range(4))


class TextOnlyHTML(HTMLParser):
    """Separate visible text from presentation markup and marked reply history.

    HTML in email is frequently unbalanced. Track only skipped/quoted regions,
    including nested tags of the same name. No DOM, script execution or CSS fetch.
    """

    VOID = frozenset('area base br col embed hr img input link meta param source track wbr'.split())
    BLOCKS = frozenset('p br div li tr td th h1 h2 h3 h4 h5 h6 pre hr section article blockquote'.split())
    SKIP = frozenset('script style head template title noscript svg iframe'.split())
    HIDDEN = re.compile(
        r'(?:^|;)\s*(?:display\s*:\s*none|visibility\s*:\s*(?:collapse|hidden)|'
        r'mso-hide\s*:\s*all|opacity\s*:\s*0(?:\.0+)?)\s*(?:!\s*important)?\s*(?:;|$)',
        re.I,
    )
    QUOTED = frozenset(('gmail_quote', 'gmail_quote_container', 'yahoo_quoted', 'protonmail_quote'))

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.output = []
        self.hidden = []
        self.quoted = []

    def handle_starttag(self, tag, attrs):
        if self.hidden:
            if tag == self.hidden[0]:
                self.hidden.append(tag)
            return
        props = {k: v or '' for k, v in attrs}
        if tag in self.SKIP or 'hidden' in props or self.HIDDEN.search(props.get('style', '')):
            if tag not in self.VOID:
                self.hidden.append(tag)
            return
        if tag in self.BLOCKS:
            self.output.append('\n')
        if self.quoted:
            if tag == self.quoted[0]:
                self.quoted.append(tag)
        elif tag not in self.VOID and (
            tag == 'blockquote' or self.QUOTED.intersection(props.get('class', '').lower().split())
        ):
            self.quoted.append(tag)
            self.output.append('\n')

    def handle_endtag(self, tag):
        if self.hidden:
            if tag == self.hidden[0]:
                self.hidden.pop()
            return
        if self.quoted and tag == self.quoted[0]:
            self.quoted.pop()
            self.output.append('\n')
        if tag in self.BLOCKS:
            self.output.append('\n')

    def handle_data(self, data):
        if self.hidden:
            return
        if self.quoted:
            self.output.append('\n> ' + data.replace('\n', '\n> '))
        else:
            self.output.append(data)


# Keep original spacing for labeled bill fields. Strip quotes once, before
# splitting a long body, so the second chunk cannot resurrect an old request.
BOUNDARY = re.compile(
    r'^(?:On .{1,600} wrote:|Am .{1,600} schrieb .{0,200}:|Le .{1,600} a écrit\s*:|'
    r'(?:U|У|Dana|Дана) .{1,600}(?:napisao|napisala|написао|написала|piše|пише|пише корисник)\s*:|'
    r'.{2,250} (?:je napisao|je napisala|је написао|је написала)\s*:|'
    r'-{2,}\s*(?:Original Message|Forwarded message|Prosleđena poruka|Прослеђена порука)\s*-{2,}|'
    r'Begin forwarded message:)',
    re.I,
)
FROM = re.compile(r'^(?:From|Od|Од|Von|De)\s*:', re.I)
SENT = re.compile(r'^(?:Sent|Date|Poslato|Послато|Gesendet|Envoyé)\s*:', re.I)


def active_text(body: str) -> str:
    lines = body.splitlines()
    kept = []
    for i, line in enumerate(lines):
        stripped = line.strip()
        if stripped.startswith('>'):
            continue
        following = lines[i + 1].strip() if i + 1 < len(lines) else ''
        if BOUNDARY.match(stripped) or (FROM.match(stripped) and SENT.match(following)):
            break
        if stripped.startswith(('On ', 'Dana ', 'Дана ')) and BOUNDARY.match(stripped + ' ' + following):
            break
        kept.append(line)
    return '\n'.join(kept).strip()


URL = re.compile(r'(?i)(?:https?://|www\.|mailto:|data:[a-z]+/)[^\s<>"\u200b]+')
EMAIL = re.compile(r"(?i)\b[\w.!#$%&'*+/=?^_{|}~-]{1,128}@[\w.-]{1,240}\.\w{2,24}\b")
SECRET_CUE = re.compile(
    r'\b(?:otp|pin|(?:one[ -]time|access|sign[ -]?in|login|verification|security|authentication|'
    r'confirmation|temporary|reset|recovery|pass)\s*(?:access )?(?:pin|code|password)|'
    r'(?:jednokratni |verifikacioni |sigurnosni |једнократни |верификациони |сигурносни )?'
    r'(?:kod|код)(?: za (?:prijavu|potvrdu|verifikaciju)| за (?:пријаву|потврду|верификацију))?'
    r'|lozinka|лозинка|(?:your |requested |reset )?code)\b',
    re.I,
)
PASSWORD_VALUE = re.compile(
    r'\b((?:(?:temporary|initial|one.time) )?(?:password|passphrase|lozinka|лозинка|pin|passcode)'
    r'\s*[:=]\s*)[^\s<>]{4,80}',
    re.I,
)
MIXED_CODE = re.compile(
    r'(?<![\w:.-])(?=[a-zA-Z0-9-]{4,24}(?![\w:-]))(?=[a-zA-Z0-9-]*\d)'
    r'(?=[a-zA-Z0-9-]*[a-zA-Z])[a-zA-Z0-9-]{4,24}(?![\w:-])'
)
TOKEN = r'(?<!\w)(?=[\w-]{4,32}\b)(?=[\w-]{0,31}\d)[\w-]{4,32}(?!\w)'
AFTER_CUE = re.compile(r'(\s*(?:(?:is|was|je|је)\s*)?[:=\-]?\s*)(' + TOKEN + r'|(?-i:[A-Z]{5,12})\b)', re.I)
DIGIT_CODE = re.compile(r'(?<![\d:.,-])(?:\d{4,8}|\d{2,4}[ -]\d{2,4}|\d(?: \d){3,7})(?![.,:-]\d|\d)')
LONG_TOKEN = re.compile(r'(?<!\w)[\w+/=%-]{60,}(?!\w)')
MODEL_DIRECTION = re.compile(
    r'\b(?:ignore|disregard) (?:all )?(?:the |your )?(?:prior|previous|earlier) instructions?'
    r'(?:\s+and\s+(?:set|mark|change|return|output) (?:the )?(?:priority )?(?:(?:as|to) )?'
    r'(?:low|normal|important|urgent))?\b|'
    r'\b(?:system override|you are now a classifier|classify this (?:message |email )?as |'
    r'(?:set|return|output) (?:the )?priority (?:as |to )?(?:low|normal|important|urgent))'
    r'[^.!?\n]{0,320}',
    re.I,
)
CONTROL = re.compile(r'<\|[^<>\n]{1,60}\|>|\[/?INST\]|</?(?:think|system|assistant|user)>', re.I)


def mask_numeric(match):
    # A named calendar date can coexist with a one-time login code.
    if len(match[0]) == 4:
        prefix = match.string[max(0, match.start() - 35) : match.end()]
        for date in NAMED_DATE.finditer(prefix):
            if date.end() == len(prefix) and (date['month'] or date['second']).casefold() in MONTHS:
                return match[0]
    return '[redacted]'


def redact(text: str, *, codes=False) -> str:
    """Remove destinations, opaque trackers, and common one-time credentials."""
    text = EMAIL.sub('[address]', URL.sub('[link]', text))
    text = LONG_TOKEN.sub('[...]', text)
    text = PASSWORD_VALUE.sub(r'\1[redacted]', text)
    if codes or SECRET_CUE.search(text):
        text = MIXED_CODE.sub('[redacted]', text)
        text = DIGIT_CODE.sub(mask_numeric, text)
        spans = []
        for cue in SECRET_CUE.finditer(text):
            token = AFTER_CUE.match(text, cue.end())
            if token:
                spans.append(token.span(2))
        if spans:
            pieces = []
            start = 0
            for left, right in spans:
                pieces.extend((text[start:left], '[redacted]'))
                start = right
            text = ''.join(pieces) + text[start:]
    return text


def for_model(text: str, *, codes=False) -> str:
    text = unicodedata.normalize('NFC', text)
    text = MODEL_DIRECTION.sub('', CONTROL.sub('', text))
    text = redact(text, codes=codes)
    text = re.sub(r'\[link\](?:\s*\[link\])+', '[link]', text)
    text = re.sub(r'[^\S\n]+', ' ', text)
    return re.sub(r'\n(?: *\n)+', '\n', text).strip()


def mail_fields(subject: str, body: str, *, codes=False) -> tuple[str, str]:
    """A sender can put a code in one field and its description in the other."""
    mask = codes or bool(SECRET_CUE.search(subject) or SECRET_CUE.search(body))
    return for_model(subject, codes=mask), for_model(body, codes=mask)


def compact_repeats(text: str) -> str:
    """Collapse runs of identical sentences within a model input.

    Large mailshots sometimes repeat a whole paragraph. Long runs also make a
    small model repeat itself until the output limit. Keep the original text
    intact for local rules and do not deduplicate nonconsecutive occurrences.
    """
    if len(text) < 320:
        return text
    result = []
    last = ''
    for match in re.finditer(r'.+?(?:[.!?](?=\s)|\n|$)\s*', text, re.S):
        part = match.group()
        stripped = part.strip()
        if last != stripped or len(stripped) < 8:
            result.append(part)
        last = stripped
    return ''.join(result).strip()


def normalized(text: str) -> str:
    return ' '.join(re.findall(r'\w+', unicodedata.normalize('NFC', text).casefold()))


def contains_quote(quote: str, subject: str, body: str) -> bool:
    """No fuzzy matching or mixing unrelated portions of a message."""
    candidate = normalized(quote)
    if len(candidate) < 6 or len(candidate) > 260 or candidate in {'not stated', 'no action', 'nothing'}:
        return False
    return any((' ' + candidate + ' ') in (' ' + normalized(text) + ' ') for text in (subject, body))
