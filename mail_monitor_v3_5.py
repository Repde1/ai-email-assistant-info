#!/usr/bin/env python3
"""Read-only Gmail monitor with persistent deadline tracking, using check_mail_v3.py and Ollama.
Includes a daily local-cache digest at 09:00. No new dependencies. Run one instance in your existing project directory.
"""
from __future__ import annotations

import argparse
from contextlib import closing
from datetime import datetime
import fcntl
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time

import mail_classifier_v4 as ai
import mail_reliability as reliability
import mail_preferences as interests
import mail_priority_feedback as feedback
import mail_sender_intelligence as senders
import mail_threads as threads
import mail_language as language
import mail_subscriptions as subscriptions
import mail_productivity as productivity
import mail_reminders as reminders
import mail_security as security
import mail_mobile as mobile
import mail_delivery as delivery
import mail_scan
# Keep existing CLI helpers and user scripts compatible with the monitor module.
from mail_scan import QUERY, FRESH_MAIL_WINDOW, MAX_ATTEMPTS, candidates, eligible
from mail_store import (DB_PATH, NO_ACTION, get_state, open_db, parse_deadline, received_timestamp,
                        record_receipt, save_failure, save_success, seed_cached,
                        track_result, trackable, verified_due)

ROOT = Path(__file__).resolve().parent
OVERDUE_GRACE = 24 * 3600
DEADLINE_WINDOW = reminders.WINDOW


def log(text):
    print(text, flush=True)


def _desktop_notify(title, body, enabled=True, urgent=True):
    # Only fixed notification text, never untrusted email text or commands.
    if not enabled:
        return False
    binary = shutil.which('notify-send')
    if not binary:
        log('Desktop notifications unavailable (notify-send not installed). See terminal/history.')
        return False
    try:
        subprocess.run([binary, '-a', 'AI Mail Assistant', '-u',
                        'critical' if urgent else 'normal', '--', title, body],
                       check=True, timeout=10, stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL)
        return True
    except (OSError, subprocess.SubprocessError):
        log('Desktop notification failed. See terminal/history.')
        return False


def notify(title, body, enabled=True, urgent=True):
    """Accept locally on desktop and/or in the durable mobile outbox."""
    if not enabled:
        return False
    queued = False
    try:
        queued = mobile.queue_notice(title)
    except (OSError, ValueError, sqlite3.Error, RuntimeError):
        log('Mobile notification could not be queued. Desktop alerts remain enabled.')
    desktop = _desktop_notify(title, body, enabled=True, urgent=urgent)
    return desktop or queued


def send_tracked_alert(db, task_id, enabled=True):
    return enabled and delivery.send_deadline(db, task_id, notify)


def advance_deadlines(db, enabled=True, now=None):
    """Promote approaching or recently overdue tasks, not stale expired deadlines."""
    now = time.time() if now is None else now
    rows = db.execute('''SELECT d.id FROM deadline_tasks d JOIN mail m
        ON m.account=d.account AND m.message_id=d.message_id
        WHERE d.active=1 AND d.completed_at IS NULL AND d.due_at BETWEEN ? AND ?
        AND m.status='done' AND m.priority IN ('important','urgent')
        ORDER BY d.due_at,d.id''', (now-OVERDUE_GRACE, now+DEADLINE_WINDOW)).fetchall()
    promoted = alerts = 0
    for item in rows:
        task_id = item['id']
        try:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('''SELECT d.*,m.priority,m.status FROM deadline_tasks d JOIN mail m
                ON m.account=d.account AND m.message_id=d.message_id WHERE d.id=?''', (task_id,)).fetchone()
            if not row or not row['active'] or row['completed_at'] is not None or not now-OVERDUE_GRACE <= row['due_at'] <= now+DEADLINE_WINDOW or row['status']!='done':
                db.commit()
                continue
            if row['priority'] == 'important' and feedback.override(db,row['account'],row['message_id']) is None:
                reason = ('Saved deadline overdue; verify the original email.' if row['due_at'] < now
                          else 'Saved deadline within 48 hours; verify the original email.')
                db.execute('UPDATE mail SET priority=?,reason=?,updated_at=? WHERE account=? AND message_id=?',
                           ('urgent',reason,now,row['account'],row['message_id']))
                db.execute('UPDATE deadline_tasks SET promoted=1 WHERE id=?', (task_id,))
                promoted += 1
                log(f'Deadline #{task_id} upgraded to URGENT ({row["source"]}).')
            db.commit()
        except BaseException:
            db.rollback()
            raise
        if row['priority'] in ('important','urgent'):
            alerts += int(send_tracked_alert(db, task_id, enabled=enabled))
    return promoted, alerts


def list_deadlines(db, now=None):
    now = time.time() if now is None else now
    rows = db.execute('''SELECT d.*,m.subject,m.priority FROM deadline_tasks d JOIN mail m
        ON m.account=d.account AND m.message_id=d.message_id
        WHERE d.active=1 ORDER BY d.completed_at IS NOT NULL,d.due_at,d.id''').fetchall()
    if not rows:
        log('No trackable saved deadlines. Unanchored or unclear dates require manual review.')
        return
    for row in rows:
        hours = (row['due_at'] - now)/3600
        state = ('COMPLETED' if row['completed_at'] is not None else
                 f'STALE by {-hours:.1f}h (no automatic alert)' if hours < -OVERDUE_GRACE/3600 else
                 f'OVERDUE by {-hours:.1f}h' if hours<0 else f'due in {hours:.1f}h')
        delivered = 'alert recorded' if row['alerted_at'] is not None else 'no alert recorded'
        log(f'#{row["id"]} | {state} | {datetime.fromtimestamp(row["due_at"]).astimezone().isoformat(timespec="minutes")} | {row["source"]} | {delivered}')
        log('  ' + ai.clean(row['subject']))
    log('Verify all dates in the original emails. Use --complete ID to stop deadline reminders.')


def _complete_deadline_locked(db, row):
    if not row or not row['active']:
        return False
    when=row['completed_at'] if row['completed_at'] is not None else time.time()
    productivity.record_completion(db,row['account'],row['message_id'],when)
    if reminders.exists(db):
        db.execute('DELETE FROM mail_snoozes WHERE account=? AND message_id=?',(row['account'],row['message_id']))
    if row['completed_at'] is not None:
        return True
    db.execute('UPDATE deadline_tasks SET completed_at=?,promoted=0 WHERE id=?', (when,row['id']))
    if row['promoted']:
        db.execute("""UPDATE mail SET priority='important',reason=?,updated_at=?
            WHERE account=? AND message_id=? AND status='done' AND priority='urgent'""",
            (row['base_reason'],when,row['account'],row['message_id']))
    return True


def complete_deadline(db, task_id):
    try:
        db.execute('BEGIN IMMEDIATE')
        row=db.execute('SELECT * FROM deadline_tasks WHERE id=?',(task_id,)).fetchone()
        ok=_complete_deadline_locked(db,row)
        db.commit()
        log(f'Deadline #{task_id} completed locally. Future deadline alerts suppressed.' if ok else 'No active deadline with that ID.')
        return ok
    except BaseException:
        db.rollback()
        raise


def complete_action(db, account, mid):
    """Complete an undated action, or its existing deadline, atomically."""
    try:
        db.execute('BEGIN IMMEDIATE')
        row=db.execute('SELECT * FROM mail WHERE account=? AND message_id=?',(account,mid)).fetchone()
        if row is None or row['status']!='done':
            db.commit(); return False
        deadline=db.execute('SELECT * FROM deadline_tasks WHERE account=? AND message_id=?',(account,mid)).fetchone()
        if deadline and deadline['active']:
            ok=_complete_deadline_locked(db,deadline)
        elif productivity.completion(db,account,mid) is not None or (deadline and deadline['completed_at'] is not None):
            ok=True
        elif productivity.actionable(row):
            productivity.record_completion(db,account,mid); ok=True
        else:
            ok=False
        if ok and reminders.exists(db):
            db.execute('DELETE FROM mail_snoozes WHERE account=? AND message_id=?',(account,mid))
        db.commit()
        return ok
    except BaseException:
        db.rollback(); raise


def scan(api, db, account, args):
    return mail_scan.scan(api, db, account, args, notify=notify, log=log)


def history(db, limit):
    counts = db.execute("SELECT COALESCE(priority,'unknown') AS p, COUNT(*) AS n FROM mail GROUP BY p ORDER BY p").fetchall()
    log('Local cache: ' + (', '.join(f"{row['p']}={row['n']}" for row in counts) or 'empty'))
    rows = db.execute('SELECT * FROM mail ORDER BY updated_at DESC LIMIT ?', (limit,)).fetchall()
    for row in rows:
        log('-' * 60)
        log(datetime.fromtimestamp(row['updated_at']).astimezone().isoformat(timespec='seconds'))
        log((row['priority'] or 'unknown').upper() + ' | ' + row['subject'])
        log('From: ' + row['sender'])
        if row['status'] == 'done':
            for key in ('summary', 'action', 'deadline', 'reason'):
                log(key.capitalize() + ': ' + (row[key] or ''))
            for warning in json.loads(row['warnings'] or '[]'):
                log('Note: ' + warning)
        else:
            log('UNKNOWN: ' + (row['error'] or ''))
            log(f"Failed attempts: {row['attempts']}/{MAX_ATTEMPTS}")
            if row['attempts'] < MAX_ATTEMPTS:
                log('Eligible for retry after: ' + datetime.fromtimestamp(row['retry_at']).astimezone().isoformat(timespec='seconds'))
            else:
                log('Manual review required.')


# Daily digest uses the local cache only. Receipt timestamps are stored for
# newly analyzed/rechecked messages; legacy rows remain explicitly undated.
DIGEST_HOUR = 9
DIGEST_WINDOW = 24 * 3600
DIGEST_LIMIT = 20
DIGEST_DIR = ROOT / 'daily_digests'


def digest_text(value, limit=300):
    # Plain text only; do not allow email content to create fake report lines.
    text = ' '.join(ai.clean(value or '').split())
    return text[:limit-1] + '…' if len(text) > limit else text


def digest_stamp(stamp):
    return datetime.fromtimestamp(stamp).astimezone().isoformat(timespec='minutes')


def digest_action(row):
    action = (row['action'] or '').strip()
    return bool(action and not NO_ACTION.search(action) and not ai.NON_REQUIRED.search(action))


def build_digest(db, now=None):
    """Return report and counts without model/Gmail calls or cache changes."""
    now = time.time() if now is None else now
    rows = db.execute('''SELECT m.*,r.received_at,d.id AS task_id,d.due_at,
        d.source AS date_source,d.active AS task_active,COALESCE(d.completed_at,a.completed_at) AS completed_at
        FROM mail m LEFT JOIN mail_receipts r
            ON r.account=m.account AND r.message_id=m.message_id
        LEFT JOIN deadline_tasks d
            ON d.account=m.account AND d.message_id=m.message_id
        LEFT JOIN action_completions a ON a.account=m.account AND a.message_id=m.message_id
        ORDER BY CASE m.priority WHEN 'urgent' THEN 0 WHEN 'important' THEN 1
            ELSE 2 END, m.updated_at DESC, m.message_id''').fetchall()
    hidden=reminders.hidden_ids(db,now)
    rows=[r for r in rows if (r['account'],r['message_id']) not in hidden]
    recent = [r for r in rows if r['received_at'] is not None
              and now-DIGEST_WINDOW <= r['received_at'] <= now]
    legacy = [r for r in rows if r['received_at'] is None
              and now-DIGEST_WINDOW <= r['updated_at'] <= now]
    def priority(r):
        return r['priority'] if r['status'] == 'done' else 'unknown'
    def is_priority(r):
        return priority(r) in ('urgent','important')
    def is_open_task(r):
        return (r['status']=='done' and r['task_active']==1
                and r['completed_at'] is None and r['due_at'] is not None)
    def tracked(r):
        return r['task_active']==1 and r['task_id'] is not None
    tasks = sorted((r for r in rows if is_open_task(r)), key=lambda r: (r['due_at'],r['task_id']))
    due_soon = [r for r in tasks if now-OVERDUE_GRACE <= r['due_at'] <= now+DEADLINE_WINDOW]
    later = [r for r in tasks if r['due_at'] > now+DEADLINE_WINDOW]
    stale = [r for r in tasks if r['due_at'] < now-OVERDUE_GRACE]
    other = [r for r in rows if is_priority(r) and not tracked(r)
             and r['completed_at'] is None and digest_action(r)]
    recent_priority = [r for r in recent if is_priority(r)]
    legacy_priority = [r for r in legacy if is_priority(r)]
    unknown = [r for r in rows if r['status']=='failed']
    stats = {
        'recent': len(recent), 'urgent': sum(priority(r)=='urgent' for r in recent),
        'important': sum(priority(r)=='important' for r in recent),
        'normal': sum(priority(r)=='normal' for r in recent),
        'low': sum(priority(r)=='low' for r in recent),
        'unknown_recent': sum(priority(r)=='unknown' for r in recent),
        'legacy': len(legacy), 'due_soon': len(due_soon), 'later': len(later),
        'stale': len(stale), 'other': len(other), 'unknown': len(unknown),
    }
    multi_account = len({r['account'] for r in rows}) > 1
    lines = ['AI MAIL ASSISTANT | DAILY DIGEST', 'Generated: '+digest_stamp(now),
             'Source: local saved results only, all cached accounts; not a full inbox scan.',
             'Recent = received in the previous 24 hours, where Gmail receipt time is saved. Active snoozes are excluded.',
             'Saved AI results may be wrong or outdated. Verify original emails and payment status.',
             '', f"RECENT SAVED EMAILS ({stats['recent']})",
             f"Urgent {stats['urgent']} | Important {stats['important']} | Normal {stats['normal']} | Low {stats['low']} | Unknown {stats['unknown_recent']}"]

    chosen_language=language.locale(db)
    def item(r, task=False, failure=False):
        p = (priority(r) or 'unknown').upper()
        subject = digest_text(r['subject'], 200) or '(no subject)'
        head = f'- #{r["task_id"]} | {subject}' if task else f'- {p} | {subject}'
        if multi_account:
            head += ' | account: '+digest_text(r['account'],120)
        lines.append(head)
        if r['received_at'] is not None:
            lines.append('  Received: '+digest_stamp(r['received_at']))
        else:
            lines.append('  Receipt time: unknown (legacy cache)')
        if task:
            due = r['due_at']
            hours = abs(due-now)/3600
            state = ('STALE, overdue' if due < now-OVERDUE_GRACE else 'Overdue' if due < now else 'Due in')
            lines.append(f'  {state} {hours:.1f}h | {digest_stamp(due)} | {digest_text(r["date_source"])}')
        if r['completed_at'] is not None:
            lines.append('  Task marked completed locally.')
        if failure:
            lines.append('  Review manually: '+(digest_text(r['error']) or 'analysis failed'))
        else:
            lines.append('  Summary: '+(digest_text(language.display(db,'mail',r['account'],r['message_id'],r['summary'],chosen_language)) or '(not available)'))
            lines.append('  Action: '+(digest_text(r['action']) or 'Not stated'))
            conversation=threads.info(db,r['account'],r['message_id'])
            if conversation and conversation['status'] in ('ready','summary retry') and conversation['reply_at'] is not None:
                lines.append('  Direct sent reply observed: '+digest_stamp(conversation['reply_at'])+'; verify whether the action is resolved.')
            if not task:
                lines.append('  Saved deadline: '+(digest_text(r['deadline']) or 'Not stated'))

    def section(title, selected, task=False, failure=False):
        lines.extend(['', f'{title} ({len(selected)})'])
        if not selected:
            lines.append('None in the local cache.')
        for row in selected[:DIGEST_LIMIT]:
            item(row, task=task, failure=failure)
        if len(selected)>DIGEST_LIMIT:
            lines.append(f'... {len(selected)-DIGEST_LIMIT} more; see dashboard or --history/--deadlines.')

    section('RECENT IMPORTANT / URGENT DETAILS', recent_priority)
    lines.extend(['', f'RECENTLY UPDATED LEGACY RECORDS ({stats["legacy"]})',
                  'Receipt times unavailable; these may be old emails or rechecks, not newly received mail.'])
    section('LEGACY IMPORTANT / URGENT DETAILS', legacy_priority)
    section('OPEN DEADLINES: WITHIN 48H OR OVERDUE UP TO 24H', due_soon, task=True)
    section('OPEN DEADLINES: LATER', later, task=True)
    section('STALE DEADLINES: REVIEW ONLY, NO AUTOMATIC URGENT REMINDER', stale, task=True)
    lines.extend(['', 'Other saved actions may already be resolved; they are not tracked tasks.'])
    section('OTHER IMPORTANT / URGENT ACTIONS WITHOUT ACTIVE DEADLINE', other)
    section('UNCLASSIFIED EMAILS: MANUAL REVIEW', unknown, failure=True)
    ready=[r for r in reminders.entries(db) if reminders.state(r,now) in ('ready','protected')]
    stats['reminders_ready']=len(ready)
    if ready:
        lines.extend(['',f'READY REMINDERS ({len(ready)})'])
        for row in ready[:DIGEST_LIMIT]:
            lines.append('- '+digest_text(row['subject'],180)+' | '+digest_stamp(row['wake_at']))
        if len(ready)>DIGEST_LIMIT: lines.append(f'... {len(ready)-DIGEST_LIMIT} more; see Reminders on the dashboard.')
    security_counts, security_rows = security.recent(db,now,limit=DIGEST_LIMIT)
    stats['security_review']=security_counts.get('review',0)
    stats['security_caution']=security_counts.get('caution',0)
    if stats['security_review'] or stats['security_caution']:
        lines.extend(['', f"LOCAL SECURITY REVIEW (LAST 24H): {stats['security_review']} review, {stats['security_caution']} caution",
            'Heuristic flags, not verified scams. These checks never open links or alter priority.'])
        for row in security_rows:
            lines.append('- '+digest_text(row['subject'],180)+' | '+row['level'].upper())
            for code in row['report'].get('signals',[])[:3]:
                if code in security.SIGNALS: lines.append('  '+security.SIGNALS[code])
    picks, older_picks = interests.select(db,now)
    stats['interests'] = len(picks)
    stats['older_interests'] = len(older_picks)
    stats['interest_questions'] = len(interests.questions(db,now))
    for title, collection in [('WORTH CHECKING OUT (LAST 24H)',picks),('OLDER SAVED HIGHLIGHTS (NOT NEW MAIL; RECEIPT MAY BE UNKNOWN)',older_picks)]:
        lines.extend(['',f'{title}: {len(collection)}'])
        if not collection:
            lines.append('None in the local cache.')
        for pick in collection[:interests.LIMIT]:
            lines.append(f"- {digest_text(pick['topic'])} | {digest_text(pick['subject'],180)}")
            lines.append('  '+digest_text(language.candidate(db,pick,chosen_language)['summary'],360))
            lines.append('  '+digest_text(pick['source'])+' | '+('Received '+digest_stamp(pick['received_at']) if pick['received_at'] is not None else 'Receipt time unknown'))
        if len(collection)>interests.LIMIT:
            lines.append(f'... {len(collection)-interests.LIMIT} more.')
    lines.extend(['', f"INTEREST QUESTIONS: {stats['interest_questions']} available on the dashboard.", f'To finish a tracked task locally: python {Path(__file__).name} --complete ID.',
                  'No emails are modified. A digest is informational, not a new urgent alert.'])
    return '\n'.join(lines)+'\n', stats


def digest_notification(stats, test=False):
    title = 'TEST: Daily email digest' if test else 'Daily email digest'
    body = (f"Recent saved mail: {stats['urgent']} urgent, {stats['important']} important. "
            f"Open deadlines due soon: {stats['due_soon']}. "
            f"Worth checking out: {stats.get('interests',0)}. Interest questions: {stats.get('interest_questions',0)}. "
            f"Ready reminders: {stats.get('reminders_ready',0)}. "
            f"Unclassified saved mail: {stats['unknown']}. "
            + ('Preview printed in terminal.' if test else 'Open your local dashboard for the briefing.'))
    return notify(title, body, enabled=True, urgent=False)


def write_digest(folder, day, report):
    """Atomic owner-only plain-text report, named by local date."""
    folder = Path(folder)
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    folder.chmod(0o700)
    target = folder / (day + '.txt')
    temp_name = None
    try:
        with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=folder,
                prefix='.digest-', delete=False) as temp:
            temp_name = temp.name
            temp.write(report)
        os.replace(temp_name, target)
        return target
    finally:
        if temp_name is not None and os.path.exists(temp_name):
            os.unlink(temp_name)


def maybe_daily_digest(db, *, now=None, enabled=True, folder=None):
    """After 09:00 local, deliver at most one successful digest per day normally.

    Retry if notification fails. A process crash between notify and commit may
    repeat the notification, as with the existing deadline tracker.
    """
    if not enabled:
        return False
    now = time.time() if now is None else now
    local = datetime.fromtimestamp(now).astimezone()
    if local.hour < DIGEST_HOUR or reminders.quiet(db,now):
        return False
    day = local.date().isoformat()
    folder = DIGEST_DIR if folder is None else folder
    with delivery.delivery_lock(db):
        if db.execute('SELECT 1 FROM digest_deliveries WHERE local_day=?', (day,)).fetchone():
            return False
        # Read one consistent snapshot, then release it before writing the file
        # or waiting for notification acceptance.
        with db:
            db.execute('BEGIN')
            report, stats = build_digest(db, now=now)
        path = write_digest(folder, day, report)
        if reminders.quiet(db, now) or not digest_notification(stats):
            log('Daily digest saved. Will retry notification on a later scan.')
            return False
        with db:
            db.execute('INSERT INTO digest_deliveries(local_day,delivered_at) VALUES (?,?)', (day,now))
        log('Daily digest delivered: '+str(path))
        return True


def automatic_digest(db, args):
    # No surprise digests during one-off scans, rechecks, or silent runs.
    if args.once or args.no_notify or args.no_digest:
        return False
    try:
        return maybe_daily_digest(db)
    except (OSError, sqlite3.Error) as exc:
        log('Daily digest could not be delivered ('+type(exc).__name__+'); will retry.')
        return False


def bounded_int(lo, hi):
    def parse(value):
        n = int(value)
        if not lo <= n <= hi:
            raise argparse.ArgumentTypeError(f'must be between {lo} and {hi}')
        return n
    return parse


def run():
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument('--once', action='store_true', help='Run one scan then exit.')
    modes.add_argument('--recheck-cached', action='store_true', help='Re-analyze up to --limit saved successful emails once; retain old results if recheck fails.')
    modes.add_argument('--sync-security',action='store_true',help='Inspect cached Gmail messages for local URL and authentication signals; no AI, alerts or link visits.')
    modes.add_argument('--sync-bills',action='store_true',help='Read original bodies of saved bill-like emails to extract explicit payment details; no AI or alerts.')
    modes.add_argument('--sync-threads', action='store_true', help='Refresh bounded cached conversations only; no primary classification or alerts.')
    modes.add_argument('--sync-subscriptions',action='store_true',help='Inspect saved messages for mailing-list headers (Gmail metadata only).')
    modes.add_argument('--sync-languages',action='store_true',help='Repair old source-language labels from actual saved Gmail messages without changing priorities.')
    modes.add_argument('--translate-cached',action='store_true',help='Translate saved summaries into the selected dashboard language, no Gmail requests.')
    modes.add_argument('--learn-cached', action='store_true', help='Discover topics from saved ordinary email summaries, no Gmail requests.')
    modes.add_argument('--digest', action='store_true', help='Print a daily digest preview from the local cache; no notification.')
    modes.add_argument('--test-digest', action='store_true', help='Print preview and send a TEST notification; does not mark today delivered.')
    modes.add_argument('--history', action='store_true', help='Read saved summaries without Gmail or Ollama.')
    modes.add_argument('--deadlines', action='store_true', help='List saved deadlines and task IDs without Gmail or Ollama.')
    modes.add_argument('--complete', type=bounded_int(1, 2147483647), metavar='ID', help='Mark a tracked task completed locally.')
    modes.add_argument('--check-deadlines', action='store_true', help='Check saved deadlines once, offline; no Gmail or Ollama.')
    modes.add_argument('--check-reminders', action='store_true', help='Check local snoozed email reminders now, offline; quiet hours apply.')
    parser.add_argument('--interval', type=bounded_int(30,86400), default=300,
                        help='Seconds to wait after each scan (default 300).')
    parser.add_argument('--limit', type=bounded_int(1,50), default=5,
                        help='Maximum unprocessed messages per scan; history row limit in history mode.')
    parser.add_argument('--query', default=QUERY, help='Default: inbox catch-up (read and unread); custom searches do not advance the checkpoint.')
    parser.add_argument('--initial-lookback-days',type=bounded_int(1,90),default=1,help='Initial discovery lookback, only for a new account checkpoint (default 1 day).')
    parser.add_argument('--no-thread-sync',action='store_true',help='Disable optional Gmail thread synchronization.')
    parser.add_argument('--no-reply-sync',action='store_true',help='Skip new Sent metadata sampling (existing local sender evidence is retained).')
    parser.add_argument('--no-backup',action='store_true',help='Disable automatic daily local SQLite backups.')
    parser.add_argument('--model', default=ai.MODEL, choices=ai.MODEL_CHOICES)
    parser.add_argument('--debug', action='store_true')
    parser.add_argument('--no-language-ai',action='store_true',help='Disable optional language detection and translation; keep existing localized summaries.')
    parser.add_argument('--no-interest-ai', action='store_true', help='Disable extra interest analysis; previously learned topics still appear.')
    parser.add_argument('--no-digest', action='store_true', help='Disable automatic 09:00 daily digest.')
    parser.add_argument('--no-notify', action='store_true')
    parser.add_argument('--full-ai', action='store_true', help='Disable subject-based routine fast path.')
    args = parser.parse_args()
    args.once = args.once or args.recheck_cached or args.sync_security or args.sync_bills or args.sync_threads or args.sync_subscriptions or args.sync_languages or args.translate_cached
    if args.recheck_cached:
        args.no_notify = True
    ai.FAST_ROUTINE = not args.full_ai
    # Restrict all newly created local cache/lock/token files to the owner.
    os.umask(0o077)
    os.chdir(ROOT)
    for path in (DB_PATH, ROOT / 'token.json', ROOT / 'credentials.json'):
        if path.exists():
            path.chmod(0o600)
    if args.translate_cached:
        with open(ROOT / '.mail_monitor.lock','a') as lock:
            try: fcntl.flock(lock,fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                log('Stop the running monitor before translating cached mail.'); return 1
            with closing(open_db()) as db:
                if language.locale(db)=='original':
                    log('Select a preferred summary language in the dashboard first.'); return 0
                done,failed=language.translate_saved(db,ai=ai,model=args.model,limit=args.limit,history=True,retry_failed=True)
                log(f'Cached translations: {done} saved; {failed} failed. Original summaries preserved.')
            return int(bool(failed))
    if args.learn_cached:
        with open(ROOT / '.mail_monitor.lock', 'a') as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                log('Stop the running monitor before learning from cached mail.')
                return 1
            with closing(open_db()) as db:
                saved, failed = interests.learn_cached(db,ai=ai,model=args.model,limit=args.limit,debug=args.debug)
            log(f'Interest learning: {saved} analyzed; {failed} failed. Open the dashboard to answer questions.')
            return 1 if failed else 0
    if args.digest or args.test_digest:
        with closing(open_db()) as db:
            report, stats = build_digest(db)
            log(report.rstrip())
        if args.test_digest and not args.no_notify:
            accepted = digest_notification(stats, test=True)
            log('TEST notification '+('accepted.' if accepted else 'failed.')+' Daily schedule unchanged.')
            return 0 if accepted else 1
        return 0
    if args.check_reminders:
        with closing(open_db()) as db:
            attempted,delivered=reminders.process_due(db,notify,enabled=not args.no_notify)
            log(f'Reminder check: {attempted} attempted; {delivered} notifications accepted.')
            now=time.time()
            for row in reminders.entries(db):
                log(f'{reminders.state(row,now).upper()} | '+digest_stamp(row['wake_at'])+' | '+ai.clean(row['subject']))
            if reminders.quiet(db,now): log('Quiet hours active: non-urgent notifications deferred.')
        return 0
    if args.history:
        with closing(open_db()) as db:
            history(db, args.limit)
        return 0
    if args.deadlines or args.complete is not None or args.check_deadlines:
        with closing(open_db()) as db:
            seed_cached(db)
            if args.complete is not None:
                return 0 if complete_deadline(db, args.complete) else 1
            if args.check_deadlines:
                promoted, alerts = advance_deadlines(db, enabled=not args.no_notify)
                log(f'Deadline check: {promoted} promoted; {alerts} notifications accepted.')
            list_deadlines(db)
        return 0
    with open(ROOT / '.mail_monitor.lock', 'a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            log('Another monitor is already running. Stop it before starting a second one.')
            return 1
        # A separate heartbeat lets the watchdog detect even a crash or hang.
        # Interactive rechecks/custom one-shots never replace service health.
        tracked = not args.once
        health = reliability.Health(interval=args.interval,enabled=not args.no_notify) if tracked else None
        args.health=health
        ai.PULSE = (lambda:health.pulse('ollama-classification')) if health else (lambda:None)
        if health: health.update('working',stage='startup')
        log('AI Mail Monitor v3.5.9 | Private mobile notifications, Local email security review, Snooze, reminders and quiet hours, local action tracking and bill extraction, Languages and subscription inventory, thread awareness, sender intelligence, priority feedback, durable inbox catch-up, health and backups | Gmail read-only | Model: '+args.model)
        log('Rechecking saved emails' if args.recheck_cached else ('Inbox catch-up' if args.query == QUERY else 'Custom query'))
        log('Read and unread inbox mail; first run last '+str(args.initial_lookback_days)+' day(s); catch-up after downtime. Old mail is silent.')
        log('New-mail alerts: last 24h. Deadline alerts: within 48h or overdue by at most 24h.')
        log('Long bodies: bounded chunk analysis. Attachments not fetched. Unknown cases require review.')
        try:
            with closing(open_db()) as db:
                if args.sync_security:
                    from gmail_session import connect_gmail
                    service=connect_gmail(); users=service.users()
                    account=users.getProfile(userId='me').execute(num_retries=2)['emailAddress']
                    done,flagged,failed=security.backfill(users.messages(),db,account,limit=args.limit)
                    log(f'Local security scan: {done} saved; {flagged} flagged for review/caution; {failed} unavailable. No link visits or alerts.')
                    return int(bool(failed))
                if args.sync_bills:
                    from gmail_session import connect_gmail
                    service=connect_gmail(); users=service.users()
                    account=users.getProfile(userId='me').execute(num_retries=2)['emailAddress']
                    done,failed=productivity.backfill(users.messages(),db,account,limit=args.limit)
                    log(f'Bill extraction: {done} saved; {failed} unavailable. No payment actions or alerts.')
                    return int(bool(failed))
                if args.sync_languages:
                    from gmail_session import connect_gmail
                    service=connect_gmail(); users=service.users()
                    account=users.getProfile(userId='me').execute(num_retries=2)['emailAddress']
                    done,failed=language.backfill(users.messages(),db,account,ai=ai,model=args.model,limit=args.limit)
                    log(f'Source languages: {done} repaired; {failed} unavailable. Original summaries and priorities unchanged.')
                    return int(bool(failed))
                if args.sync_subscriptions:
                    from gmail_session import connect_gmail
                    service=connect_gmail(); users=service.users()
                    account=users.getProfile(userId='me').execute(num_retries=2)['emailAddress']
                    checked,found,failed=subscriptions.backfill(users.messages(),db,account,limit=args.limit)
                    log(f'Subscription metadata: {checked} checked; {found} list messages; {failed} unavailable.')
                    return int(bool(failed))
                if args.sync_threads:
                    from gmail_session import connect_gmail
                    service=connect_gmail(); users=service.users()
                    account=users.getProfile(userId='me').execute(num_retries=2)['emailAddress']
                    outcome=threads.sync(users.messages(),users.threads(),db,account,ai=ai,model=args.model,
                        budget=min(args.limit,10),backfill_budget=min(args.limit,20),force=True)
                    log('Conversation sync: {mapped} mapped; {checked} checked; {failed} need retry.'.format(**outcome))
                    return int(bool(outcome['failed']))
                seed_cached(db)
                while True:
                    stage='database'; account=None; failed=0; delay=args.interval
                    try:
                        if health: health.pulse('deadlines')
                        if not args.no_notify:
                            delivery.retry_urgent(db, notify)
                        advance_deadlines(db,enabled=not args.no_notify)
                        reminders.process_due(db,notify,enabled=not args.no_notify)
                        stage='gmail'
                        if health: health.pulse(stage)
                        from gmail_session import connect_gmail
                        service=connect_gmail()
                        account=service.users().getProfile(userId='me').execute(num_retries=2)['emailAddress']
                        api=service.users().messages()
                        args._covered_this_scan=None
                        if args.query==QUERY and not args.recheck_cached:
                            # Persist discovery even while Ollama is unavailable.
                            args._covered_this_scan=reliability.discover(api,db,account,days=args.initial_lookback_days,
                                pulse=(lambda:health.pulse('gmail-discovery')) if health else (lambda:None))
                        stage='ollama'
                        if health: health.pulse(stage)
                        available=ai.local_request('/api/tags')
                        names={m.get('name') for m in available.get('models',[])} | {m.get('model') for m in available.get('models',[])}
                        if args.model not in names: raise reliability.ServiceError('ollama')
                        stage='scan'
                        log('\nScan started: '+datetime.now().astimezone().isoformat(timespec='seconds'))
                        _,failed=scan(api,db,account,args)
                        stage='database'
                        advance_deadlines(db,enabled=not args.no_notify)
                        reminders.process_due(db,notify,enabled=not args.no_notify)
                        if not args.no_reply_sync and args.query==QUERY and not args.recheck_cached:
                            status, sampled=senders.sync_replies(api,db,account,
                                pulse=(lambda:health.pulse('sender-reply-metadata')) if health else (lambda:None))
                            if status!='not due': log(f'Sender reply history: {status}; {sampled} metadata records checked.')
                        if not args.no_thread_sync and not args.recheck_cached:
                            outcome=threads.sync(api,service.users().threads(),db,account,ai=ai,model=args.model,
                                pulse=(lambda:health.pulse('conversation-sync')) if health else (lambda:None))
                            if any(outcome.values()): log('Conversation sync: {mapped} mapped; {checked} checked; {failed} need retry.'.format(**outcome))
                        if not args.no_language_ai:
                            done,translation_failed=language.translate_saved(db,ai=ai,model=args.model,limit=4,
                                pulse=(lambda:health.pulse('ollama-translations')) if health else (lambda:None))
                            if done or translation_failed: log(f'Summary translations: {done} saved; {translation_failed} failed; original summaries retained.')
                        pending=0; covered=None
                        if args.query==QUERY and not args.recheck_cached:
                            pending=reliability.backlog(db,account)
                            row=db.execute('SELECT covered_until FROM catchup_state WHERE account=?',(account,)).fetchone()
                            covered=row[0] if row else None
                            if reliability.pending(db,account,1) or (covered is not None and covered < time.time()-reliability.DAY):
                                delay=min(args.interval,30)
                        if health: health.success(pending=pending,covered_until=covered,unknown_this_scan=failed)
                        if args.once: return 1 if failed else 0
                    except KeyboardInterrupt: raise
                    except Exception as exc:
                        code=reliability.classify_error(exc,stage)
                        log('Scan incomplete: '+reliability.MESSAGES.get(code,reliability.MESSAGES['unexpected']))
                        if health: health.fault(code)
                        if args.once: return 1
                        if isinstance(exc,sqlite3.Error): raise
                    # Cached digests and backups remain useful even if Gmail or
                    # Ollama is down. A failed scan never advances incomplete discovery.
                    automatic_digest(db,args)
                    if not args.no_backup:
                        try:
                            if health: health.update(health.state.get('status','working'),stage='backup')
                            reliability.backup_database(DB_PATH,automatic=True)
                            if health: health.update(health.state.get('status','working'),stage='idle',last_backup=time.time())
                        except (OSError,sqlite3.Error):
                            log('Automatic backup failed; previous backups preserved.')
                            if health: health.fault('backup')
                    log(f'Next scan in {delay} seconds. Ctrl+C to stop.')
                    time.sleep(delay)
        except KeyboardInterrupt:
            if health: health.update('stopped',stage='stopped')
            raise
        except Exception as exc:
            if health:
                try: health.fault(reliability.classify_error(exc,'database'))
                except OSError: pass
            raise


if __name__ == '__main__':
    try:
        raise SystemExit(run())
    except KeyboardInterrupt:
        log('\nMonitor stopped. Saved results remain in the database. No emails were modified.')
        raise SystemExit(130)
    except Exception as exc:
        log('Monitor stopped: ' + type(exc).__name__)
        log('Check the project files, Gmail authorization, Ollama, and the local database.')
        raise SystemExit(1)
