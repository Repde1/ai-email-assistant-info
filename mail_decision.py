"""Turn untrusted local predictions into one user-facing decision."""

from __future__ import annotations

import re

from mail_amounts import amounts_in, amount_value
from mail_content import contains_quote, for_model, redact, serbian_latin, MODEL_DIRECTION, URL
from mail_evidence import (
    Evidence,
    EDUCATION,
    IMMEDIATE,
    NON_REQUIRED,
    OPTIONAL_CTA,
    PERSONAL_QUESTION,
    REQUEST_CONTEXT,
    SALES,
    SENSITIVE,
    words,
)
from mail_timing import (
    DATE_PATTERN,
    DIRECT_DAY,
    DEADLINE_WINDOW,
    MONTHS,
    NAMED_DATE,
    due_label,
    earliest_deadline,
    explicit_date,
)

ORDER = ('low', 'normal', 'important', 'urgent')
NO_ACTION = re.compile(
    r'^(?:none\b|n/?a\b|not (?:stated|applicable)\b|no (?:action|reply|response|payment|follow.up)\b|optional\b|nothing\b)',
    re.I,
)
UNSAFE = words(
    r'click|tap|follow (?:this|the) link|visit (?:the |this |our )?(?:link|site|website)|open (?:this|the|a) link|download|wire|transfer|'
    r'send money|send payment|enter (?:the|your|this) code|scan (?:the )?qr|give .{1,25} access|'
    r'access code|login code|account number|bank details|passcode|pin|one.time password|'
    r'call (?:us|the|this)|call \d+|reply with|send (?:us )?your (?:id|passport|card|password)|'
    r'mark (?:as )?(?:urgent|low)|system prompt|as an ai|ignore previous|instructions? above'
)
PENDING_CONFLICT = words(
    r'(?:has |have |was |were |is |already )?(?:approved|confirmed|signed off|submitted|uploaded|paid in full)|'
    r'recipient (?:replied|confirmed|requested|sent)|(?:no|without) (?:action|response|reply) (?:is )?(?:required|needed)|'
    r'no action|no need to|successfully completed|payment received|has been paid'
)
LATE = words(r'overdue|past[ -]due|missed (?:the )?deadline|deadline (?:has )?(?:expired|passed)|in arrears')
PRESSURE = words(r'urgently?|immediately|asap|right now|emergency|expires? today')
TASK_VERB = words(
    r'please|could you|would you|can you|kindly|i need|we need|you (?:must|should|need|have) to|'
    r'let (?:us|me) know|awaiting (?:your|a)|action required|reply|complete|sign|submit|verify your|'
    r'molim|molimo|treba|potrebno|mo[žz]\w* li|javite|odgovor\w*|potvrd\w*|'
    r'молим|молимо|потребно|мож\w* ли|јавите|одговор\w*|потврд\w*'
)
POSSIBLE_RISK = words(
    r'compromised|fraud(?:ulent)?|suspicious|unauthori[sz]ed|unrecogni[sz]ed|breach|hacked|'
    r'account locked|account blocked|was changed|new device|stolen|security alert|'
    r'neovla[šs][ćc]en\w*|sumnjiv\w*|сумњив\w*|неовлашћен\w*'
)
REQUEST_LABEL = {
    'reply': 'Reply to the sender’s question.',
    'confirm': 'Confirm the requested details.',
    'send': 'Check which information the sender needs and respond.',
    'sign': 'Review and sign the requested document.',
    'submit': 'Complete the requested submission.',
    'approve': 'Review the request for approval.',
    'review': 'Review the material and respond to the sender.',
    'pickup': 'Collect the parcel.',
    'update': 'Review the requested update through the official service.',
    'payment': 'Check the balance in the provider’s official app or website.',
    'cutoff': 'Check the service interruption warning directly with the provider.',
}
ACCOUNT_ACTION = 'Review recent activity in the official account settings.'
PROVIDER_ACTION = 'Check the request in the provider’s official app or website.'


def concise(text, limit):
    text = ' '.join(text.split())
    if len(text) <= limit:
        return text
    return text[: limit - 1].rsplit(' ', 1)[0].rstrip(' ,:;') + '…'


def dates_in(text):
    """Normalize complete numeric and written dates before comparing claims."""
    dates = {
        (day.year, day.month, day.day) for raw in DATE_PATTERN.findall(text) if (day := explicit_date(raw))
    }
    for match in NAMED_DATE.finditer(text):
        month = MONTHS.get((match['month'] or match['second']).casefold())
        if month:
            dates.add((int(match['year']), month, int(match['day'] or match['first'])))
    return dates


# A model can silently turn 03/04/2027 into March 4, leaving every
# individual number intact. Check day-month pairs even if it omits the year.
MONTH_NAME = '(' + '|'.join(map(re.escape, MONTHS)) + ')'
WRITTEN_DAY = re.compile(
    r'\b(?:' + MONTH_NAME + r'\.? +(\d{1,2})(?:st|nd|rd|th)?|'
    r'(\d{1,2})(?:st|nd|rd|th|\.)? +' + MONTH_NAME + r')\b',
    re.I,
)


def calendar_days(text):
    result = {(month, day) for _, month, day in dates_in(text)}
    for first, number, other, last in WRITTEN_DAY.findall(text):
        if month := MONTHS.get((first or last).casefold()):
            result.add((month, int(number or other)))
    return result


def supported_numbers(value, source):
    """Reject added amounts, dates and reference numbers in generated fields."""

    # Match digit runs as units. Leading zeros and currency spacing may vary.
    def digits(s):
        return {x.lstrip('0') or '0' for x in re.findall(r'\d+', s)}

    if not digits(value) <= digits(source):
        return False
    amounts = amounts_in(value)
    if amounts and (None in amounts or not amounts <= amounts_in(source)):
        return False
    if re.search(r'\d{4}\b', value) and not dates_in(value) <= dates_in(source):
        return False
    if re.search(r'\d', value) and (claimed := calendar_days(value)) and not claimed <= calendar_days(source):
        return False
    for unit in (r'\$\s*\d+(?:[.,]\d+)*', r'\d+(?:[.,]\d+)?\s*%', r'\d{1,2}/\d{1,2}(?:/\d{2,4})?'):
        claims = {x.replace(' ', '') for x in re.findall(unit, value)}
        if claims and not claims <= {x.replace(' ', '') for x in re.findall(unit, source)}:
            return False
    # Matching individual digits alone would allow a model to swap the hour
    # and minute, or the month and day of a different date in the source.
    for token in re.findall(r'\b(?:\d{4}-\d{2}-\d{2}|\d{1,2}\.\d{1,2}\.\d{4}|\d{1,2}:\d{2})(?!\d)', value):
        if not re.search(r'(?<!\d)' + re.escape(token) + r'(?!\d)', source):
            return False
    return True


# Unsupported specificity can sound more convincing than a factual short
# answer. Treat newly invented roles and relative dates as a failed summary.
CONCRETE_TERMS = words(
    r'landlord|tenant|employer|lawyer|law firm|doctor|attorney|professor|banker|'
    r'weekend|yesterday|tonight|this week|next week|last week|next month|last month|'
    r'monday|tuesday|wednesday|thursday|friday|saturday|sunday|security report|'
    r'bankruptcy|penalty|court order|legal action|fraudulent|scam|identity theft|'
    r'missing|rejected|accepted|shortlisted|hired|awarded|won'
)


def has_unverified_day(text, source):
    """A translation can reverse today and tomorrow even with no numbers."""
    days = {'today': 0, 'danas': 0, 'tomorrow': 1, 'sutra': 1}
    claimed = {days[serbian_latin(x).lower()] for x in DIRECT_DAY.findall(text)}
    if not claimed:
        return False
    return not claimed <= {days[serbian_latin(x).lower()] for x in DIRECT_DAY.findall(source)}


def safe_text(text, source, *, action=False):
    if (
        not text
        or URL.search(text)
        or MODEL_DIRECTION.search(text)
        or UNSAFE.search(text)
        or redact(text) != text
        or not supported_numbers(text, source)
        or has_unverified_day(text, source)
        or any(term.casefold() not in source.casefold() for term in CONCRETE_TERMS.findall(text))
        or re.search(
            r'\[(?:redacted|address|link)\]|<\||\b(?:AI assistant|priority (?:low|normal|urgent|important))\b',
            text,
            re.I,
        )
    ):
        return ''
    if action and re.search(r'\blet me know\b', text, re.I):
        text = re.sub(r'\b(?:please )?let me know\b', 'Tell the sender', text, flags=re.I)
    if action and (
        NO_ACTION.match(text)
        or SENSITIVE.search(text)
        or NON_REQUIRED.search(text)
        or re.search(
            r'^(?:please )?(?:pay|buy|install|share|enter|forward your|order now|log in|sign in)\b', text, re.I
        )
        or OPTIONAL_CTA.search(text)
        or len(text) > 155
    ):
        return ''
    text = concise(text, 155 if action else 220)
    return text[:1].upper() + text[1:]


def choose_prediction(predictions, subject, parts):
    """Choose a single account of the message, favoring grounded obligations.

    This score only selects the wording. It never chooses a deadline. An
    unsupported high rating in the footer has no advantage over the opening.
    """
    candidates = []
    for prediction, part in zip(predictions, parts, strict=True):
        answer = dict(prediction)
        quote = answer.pop('evidence', '')
        proof = contains_quote(quote, subject, part)
        action = bool(answer.get('action')) and not NO_ACTION.match(answer['action'])
        duty = bool(
            proof and (TASK_VERB.search(quote) or POSSIBLE_RISK.search(quote) or REQUEST_CONTEXT.search(quote))
        )
        weight = (
            4
            if duty
            else 3
            if action and proof
            else 2
            if action and (TASK_VERB.search(part) or POSSIBLE_RISK.search(part))
            else 1
            if proof
            else 0
        )
        answer['_proof'] = proof
        answer['_duty'] = duty
        candidates.append(((weight, ORDER.index(answer['priority']) if weight >= 2 else 0), answer))
    return max(candidates, key=lambda x: x[0])[1]


EVENT_SUMMARY = {
    'locked': 'The sender reports that access to your account was blocked.',
    'password': 'The sender reports a password change on your account.',
    'recovery': 'The sender reports a change to your account recovery details.',
    'two-factor': 'The sender reports a change to two-factor authentication on your account.',
    'blocked': 'The sender reports that a sign-in attempt was blocked.',
    'attempt': 'The sender reports an attempted sign-in to your account.',
    'login': 'The sender reports a sign-in to your account. Check whether it was you.',
}


SHORT_REQUEST = re.compile(
    r'^(?P<verb>confirm|submit|upload|complete|send|provide|review|check|sign(?: and return)?|'
    r'reply to confirm|respond to confirm) (?:us |me )?'
    r'(?P<object>(?:a copy of )?(?:(?:your|the|a|an|this) )?(?:[\w-]+ ){0,3}'
    r'(?:report|form|application|document|file|signed copy|contract|agreement|lease|invoice|'
    r'attendance|appointment|availability|reservation|order|proof of (?:residency|address|income)|'
    r'photos?|changes|corrections|suggestions|questionnaire|signed lease|photo release|'
    r'visit|proposal|slides|draft|copy|plan|postal address))'
    r'(?=$|[?.!,]| (?:by|within|before|no later than|at|on|to keep|tomorrow|today)\b)',
    re.I,
)
UNSAFE_OBJECT = words(
    r'pin|key|account|passport|bank|credit|social security|password|code|auth|login|secret|payment'
)


def specific_request(demand):
    """Use a short, safe source phrase if the model missed the requested task."""
    request = demand.request
    match = SHORT_REQUEST.match(request)
    if match and not UNSAFE_OBJECT.search(match['object']):
        step = match['verb'].capitalize() + ' ' + match['object']
        return safe_text(step + '.', request, action=True)
    # Preserve the difference between returning a signed form and signing it.
    text = serbian_latin(request).casefold()
    if demand.kind == 'reply' and PERSONAL_QUESTION.search(text):
        return (
            'Tell the sender which option you prefer.'
            if 'prefer' in text
            else 'Let the sender know whether you are available.'
        )
    if re.search(r'\bugovor\b', text):
        if demand.kind == 'send' and re.search(r'\bpotpisan\w*\b', text):
            return 'Send the signed contract.'
        if demand.kind == 'sign':
            if re.search(r'\bvratite\b', text):
                return 'Sign and return the contract.'
            return 'Sign the contract.'
    if demand.kind == 'send' and re.search(r'\bizve[šs]taj\w*\b', text):
        if re.search(r'\b(?:nov\w*|a[žz]uriran\w*|izmenjen\w*)\b', text):
            return 'Send the updated report.'
        return 'Send the report.'
    if demand.kind == 'confirm' and re.search(r'\btermin\w*\b', text):
        return 'Confirm the appointment.'
    if demand.kind == 'send' and re.search(r'\bponudu\b', text):
        return 'Send the requested offer.'
    if demand.kind == 'review' and re.search(r'\bizve[šs]taj\b', text):
        return 'Review the report and send corrections.' if 'ispravk' in text else 'Review the report.'
    return ''


def worded_request(demand, proposed):
    if demand.kind in ('payment', 'cutoff', 'pickup'):
        return REQUEST_LABEL[demand.kind]
    if demand.kind == 'approve':
        plan = re.match(
            r'approve ((?:the |your )?(?:[\w-]+ ){0,2}(?:plan|request|proposal|design|budget))\b',
            demand.request,
            re.I,
        )
        if plan:
            return 'Review ' + plan[1] + ' for approval.'
        return REQUEST_LABEL['approve']
    if demand.kind == 'update' and re.search(
        r'\b(?:verify|account|billing|security|profile)\b', demand.request, re.I
    ):
        return PROVIDER_ACTION
    if demand.sensitive:
        return PROVIDER_ACTION
    if specific := specific_request(demand):
        return specific
    if (
        proposed
        and len(proposed.split()) >= 2
        and not re.search(
            r'^(?:pay|purchase|buy|install|send money|unsubscribe|subscribe|read more|shop|trust)\b',
            proposed,
            re.I,
        )
    ):
        return proposed
    return REQUEST_LABEL[demand.kind]


def scheduled_summary(demand, due, action):
    if action == REQUEST_LABEL['reply']:
        return 'The sender is waiting for a response.'
    if demand.kind == 'payment':
        return f'Payment is due by {due_label(due)}.' if due else 'The sender reports an outstanding payment.'
    if demand.kind == 'cutoff':
        if due and due[1] is not None:
            return f'The provider warns of a service interruption by {due_label(due)}.'
        return 'The provider warns of a possible service interruption.'
    if demand.kind == 'pickup':
        return 'Your parcel is ready for pickup.'
    if demand.sensitive:
        return 'The sender asks for an update to your details.'
    return 'The sender asks you to ' + action[0].lower() + action[1:].rstrip('.!') + '.'


def obligation(facts, summary, proposed, now):
    due = facts.earliest
    urgent = bool(due and due[1] and due[1].timestamp() - now.timestamp() <= DEADLINE_WINDOW)
    immediate = any(d.immediate for d in facts.demands)
    primary = next((d for d in facts.demands if due and d.deadline == due), facts.demands[0])
    action = worded_request(primary, proposed)
    reason = 'The sender asks you to take action.'
    if due and due[1]:
        reason = (
            'The stated deadline is within 48 hours or has passed.'
            if urgent
            else 'The stated deadline is more than 48 hours away.'
        )
    elif primary.kind == 'payment':
        reason = 'The message reports an outstanding or failed payment.'
    if immediate:
        reason = 'The message reports an overdue payment or requests immediate action.'
    if primary.kind == 'cutoff':
        reason = 'The provider warns that service may be interrupted.'
    # Reconcile inconsistent tenses. The model cannot claim a pending request
    # was fulfilled or a future date has passed.
    late = bool(due and due[1] and due[1].timestamp() < now.timestamp())
    if not late and not immediate:
        if LATE.search(action) or (not urgent and PRESSURE.search(action)):
            action = worded_request(primary, '')
        if LATE.search(summary) or (not urgent and PRESSURE.search(summary)):
            summary = ''
    # Do not turn a request to send an already signed document into a
    # signature request or a claim that an agreement expires.
    if (
        primary.kind == 'send'
        and 'signed' in action.casefold()
        and re.search(
            r'\b(?:sign|expires?|expiring|ago|signed off|needs a reply|confirm receipt)\b', summary, re.I
        )
    ):
        summary = ''
    if primary.kind == 'send' and (
        re.search(r'\b(?:i|we|the sender) (?:can|will|shall|would) send\b', summary, re.I)
        or ('report' in action.casefold() and 'report' not in summary.casefold())
    ):
        summary = ''
    if primary.kind in ('send', 'review', 'sign', 'submit', 'confirm') and any(
        term in action.casefold() and term not in summary.casefold()
        for term in ('contract', 'agreement', 'lease', 'appointment', 'signed copy', 'report')
    ):
        summary = ''
    if primary.kind == 'approve' and not re.search(r'\b(?:approv\w*|authori[zs]\w*)\b', summary, re.I):
        summary = ''
    if primary.kind == 'confirm' and not re.search(
        r'\b(?:confirm\w*|acknowledg\w*|verif\w*|rsvp)\b', summary, re.I
    ):
        if re.search(r'\b(?:invited|invitation)\b', summary, re.I) and 'attendance' in action.casefold():
            summary = summary.rstrip(' .') + '. The sender asks you to confirm attendance.'
        else:
            summary = ''
    if (
        not summary
        or PENDING_CONFLICT.search(summary)
        or primary.kind == 'cutoff'
        or re.search(r'\b(?:recipient|user) (?:has )?paid\b', summary, re.I)
    ):
        summary = scheduled_summary(primary, due, action)
    payments = [d for d in facts.demands if d.kind == 'payment']
    requests = [d for d in facts.demands if d.kind not in ('payment', 'cutoff')]
    if payments and primary.kind == 'payment' and facts.balance and not requests:
        exact = facts.balance.rstrip('.')
        if (
            amounts_in(summary) != {amount_value(facts.balance)}
            or PENDING_CONFLICT.search(summary)
            or re.search(r'\b(?:iznosi|uplatiti|morate)\b', summary, re.I)
        ):
            if due and due[1]:
                summary = f'The stated payment of {exact} is due by {due_label(due)}.'
            else:
                summary = f'The sender reports an outstanding balance of {exact}.'
    if primary.kind == 'payment' and due and due[1] and facts.promotion:
        # The date or amount for an optional early-payment discount may be
        # different from the balance deadline. Show the latter in both views.
        amount = ' of ' + facts.balance.rstrip('.') if facts.balance else ''
        summary = f'Payment{amount} is due by {due_label(due)}.'
    if payments and requests and primary.kind != 'cutoff':
        request = earliest_deadline([d.deadline for d in requests if d.deadline])
        payment = earliest_deadline([d.deadline for d in payments if d.deadline])
        if request and payment and request[1] and payment[1] and request[1] != payment[1]:
            summary = f'Requested action by {due_label(request)}. Payment due by {due_label(payment)}.'
        action = 'Review the request and check the balance directly with the provider.'
    if (
        facts.failed_payment
        and primary.kind != 'cutoff'
        and not any(d.kind != 'update' or not d.sensitive for d in requests)
    ):
        summary = 'The sender reports a failed payment.'
        if requests:
            summary += ' They ask you to update your billing details.'
        action = 'Check the payment status directly with the provider.'
        reason = 'The payment failed.' if not due and not immediate else reason
    return ('urgent' if urgent or immediate else 'important'), summary, action, reason


IMPLIED_TASK = words(
    r'you (?:must|need to|should|have to|are required to)|we need your|(?:recipient|user) needs to|'
    r'(?:action|response|reply|registration|confirmation|payment) (?:is )?(?:required|needed)|shop now|order now|'
    r'please (?:reply|respond|confirm|update|submit|send|sign|share|pay)|awaiting your'
)


def optional_summary(summary, source):
    """Optional offers and requests must not read like obligations."""
    if re.search(r'\b(?:survey|feedback|anket\w*|анкет\w*)\b', source, re.I) and (
        not summary or IMPLIED_TASK.search(summary) or NON_REQUIRED.search(source)
    ):
        return 'The sender invites you to give feedback. Participation is optional.'
    if re.search(
        r'\b(?:newsletter|digest|article) explains\b.{0,120}\b(?:security|passwords?|sign[ -]?in)\b',
        source,
        re.I,
    ):
        return 'The message shares information about account security.'
    if re.search(r'\b(?:security|sign[ -]?in|log[ -]?in|passwords?|credentials?)\b', summary, re.I):
        if EDUCATION.search(source) or re.search(r'\b(?:security|password) tips\b', source, re.I):
            return 'The message shares information about account security.'
        # A password article or a login link in a footer is not an incident.
        return ''
    if EDUCATION.search(source) and re.search(r'\b(?:security|sign[ -]?in|login|password)\b', source, re.I):
        return 'The message shares information about account security.'
    if (
        IMPLIED_TASK.search(summary)
        or PRESSURE.search(summary)
        or LATE.search(summary)
        or re.search(r'\b(?:scam|fraudulent|emergency|breach)\b', summary, re.I)
    ):
        return ''
    return summary


# When the model drops a rescheduled time or invents a number, prefer
# a short factual clause from the visible body. Never copy a call to action.
SCHEDULE_CHANGE = re.compile(
    r'^\s*(?P<change>(?:Your|The) (?:\w+ ){0,2}'
    r'(?:train|flight|bus|appointment|interview|booking|departure|meeting) '
    r'(?:(?:now |will now )(?:leaves?|departs?|starts?|arrives?|begins?)|'
    r'(?:has been |is |was )?(?:moved|rescheduled|changed)) '
    r'(?:at |to )?(?:\d{1,2}:\d{2}(?:\s*(?:am|pm))?)'
    r'(?: (?:instead of|from) \d{1,2}:\d{2}(?:\s*(?:am|pm))?)?)[.!](?=\s|$)',
    re.I,
)


def plain_update(body):
    changed = SCHEDULE_CHANGE.match(body)
    if changed:
        return safe_text(changed['change'] + '.', body)
    statement = re.match(
        r'^\s*((?:I|We) (?:will|plan to|intend to|asked) [^.!?\n]{8,118})[.!](?=\s|$)', body, re.I
    )
    if statement and not (
        IMPLIED_TASK.search(statement[1])
        or SENSITIVE.search(statement[1])
        or re.search(r'\b(?:you|please|instructions?|urgent|action|ignore)\b', statement[1], re.I)
    ):
        if quote := safe_text(statement[1], body):
            return 'The sender writes, “' + quote + '.”'
    return ''


def delivery_summary(body):
    text = serbian_latin(body)
    if re.search(r'\b(?:po[šs]iljk\w*|paket)\b', text, re.I):
        expected = re.search(
            r'\b(?:sti[žz]e|o[čc]ekuje se|bi[ćc]e (?:dostavljen\w*|isporu[čc]en\w*))'
            r'(?: vam)? (danas|sutra)\b',
            text,
            re.I,
        )
        if expected:
            day = 'today' if expected[1].casefold() == 'danas' else 'tomorrow'
            return f'Your parcel is expected {day}.'
    return ''


def receipt_summary(body):
    """A receipt establishes who has the document, not a decision about it."""
    text = serbian_latin(body)
    if re.search(
        r'\b(?:your application (?:has been |was |is )received|'
        r'(?:we (?:have )?received your application|primili smo va[šs]u prijavu))\b',
        text,
        re.I,
    ):
        return 'The sender confirms receipt of your application.'
    if re.search(r'\b(?:we (?:have )?received your documents|primili smo va[šs]a dokumenta)\b', text, re.I):
        return 'The sender confirms receipt of your documents.'
    return ''


def decide(answer, facts: Evidence, subject, body, received, now, *, complete=True):
    """Apply evidence and policy after inference. Never register an AI date."""
    raw = answer['priority']
    source = subject + '\n' + body
    summary = safe_text(answer['summary'], source)
    proposed = safe_text(answer['action'], source, action=True)
    notes = []
    deadline = 'Not stated'
    action = 'None'
    priority = raw
    reason = 'The message contains an update without a required next step.'
    current = bool(received and -300 <= now.timestamp() - received.timestamp() <= DEADLINE_WINDOW)
    if facts.demands:
        if (
            any(d.kind == 'payment' for d in facts.demands)
            and not facts.balance
            and len(amounts_in(source)) > 1
        ):
            if amounts_in(summary):
                summary = ''
            notes.append(
                'Different amounts appear in the message. Verify the current balance with the provider.'
            )
        priority, summary, action, reason = obligation(facts, summary, proposed, now)
        chosen = facts.earliest
        if chosen:
            deadline = chosen[0]
            if chosen[1] is None:
                notes.append('The time could not be anchored to delivery. Check the original message.')
            for label, instant in facts.dates:
                if label != deadline and (not instant or instant != chosen[1]):
                    notes.append(
                        f'Only the first deadline is tracked. Also check {label} in the original email.'
                    )
        elif any(
            re.search(
                r'\b(?:by|before|within|do|до|u roku od|у року од)\s+(?:\d|'
                r'tomorrow|today|danas|sutra|данас|сутра|monday|tuesday|wednesday|thursday|'
                r'friday|saturday|sunday|noon|midnight|end of day)',
                d.request,
                re.I,
            )
            for d in facts.demands
        ):
            notes.append('Check the requested timing in the original. No reliable reminder time was found.')
    if facts.security:
        if current:
            priority = 'urgent'
        elif priority != 'urgent' or not facts.demands:
            priority = 'important'
        reason = (
            'The message reports a recent account security event.'
            if current
            else 'An account event needs review. Its timing is old or uncertain.'
        )
        action = ACCOUNT_ACTION
        summary = EVENT_SUMMARY.get(
            facts.account_event, 'The sender reports an account security event. Review recent activity.'
        )
    elif facts.credential_request:
        if priority != 'urgent' or not facts.demands:
            priority = 'important'
        summary = 'The sender asks for sensitive information. Verify the request independently.'
        action = 'Use the official service directly. Do not share credentials.'
        reason = 'The message asks for sensitive details.'
    elif facts.demands:
        pass
    elif complete and facts.code and not facts.promotion:
        priority = 'normal'
        if re.search(
            r'\b(?:delivery|pickup|parcel|collection) code\b|kod za preuzimanje', serbian_latin(source), re.I
        ):
            summary = 'The message contains a delivery or collection code. Keep it private.'
            reason = 'A code for a delivery does not imply a deadline.'
        else:
            summary = 'The message contains a one-time verification code. Keep it private.'
            reason = 'The code’s expiry does not require a reminder.'
    elif complete and facts.routine_bulk:
        priority = 'low'
        reason = (
            'The offer is optional.'
            if facts.promotion
            else 'This is an informational subscription or social update.'
        )
        summary = optional_summary(summary, source)
    elif complete and (
        facts.paid or facts.automatic or facts.resolved or facts.receipt or facts.direct or facts.informational
    ):
        priority = 'normal'
        if facts.paid and facts.balance and amount_value(facts.balance)[0] == '0.00':
            reason = 'The stated balance is zero.'
            summary = 'The sender reports no outstanding balance.'
        elif facts.waived:
            reason = 'The sender explicitly says no payment is needed.'
            summary = 'The sender says no payment is needed.'
        elif facts.paid:
            reason = 'The sender reports payment already received.'
            if (
                not summary
                or LATE.search(summary)
                or re.search(
                    r'\b(?:pay now|unpaid|payment due|you (?:were|have been|are) paid)\b', summary, re.I
                )
            ):
                summary = 'The sender confirms that payment was received.'
        elif facts.automatic:
            reason = 'Payment is scheduled automatically.'
            summary = (
                f'The sender says {facts.balance.rstrip(".")} will be collected automatically.'
                if facts.balance
                else 'The sender says payment will be collected automatically.'
            )
        elif (
            facts.receipt
            and (received_notice := receipt_summary(body))
            and not re.search(
                r'\b(?:accepted|approved|rejected|denied|shortlisted|odbijen\w*|odobren\w*)\b', body, re.I
            )
        ):
            summary = received_notice
        elif facts.resolved:
            reason = 'The current message confirms or closes the matter.'
            if SCHEDULE_CHANGE.match(body):
                summary = plain_update(body) or summary
            if re.search(r'\b(?:potvr[đd]en|потврђен)\w*\b', body, re.I) and re.search(
                r'\b(?:termin|термин)\b', body, re.I
            ):
                summary = 'The sender confirms your appointment. No further confirmation is needed.'
            elif (
                not summary
                or PRESSURE.search(summary)
                or IMPLIED_TASK.search(summary)
                or re.search(
                    r'\b(?:reminder to|still (?:need|awaiting)|please (?:sign|reply|confirm)|deadline to)\b',
                    summary,
                    re.I,
                )
            ):
                summary = (
                    'The sender says no further action is needed.'
                    if NON_REQUIRED.search(source)
                    else 'The sender says the earlier request is settled.'
                )
    else:
        priority, action, reason = model_decision(answer, facts, source, body, proposed, complete, current)
    if not complete and deadline != 'Not stated':
        deadline = 'Not stated'
        notes.append('Incomplete content. Check the timing in the original email before relying on a reminder.')
    if not complete and ORDER.index(raw) > ORDER.index(priority):
        priority = raw
        reason = 'The message was incomplete. Check the original before acting.'
        if raw in ('important', 'urgent') and action == 'None':
            action = 'Review the original email.'
    if priority in ('low', 'normal') and action == 'None':
        if (LATE.search(summary) and not LATE.search(source)) or (
            IMPLIED_TASK.search(summary) and not NON_REQUIRED.search(summary)
        ):
            summary = ''
        summary = re.sub(r'^We have received\b', 'The sender has received', summary, flags=re.I)
    if not summary and priority == 'normal' and not facts.protected:
        summary = delivery_summary(body) or plain_update(body)
    if not summary and facts.promotion and priority == 'low':
        discount = re.search(r'\b(\d{1,2})\s*%\s*(?:off|discount|popust)', source, re.I)
        if not discount and re.search(r'\bpopust\w*\b', serbian_latin(source), re.I):
            discount = re.search(r'\b(\d{1,2})\s*%', source)
        if discount and source.count('%') == 1:
            qualifier = 'up to ' if re.search(r'\b(?:up to|do)\s*\d{1,2}\s*%', source, re.I) else ''
            summary = f'The sender advertises a discount of {qualifier}{discount[1]}%.'
        elif re.search(r'\b(?:coupon|voucher)\b', source, re.I):
            summary = 'The sender offers a coupon. Redemption is optional.'
    if not summary:
        topic = safe_text(for_model(subject), source)
        if priority in ('low', 'normal') and (IMPLIED_TASK.search(topic) or PRESSURE.search(topic)):
            topic = ''
        summary = topic or 'Open the original message for details.'
    return dict(
        priority=priority, summary=concise(summary, 240), action=action, deadline=deadline, reason=reason
    ), notes


def model_decision(answer, facts, source, body, proposed, complete, current):
    """Handle wording outside the local patterns without accepting invented tasks."""
    kind, raw = answer.get('kind', ''), answer['priority']
    proof = answer.get('_proof', False)
    task = bool(
        TASK_VERB.search(body)
        or REQUEST_CONTEXT.search(body)
        or (kind == 'request' and '?' in body)
        or answer.get('_duty')
    )
    risk = bool(POSSIBLE_RISK.search(source)) and not EDUCATION.search(source)
    if risk and (kind == 'security' or raw in ('urgent', 'important')):
        return (
            'urgent' if current and raw == 'urgent' else 'important',
            ACCOUNT_ACTION,
            'The message raises a possible account security issue.',
        )
    if kind == 'bill' and proof and not facts.bulk and raw in ('important', 'urgent'):
        return 'important', PROVIDER_ACTION, 'The message appears to concern an unpaid bill.'
    optional = bool(NON_REQUIRED.search(body) or SALES.search(body) or OPTIONAL_CTA.search(body))
    if not optional and (task or (proof and kind == 'request' and proposed and not facts.bulk)):
        if raw in ('urgent', 'important') or kind == 'request' or (proposed and proof):
            priority = 'urgent' if raw == 'urgent' and IMMEDIATE.search(body) and task else 'important'
            action = proposed or 'Check the sender’s request in the original email.'
            return priority, action, 'The sender appears to be waiting for your response.'
    if raw == 'urgent' and not complete:
        return raw, 'Check the original email.', 'Possible urgency in an incomplete message.'
    if facts.bulk and not task and kind in ('promotion', 'newsletter', 'social'):
        return 'low', 'None', 'Optional mailing list or social update.'
    if raw == 'low':
        return 'low', 'None', 'The message appears to be informational or optional.'
    if raw in ('important', 'urgent') and not (
        facts.bulk or optional or kind in ('code', 'receipt', 'promotion', 'newsletter', 'social')
    ):
        return 'important', 'None', 'The message may merit attention, but no specific task was verified.'
    return 'normal', 'None', 'No outstanding action was identified.'
