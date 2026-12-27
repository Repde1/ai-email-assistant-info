"""Conservative calendar arithmetic shared by the scanner and task store."""

from __future__ import annotations

from datetime import date, datetime, time as day_time, timedelta
import re

DEADLINE_WINDOW = 48 * 3600

DATE_PATTERN = re.compile(r"(?<!\d)(?:\d{4}-\d{2}-\d{2}|\d{1,2}\.\s*\d{1,2}\.\s*\d{4}\.?)(?!\d)")


def explicit_date(value: str) -> date | None:
    match = DATE_PATTERN.fullmatch(value.strip())
    if not match:
        return None
    try:
        text = match.group().rstrip('.')
        if '-' in text:
            return date.fromisoformat(text)
        d, m, y = map(int, text.split('.'))
        return date(y, m, d)
    except ValueError:
        return None


Deadline = tuple[str, datetime | None]


def earliest_deadline(deadlines: list[Deadline]) -> Deadline | None:
    # Keep the original wording for an unanchored relative request only when
    # there is no exact instant to track.
    return min(deadlines, key=lambda item: item[1].timestamp() if item[1] else float('inf'), default=None)


DIRECT_DAY = re.compile(r'\b(?:today|tomorrow|danas|sutra|данас|сутра)\b', re.I)
RELATIVE_DUE = re.compile(
    r'(\d{1,4})\s*(minutes?|mins?|hours?|hrs?|days?|minut[ae]?|sat[ai]?|čas[ao]?|dan[ae]?|минут[ае]?|сат[аи]?|дан[ае]?)\b',
    re.I,
)
DEADLINE_CLOCK = re.compile(
    r'(?:T|[ \t,]+(?:(?:at|u|у)[ \t]+)?)'
    r'(?P<hour>\d{1,2}):(?P<minute>\d{2})(?P<seconds>:\d{2}(?:\.\d{1,6})?)?'
    r'(?:[ \t]*(?P<period>am|pm)\b)?(?:[ \t]*(?P<offset>Z\b|[+-]\d{2}:\d{2}))?'
    r'(?![\d:+-])',
    re.I,
)

# Use an explicit year. A weekday or ambiguous numeric date by itself is not
# enough to select a calendar date for a reminder.
_MONTHS = (
    'january jan januar januara јануар јануара',
    'february feb februar februara фебруар фебруара',
    'march mar mart marta март марта',
    'april apr aprila април априла',
    'may maj maja мај маја',
    'june jun juna јун јуна',
    'july jul jula јул јула',
    'august aug avgust avgusta август августа',
    'september sept sep septembar septembra септембар септембра',
    'october oct oktobar oktobra октобар октобра',
    'november nov novembar novembra новембар новембра',
    'december dec decembar decembra децембар децембра',
)
MONTHS = {term: n for n, group in enumerate(_MONTHS, 1) for term in group.split()}
NAMED_DATE = re.compile(
    r'(?:(?P<month>[^\W\d_]{3,12})\.?\s+(?P<day>\d{1,2})(?:st|nd|rd|th)?|'
    r'(?P<first>\d{1,2})\.?\s+(?P<second>[^\W\d_]{3,12})\.?),?\s+(?P<year>\d{4})\b\.?',
    re.I,
)
CLOCK_FIRST = re.compile(
    r'(\d{1,2}(?::\d{2}\s*(?:am|pm)?|\s*(?:am|pm)))\s+(?:on\s+)?'
    r'(today|tomorrow|danas|sutra|данас|сутра)\b',
    re.I,
)
ZONE = re.compile(
    r'\s*(?:\(\s*)?((?i:UTC|GMT|CET|CEST|[PECM][DS]?T|IST|BST|JST|AEST|EEST|EET|'
    r'Eastern|Pacific|Central|Mountain|[a-z]+/[a-z_]+)|[A-Z]{2,5}T)\b'
)
AMBIGUOUS_TIME = re.compile(
    r'[T:+-]|[ \t,]+(?:(?:at|u|у)\s+(?:\d|midnight\b)|\d{1,2}(?::|\.\d|h\b)|'
    r'(?:morning|afternoon|evening|midnight|ujutru|uveče|ујутру|увече)\b)',
    re.I,
)
OFFSETS = {'UTC': 'Z', 'GMT': 'Z', 'CET': '+01:00', 'CEST': '+02:00'}


def calendar_deadline(literal: str, tail: str) -> tuple[str, datetime] | None:
    """Return a persistable label and the same instant used for ranking and urgency."""
    day = explicit_date(literal)
    if day is None:
        return None
    tail = re.sub(r'^(\s+(?:(?:at|u|у)\s+)?)(\d{1,2})(?=\s*(?:am|pm)\b)', r'\g<1>\g<2>:00', tail, flags=re.I)
    tail = re.sub(r'^\s+(?:at\s+)?noon\b', ' 12:00', tail, flags=re.I)
    clock = DEADLINE_CLOCK.match(tail)
    if not clock:
        if AMBIGUOUS_TIME.match(tail):
            return None  # Never turn a malformed time into a confirmed end-of-day deadline.
        try:
            return literal, datetime.combine(day, day_time(23, 59, 59)).astimezone()
        except (ValueError, OverflowError, OSError):
            return None
    hour = int(clock['hour'])
    if clock['period']:
        if not 1 <= hour <= 12:
            return None
        hour = hour % 12 + (12 if clock['period'].lower() == 'pm' else 0)
    offset = (clock['offset'] or '').upper()
    zone = ZONE.match(tail[clock.end() :])
    if zone:
        named = OFFSETS.get(zone[1].upper())
        if not named or (offset and offset != named) or re.match(r'[+-]\d', tail[clock.end() + zone.end() :]):
            return None
        offset = named
    if re.match(r'\s*[+-]\d', tail[clock.end() :]):
        return None
    if offset and offset != 'Z' and (int(offset[1:3]) >= 24 or int(offset[-2:]) >= 60):
        return None
    label = f"{day}T{hour:02d}:{clock['minute']}{clock['seconds'] or ''}{offset}"
    try:
        due = datetime.fromisoformat(label.replace('Z', '+00:00'))
    except ValueError:
        return None
    # Naive times refer to the machine's local zone on the deadline date,
    # which may have a different daylight saving offset from the receipt date.
    if due.tzinfo is None:
        try:
            local = due.astimezone()
            if local.replace(tzinfo=None) != due or due.replace(fold=1).timestamp() != due.timestamp():
                return None
        except (ValueError, OverflowError, OSError):
            return None
        due = local
    return label, due


def parse_action_due(
    text: str, cue: str, received: datetime | None, now: datetime
) -> tuple[str, datetime | None] | None:
    """Parse only deadlines explicitly adjacent to a direct-action cue."""
    text = text.lstrip()
    if split := CLOCK_FIRST.match(text):
        text = f'{split[2]} at {split[1]}' + text[split.end() :]
    if named := NAMED_DATE.match(text):
        month = MONTHS.get((named['month'] or named['second']).casefold())
        if not month:
            return None
        day = int(named['day'] or named['first'])
        return calendar_deadline(f"{named['year']}-{month:02d}-{day:02d}", text[named.end() :])
    match = DATE_PATTERN.match(text)
    if match:
        return calendar_deadline(match.group(), text[match.end() :])
    if cue.casefold().strip() in {'within', 'u roku od', 'у року од'}:
        rel = RELATIVE_DUE.match(text)
        if rel:
            literal = rel.group()
            if received is None:
                return literal, None
            count, unit = int(rel.group(1)), rel.group(2).casefold()
            if count < 1:
                return None
            if unit.startswith(('min', 'мин')):
                duration = timedelta(minutes=count)
            elif unit.startswith(('day', 'dan', 'дан')):
                duration = timedelta(days=count)
            else:
                duration = timedelta(hours=count)
            # Relative time starts when the message arrived, NOT when rechecked.
            # Timestamp arithmetic keeps elapsed hours accurate across DST changes.
            try:
                due = datetime.fromtimestamp(received.timestamp() + duration.total_seconds()).astimezone()
            except (OverflowError, ValueError, OSError):
                return None
            return f'{cue.strip()} {literal} (by {due.isoformat()})', due
    day_word = DIRECT_DAY.match(text)
    if day_word:
        literal = day_word.group()
        if received is None:
            return literal, None
        try:
            day = received.date() + timedelta(days=int(literal.casefold() in {'tomorrow', 'sutra', 'сутра'}))
        except OverflowError:
            return None
        parsed = calendar_deadline(day.isoformat(), text[day_word.end() :])
        if parsed and parsed[0] == day.isoformat():
            return f'{literal} ({day.isoformat()})', parsed[1]
        return parsed
    return None


def due_label(deadline: Deadline) -> str:
    """Render only source-anchored dates, never invented midnight precision."""
    label, instant = deadline
    if instant is None:
        return label
    if DATE_PATTERN.fullmatch(label) or DIRECT_DAY.match(label):
        return instant.date().isoformat()
    return instant.astimezone().strftime('%Y-%m-%d %H:%M local')
