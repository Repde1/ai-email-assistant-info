"""Currency values from explicit source text, shared by bills and summaries."""

from decimal import Decimal, InvalidOperation
import re
import unicodedata

from mail_content import serbian_latin

CURRENCY = r'(?:RSD|EUR|USD|GBP|CHF|din(?:ara|ar)?\.?|€|£)'
NUMBER = r'[0-9](?:[0-9., \u00a0\u202f]{0,28}[0-9])?'
AMOUNT_RE = re.compile(
    rf'^\s*(?:(?P<num1>{NUMBER})\s*(?P<cur1>{CURRENCY})|(?P<cur2>{CURRENCY})\s*(?P<num2>{NUMBER}))\s*\.?\s*$',
    re.I,
)


def normalized(value):
    s = serbian_latin(str(value or ''))
    return ''.join(
        c for c in unicodedata.normalize('NFKD', s.casefold()) if not unicodedata.combining(c)
    ).strip()


def amount_value(raw):
    m = AMOUNT_RE.fullmatch(normalized(raw))
    if not m:
        return None
    currency = (m['cur1'] or m['cur2']).upper().rstrip('.')
    if currency.startswith('DIN'):
        currency = 'RSD'
    currency = {'€': 'EUR', '£': 'GBP'}.get(currency, currency)
    number = (m['num1'] or m['num2']).strip().replace('\u00a0', ' ').replace('\u202f', ' ')
    # Accept a decimal separator only for exactly two fractional digits.
    # Thousands groups must be consistent, never blindly remove punctuation.
    decimal = re.search(r'([.,])([0-9]{2})$', number)
    integral = number[: decimal.start()] if decimal else number
    fraction = decimal[2] if decimal else '00'
    if not re.fullmatch(r'\d+', integral):
        grouped = re.fullmatch(r'\d{1,3}([., ])\d{3}(?:\1\d{3})*', integral)
        if not grouped or (decimal and grouped[1] == decimal[1]):
            return None
        integral = integral.replace(grouped[1], '')
    try:
        value = Decimal(integral + '.' + fraction)
        if not 0 <= value <= Decimal('999999999999.99'):
            return None
    except InvalidOperation:
        return None
    return format(value, '.2f'), currency


# Keep the exact amount and separators in prose. Structured values are used
# for comparing claims, never for constructing a payment request.
MENTION = re.compile(rf'(?<![\w.,+-])(?:{CURRENCY}[ \t]*{NUMBER}|{NUMBER}[ \t]*{CURRENCY})(?!\w)', re.I)
OWED_LABEL = re.compile(
    r'\b(?:amount due|balance due|total due|invoice total|unpaid invoice|payment due|amount payable|'
    r'total payable|you owe|outstanding balance|please pay|'
    r'iznos(?: za uplatu| za placanje| racuna)?|iznosi|za uplatu|dugujete|ukupno za placanje)'
    r'\s*(?:(?:of|is|for|je|is for)\s*)?[:=]?\s*$',
    re.I,
)
HISTORIC = re.compile(r'\b(?:previous|original|last month|paid in full|old invoice|raniji|prethodni)\b', re.I)


def amounts_in(text):
    """Keep separate monetary values. Fail closed on malformed groupings."""
    return {amount_value(m.group()) for m in MENTION.finditer(serbian_latin(text))}


CURRENT_LABEL = re.compile(
    r'\b(?:amount due|balance due|total due|total amount due|amount payable|total payable|'
    r'outstanding balance|remaining balance|iznos za (?:uplatu|placanje)|ukupno za (?:uplatu|placanje))'
    r'\s*(?:(?:of|is|je)\s*)?[:=]?\s*$',
    re.I,
)


def current_balance(text):
    """A labeled balance can be smaller than the invoice total or previous charge.

    Never choose between different current balances, currencies or unclear
    amounts. A payment history entry cannot establish today's balance.
    """
    text = serbian_latin(text)
    labeled = {}
    currencies = set()
    for match in MENTION.finditer(text):
        value = amount_value(match.group())
        if not value:
            return None
        currencies.add(value[1])
        lead = re.split(r'[\n;!?]|\.\s+', text[max(0, match.start() - 96) : match.start()].rstrip())[-1]
        lead = normalized(lead)
        if CURRENT_LABEL.search(lead) and not HISTORIC.search(lead):
            labeled[value] = match.group()
    if len(currencies) == len(labeled) == 1:
        value, raw = labeled.popitem()
        return raw, value
    return None


def explicit_balance(text):
    """One distinct labeled balance, no conflicting amounts or historic qualifier."""
    text = serbian_latin(text)
    mentions = list(MENTION.finditer(text))
    if not mentions:
        return None
    amounts = {amount_value(m.group()) for m in mentions}
    if len(amounts) != 1 or None in amounts:
        return None
    for mention in mentions:
        lead = normalized(text[max(0, mention.start() - 90) : mention.start()])
        if OWED_LABEL.search(lead) and not HISTORIC.search(lead):
            return mention.group(), amounts.pop()
    return None
