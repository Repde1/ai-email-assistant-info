#!/usr/bin/env python3
"""Bounded MIME extraction, local model inference and evidence-based triage."""

from __future__ import annotations
import base64
import binascii
from dataclasses import dataclass
from datetime import datetime
from email.message import Message
import html
import re
import check_mail_v3 as base
import mail_priority_feedback as feedback
from mail_content import active_text, compact_repeats, formatted_html, mail_fields
from mail_decision import choose_prediction, decide
from mail_evidence import detect, CODE_CONTEXT

MODEL = base.MODEL
FAST_ROUTINE = True
SHORT_BYTES = 5000
CHUNK_BYTES = 4000
MAX_CHUNKS = 16
MAX_MIME_PARTS = 256
MAX_MIME_DEPTH = 24
MAX_DECODED_BYTES = 512 * 1024
MAX_HEADERS = 512
MAX_HEADER_CHARS = 8192


def PULSE():
    """Replaced by the monitor heartbeat while a scan is in progress."""


def __getattr__(name):
    return getattr(base, name)


def headers(part):
    """Bound untrusted metadata; use the first occurrence of each header."""
    out = {}
    if not isinstance(part, dict) or not isinstance(part.get('headers', []), list):
        return out
    for row in part.get('headers', [])[:MAX_HEADERS]:
        if not isinstance(row, dict):
            continue
        k, v = row.get('name'), row.get('value')
        if not isinstance(k, str) or not isinstance(v, str) or len(k) > 128:
            continue
        k = k.lower()
        if re.fullmatch(r'[a-z0-9!#$%&\'*+.^_`|~-]+', k):
            out.setdefault(k, base.clean(v[:MAX_HEADER_CHARS]).replace('\r', ' ').replace('\n', ' ').strip())
    return out


def header_warning(part):
    if not isinstance(part, dict):
        return True
    values = part.get('headers', [])
    if not isinstance(values, list) or len(values) > MAX_HEADERS:
        return True
    return any(
        not isinstance(x, dict)
        or not isinstance(x.get('name'), str)
        or not isinstance(x.get('value'), str)
        or len(x['name']) > 128
        or len(x['value']) > MAX_HEADER_CHARS
        for x in values
    )


def extract_body_with_notes(part):
    counts = [0, 0]
    notes = []

    def walk(p, depth=0):
        counts[0] += 1
        if depth > MAX_MIME_DEPTH or counts[0] > MAX_MIME_PARTS:
            raise ValueError('MIME complexity exceeds the safe limit; review this email manually.')
        if not isinstance(p, dict):
            raise ValueError('Malformed MIME part; review manually.')
        meta = headers(p)
        if header_warning(p):
            notes.append('Some MIME headers were malformed or exceeded the header limit.')
        mime = p.get('mimeType', '')
        if not isinstance(mime, str):
            raise ValueError('Invalid MIME type; review manually.')
        mime = mime.lower().split(';', 1)[0].strip()
        if p.get('filename') or meta.get('content-disposition', '').lower().startswith('attachment'):
            return ''
        children = p.get('parts', [])
        if not isinstance(children, list):
            raise ValueError('Malformed MIME part list; review manually.')
        if children:
            if len(children) > MAX_MIME_PARTS:
                raise ValueError('Too many MIME parts; review manually.')
            if mime == 'multipart/alternative':
                ranked = sorted(
                    children,
                    key=lambda item: not isinstance(item, dict) or item.get('mimeType') != 'text/plain',
                )
                for child in ranked:
                    text = walk(child, depth + 1)
                    if text.strip():
                        return text
                return ''
            return '\n'.join(filter(None, (walk(x, depth + 1) for x in children)))
        if mime not in ('text/plain', 'text/html'):
            return ''
        b = p.get('body', {})
        if not isinstance(b, dict):
            raise ValueError('Malformed MIME body; review manually.')
        data = b.get('data', '')
        if not data:
            if b.get('attachmentId'):
                notes.append('Separately stored message content was unavailable; attachments are not fetched.')
            return ''
        if not isinstance(data, str) or len(data) > MAX_DECODED_BYTES * 2:
            raise ValueError('Encoded message exceeds the safe size limit; review manually.')
        try:
            encoded = re.sub(r'\s+', '', data).encode('ascii')
            raw = base64.b64decode(encoded + b'=' * (-len(encoded) % 4), altchars=b'-_', validate=True)
        except (ValueError, binascii.Error, UnicodeError):
            raise ValueError('Invalid MIME base64 data; review manually.') from None
        counts[1] += len(raw)
        if counts[1] > MAX_DECODED_BYTES:
            raise ValueError('Decoded MIME content exceeds the safe size limit; review manually.')
        m = Message()
        m['content-type'] = meta.get('content-type', mime)
        charset = m.get_content_charset() or 'utf-8'
        try:
            text = raw.decode(charset, errors='strict')
        except (UnicodeError, LookupError, TypeError, ValueError):
            text = raw.decode('utf-8', errors='replace')
            notes.append('Unknown or invalid text encoding; some characters may be missing.')
        text = text.replace('\r\n', '\n').replace('\r', '\n')
        if mime == 'text/html' or formatted_html(text):
            try:
                parser = base.TextOnlyHTML()
                parser.feed(text)
                parser.close()
                text = ''.join(parser.output)
            except (ValueError, AssertionError, RecursionError):
                raise ValueError('Malformed HTML. Review the original message.') from None
        return re.sub(r'\n[ \t]*\n(?:[ \t]*\n)*', '\n\n', base.clean(text)).strip()

    body = walk(part)
    return body, list(dict.fromkeys(notes))


def extract_body(part):
    return extract_body_with_notes(part)[0]


def chunks(text, byte_limit=CHUNK_BYTES, overlap=120):
    """Split at whitespace where possible, respecting UTF-8 byte limits."""
    start = 0
    out = []
    while start < len(text):
        if len(out) >= MAX_CHUNKS:
            raise ValueError(
                'Email exceeds the full chunk-analysis limit; review manually (no partial priority assigned).'
            )
        sample = text[start : start + byte_limit]
        fitted = sample.encode('utf-8')[:byte_limit].decode('utf-8', errors='ignore')
        if not fitted:
            raise ValueError('Unable to split email safely.')
        end = start + len(fitted)
        if end < len(text):
            boundary = max(fitted.rfind('\n'), fitted.rfind(' '))
            if boundary >= len(fitted) * 0.7:
                end = start + boundary + 1
        out.append(text[start:end])
        if end >= len(text):
            break
        start = max(start + 1, end - overlap)
    return out


@dataclass(frozen=True)
class Source:
    subject: str
    body: str
    received: datetime | None
    bulk: bool
    preview: bool
    warnings: tuple[str, ...]

    def evidence(self, now):
        return detect(self.subject, self.body, self.received, now, bulk=self.bulk)


def source_for(message):
    """One definition of current content for both inference and reminders."""
    payload = message.get('payload', {})
    meta = headers(payload)
    body, warnings = extract_body_with_notes(payload)
    preview = not body.strip()
    if preview:
        snippet = message.get('snippet', '')
        body = base.clean(html.unescape(snippet)) if isinstance(snippet, str) else ''
        warnings.append('Only the message preview was available. Review the full email.')
    if not body.strip():
        raise ValueError('No readable body or preview. Review the original message.')
    if preview and len(body.encode('utf-8')) > SHORT_BYTES:
        raise ValueError('Oversized incomplete preview. Review the original message.')
    current = active_text(body)
    if not current:
        raise ValueError('Only quoted history was readable. Review the original message.')
    if len(current.encode('utf-8')) > MAX_CHUNKS * CHUNK_BYTES:
        raise ValueError('Email exceeds the full chunk-analysis limit. Review the original message.')
    try:
        stamp = int(message['internalDate']) / 1000
        received = datetime.fromtimestamp(stamp).astimezone() if stamp > 0 else None
    except (KeyError, TypeError, ValueError, OverflowError, OSError):
        received = None
    labels = message.get('labelIds', [])
    bulk = bool(
        meta.get('list-id')
        or meta.get('list-unsubscribe')
        or (
            isinstance(labels, list)
            and any(label in ('CATEGORY_PROMOTIONS', 'CATEGORY_SOCIAL') for label in labels)
        )
    )
    return Source(meta.get('subject', ''), current, received, bulk, preview, tuple(warnings))


def model_parts(body):
    """Leave prompt and retry room for dense Unicode and JSON escapes.

    The normal English and Serbian prose budget is measured in UTF-8 bytes.
    Punctuation-heavy or control-rich messages can use many more tokens per
    byte. In that case split earlier, never silently omit the final part.
    """
    size = len(body.encode('utf-8'))
    escapes = sum(body.count(c) for c in ('"', '\\', '\n', '\t'))
    prose = sum(len(x) for x in re.findall(r'[a-zA-Z]{3,}', body))
    largest = CHUNK_BYTES if size > SHORT_BYTES else size
    dense = largest * (size + escapes - prose // 2) > 3050 * size
    cut = int(2400 * size / (size + escapes)) if dense else CHUNK_BYTES
    one = cut if dense else SHORT_BYTES
    parts = chunks(body, byte_limit=cut) if size > one else [body]
    return [compact_repeats(part) for part in parts]


def analyze(message, model=MODEL, debug=False, *, fast=True):
    source = source_for(message)
    now = datetime.now().astimezone()
    facts = source.evidence(now)
    warnings = list(source.warnings)
    complete = not warnings and not source.preview
    if (
        complete
        and fast
        and FAST_ROUTINE
        and not feedback.has_examples()
        and len(source.body.encode('utf-8')) <= SHORT_BYTES
    ):
        result = base.routine_result(message, headers(message['payload']), source.body, facts=facts)
        if result:
            feedback.mark_fast()
            if debug:
                print('Routine subscription. No model call.', flush=True)
            return result, ['Fast path: subject-based summary. Full content checked for obligations.']

    # Filter before chunking. This also keeps a code, URL or quoted block from
    # being cut in half and resurfacing unredacted in a later model request.
    codes = facts.code or bool(CODE_CONTEXT.search(source.subject))
    subject, body = mail_fields(source.subject, source.body, codes=codes)
    subject = base.clipped(subject, 500)[0]
    if not body:
        raise ValueError('No usable current message text. Review the original message.')
    parts = model_parts(body)
    predictions = []
    for i, part in enumerate(parts, 1):
        envelope = {
            'subject': subject,
            'body': part,
            'mailing_list': source.bulk,
            'received_at': source.received.isoformat() if source.received else 'Unknown',
        }
        if len(parts) > 1:
            envelope['part'] = f'{i}/{len(parts)}. Use evidence from this part only.'
        PULSE()
        prediction, retried = feedback.classify_envelope(base, envelope, model, debug)
        predictions.append(prediction)
        if retried:
            warnings.append('An AI response needed a compatibility retry.')
    if len(parts) > 1:
        warnings.append(f'Current message analyzed in {len(parts)} overlapping chunks. Attachments excluded.')
    answer = choose_prediction(predictions, subject, parts)
    result, notes = decide(answer, facts, subject, body, source.received, now, complete=complete)
    basis = (
        'account review'
        if facts.security or facts.credential_request
        else 'source deadline'
        if facts.dates
        else 'source request'
        if facts.demands
        else 'code notice'
        if facts.code
        else 'current message'
    )
    feedback.record_basis(answer['priority'], basis)
    routine = not facts.protected and result['action'] == 'None'
    result, learned_notes = feedback.apply_learned_priority(result, complete=complete, routine=routine)
    return result, list(dict.fromkeys(warnings + notes + learned_notes))
