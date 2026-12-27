"""Discover and classify incoming mail before optional local enrichment."""
from datetime import datetime
import json
import time

import mail_classifier_v4 as ai
import mail_delivery as delivery
import mail_language as language
import mail_preferences as interests
import mail_priority_feedback as feedback
import mail_reliability as reliability
import mail_reminders as reminders
import mail_security as security
from mail_store import get_state, received_timestamp, save_failure, save_success

QUERY = "in:inbox"
FRESH_MAIL_WINDOW = 24 * 3600
MAX_ATTEMPTS = reliability.MAX_ATTEMPTS
MAX_PAGES = reliability.MAX_PAGES


def eligible(state, now):
    return state is None or (state['status'] == 'failed' and
                             state['attempts'] < MAX_ATTEMPTS and state['retry_at'] <= now)


def candidates(api, db, account, query, limit):
    """Paginate past cached messages instead of repeatedly looking at the top five."""
    page_token = None
    seen = set()
    chosen = []
    now = time.time()
    for _ in range(MAX_PAGES):
        kwargs = dict(userId='me', q=query, maxResults=100, includeSpamTrash=False)
        if page_token:
            kwargs['pageToken'] = page_token
        response = api.list(**kwargs).execute(num_retries=2)
        for item in response.get('messages', []):
            mid = item['id']
            if mid in seen:
                continue
            seen.add(mid)
            state = get_state(db, account, mid)
            if eligible(state, now):
                chosen.append((mid, state['attempts'] if state else 0))
                if len(chosen) >= limit:
                    return chosen, False
        page_token = response.get('nextPageToken')
        if not page_token:
            return chosen, False
    return chosen, bool(page_token)


def scan(api, db, account, args, *, notify, log):
    scan_now = time.time()
    health = getattr(args,'health',None)
    def pulse(stage):
        if health: health.pulse(stage)
    catchup = not args.recheck_cached and args.query == QUERY
    if catchup:
        covered = getattr(args,'_covered_this_scan',None)
        if covered is None:
            covered = reliability.discover(api,db,account,scan_now,days=getattr(args,'initial_lookback_days',1),pulse=lambda:pulse('gmail-discovery'))
        chosen, truncated = reliability.pending(db,account,args.limit,scan_now), False
        log(f'Durable inbox queue: {reliability.backlog(db,account)} pending; discovered through '+datetime.fromtimestamp(covered).astimezone().isoformat(timespec='seconds'))
    elif args.recheck_cached:
        rows = db.execute("SELECT message_id, attempts FROM mail WHERE account=? AND status='done' ORDER BY updated_at DESC LIMIT ?", (account, args.limit)).fetchall()
        chosen, truncated = [(row['message_id'], row['attempts']) for row in rows], False
    else:
        # Explicit custom searches remain separate from normal catch-up.
        chosen, truncated = candidates(api, db, account, args.query, args.limit)
    if truncated:
        log('Search page limit reached; older matching emails may not have been checked.')
    if not chosen:
        log('No saved successful emails to recheck.' if args.recheck_cached else 'No eligible unprocessed emails in this search (cached or pending retry messages skipped).')
        return 0, 0
    completed = failed = 0
    interest_queue = []
    language_queue = []
    for index, (mid, previous_attempts) in enumerate(chosen, 1):
        sender = subject = '(unavailable)'
        log(f'[{index}/{len(chosen)}] Checking email...')
        # API-wide errors should stop this scan rather than consuming each mail retry.
        pulse('gmail-fetch')
        try:
            message = api.get(userId='me', id=mid, format='full').execute(num_retries=2)
        except Exception as exc:
            if catchup and getattr(getattr(exc,'resp',None),'status',None) in (404,410):
                save_failure(db,account,mid,sender,subject,MAX_ATTEMPTS,'Message no longer available; review manually.')
                failed+=1
                log('Message removed or unavailable; recorded for review, continuing.')
                continue
            raise
        received = received_timestamp(message)
        recent = received is not None and received >= scan_now - FRESH_MAIL_WINDOW and received <= scan_now + 300
        notify_new = not args.no_notify and not args.recheck_cached and recent
        if not recent:
            log('Historical or unverified receipt time: no new-email alerts.')
        meta = ai.headers(message.get('payload', {}))
        sender = ai.clipped(ai.clean(meta.get('from', '(unknown)')), 300)[0]
        subject = ai.clipped(ai.clean(meta.get('subject', '(no subject)')), 500)[0]
        try:
            pulse('ollama-classification')
            start = time.monotonic()
            with feedback.classification(db,account,mid,sender,subject) as trace:
                if trace.examples and args.debug: log(f'Priority feedback: {len(trace.examples)} relevant local example(s).')
                result, warnings = ai.analyze(message, model=args.model, debug=args.debug)
            log(f'Classification time: {time.monotonic()-start:.1f}s')
        except (ValueError, UnicodeError) as exc:
            # Invalid AI output and unreadable emails remain UNKNOWN, not normal.
            if args.recheck_cached:
                failed += 1
                log('Recheck failed; previous saved result retained for manual review.')
                continue
            attempts = previous_attempts + 1
            error = ai.clean(str(exc))[:500]
            save_failure(db, account, mid, sender, subject, attempts, error, message=message)
            failed += 1
            log('UNKNOWN priority. See local history for details.')
            if attempts < MAX_ATTEMPTS:
                log(f'Retry in at least {15 * (2 ** (attempts - 1))} minutes.')
            else:
                log('Retry limit reached. Review this email manually; it remains UNKNOWN.')
            if attempts == 1 or attempts == MAX_ATTEMPTS:
                notify('Email needs manual review', 'The assistant could not classify an email. Check Gmail or the local history.',
                       enabled=notify_new and not reminders.quiet(db), urgent=False)
            continue
        save_success(db, account, mid, sender, subject, result, warnings, previous_attempts + 1,
                     message=message, trace=trace,
                     alert_until=received + FRESH_MAIL_WINDOW if notify_new else None)
        # Read the effective saved rating (sender policy + per-message feedback).
        saved=db.execute('SELECT priority,summary,action,deadline,reason,warnings FROM mail WHERE account=? AND message_id=?',(account,mid)).fetchone()
        result={k:saved[k] for k in ('priority','summary','action','deadline','reason')}
        warnings=json.loads(saved['warnings'] or '[]')
        report=security.get(db,account,mid)
        if report and report['level'] in ('review','caution'):
            log('Security review: '+report['level']+'; '+str(len(report['signals']))+' local signal(s). See dashboard.')
        completed += 1
        log('Priority: ' + result['priority'].upper())
        if warnings:
            log(f'Classification notes: {len(warnings)}. See local history for details.')
        if result['priority'] == 'urgent':
            if notify_new:
                delivery.send_urgent(db, account, mid, notify)
            else:
                log('Urgent classification saved without a new-email notification.')
        # Let all primary classifications/urgent alerts finish before optional enrichment.
        if result['priority'] in ('normal','low') and not getattr(args,'no_interest_ai',False):
            interest_queue.append((mid,message,result,warnings))
        if not getattr(args,'no_language_ai',True):
            language_queue.append((mid,message,result['summary']))
        log('-' * 60)
    for mid,message,result,warnings in interest_queue:
        try:
            pulse('ollama-interests')
            interests.learn_message(db,account,mid,message,result,warnings,ai=ai,model=args.model,debug=args.debug)
        except (ValueError,UnicodeError,RuntimeError) as exc:
            log('Interest learning failed; primary classification retained.')
            if isinstance(exc,RuntimeError) and health: raise reliability.ServiceError('ollama') from exc
    # Language enrichment is presentation-only and runs after primary alerts.
    for mid,message,summary in language_queue:
        try:
            language.analyze_new(db,account,mid,message,summary,ai=ai,model=args.model,
                pulse=lambda:pulse('ollama-language'))
        except (ValueError,TypeError,KeyError,AttributeError,UnicodeError,RuntimeError) as exc:
            log('Optional language analysis unavailable; original summary retained.')
            if isinstance(exc,RuntimeError): break
    if catchup: reliability.prune_queue(db,account)
    if args.recheck_cached:
        log(f'Recheck: {completed} updated; {failed} failed (old results retained).')
    else:
        log(f'Scan: {completed} analyzed; {failed} unknown. This is not a check of the entire mailbox.')
    return completed, failed
