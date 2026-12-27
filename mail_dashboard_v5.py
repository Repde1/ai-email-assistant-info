#!/usr/bin/env python3
"""Local dashboard with explicit feedback and deadline completion. Gmail remains read-only."""
from __future__ import annotations

import argparse
import mail_reliability as reliability
import mail_dashboard_auth as auth
import mail_tailscale_access as tailscale_access
import base64
import hashlib
import math
import re
import time
from contextlib import closing
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import sqlite3
import mail_preferences as interests
import mail_priority_feedback as priority_feedback
import mail_sender_intelligence as senders
import mail_threads as threads
import mail_language as language
import mail_subscriptions as subscriptions
import mail_productivity as productivity
import mail_reminders as reminders
import mail_security as security
import mail_dashboard_tools as tools
from mail_workspace import (gmail_link, h, icon, key_for, label_for, mail_link,
                            mail_row, scroll_key, sender_info, sidebar, list_header,
                            reader_bar, toolbar, topbar, view)
import secrets
import hmac

CSRF = secrets.token_urlsafe(32)
from urllib.parse import parse_qs, urlencode, urlsplit

DB_PATH = reliability.DB_PATH
HOST = '127.0.0.1'
PRIORITIES = ('urgent', 'important', 'normal', 'low', 'unknown')
PAGE_SIZE = 25
SCOPES = {'recent': ('Recent · 24h', 86400), 'week': ('Last 7 days', 7 * 86400), 'history': ('All history', None)}
GROUP = "CASE WHEN status='done' AND priority IN ('urgent','important','normal','low') THEN priority ELSE 'unknown' END"
COLORS = {'urgent':'urgent', 'important':'important', 'normal':'normal', 'low':'low', 'unknown':'unknown'}

REFRESH_SECONDS = 30
WINDOW = reminders.WINDOW
GRACE = 24 * 3600
TASK_LIMIT = 50
TASK_GROUPS = ('overdue', 'soon', 'upcoming', 'stale', 'completed')
TASK_LABELS = {'overdue':'Overdue ≤24h', 'soon':'Due within 48h', 'upcoming':'Upcoming', 'stale':'Stale / expired', 'completed':'Completed'}

# Static, hash-authorized script. No email-derived text is inserted into JS.
STATIC = Path(__file__).resolve().parent / 'static'
CSS = (STATIC / 'dashboard.css').read_text(encoding='utf-8')
JS = (STATIC / 'dashboard.js').read_text(encoding='utf-8')
SCRIPT_HASH = base64.b64encode(hashlib.sha256(JS.encode('utf-8')).digest()).decode('ascii')
UI_VERSION = hashlib.sha256((CSS + JS).encode('utf-8')).hexdigest()[:16]


def stamp(value):
    try:
        return datetime.fromtimestamp(float(value)).astimezone().strftime('%Y-%m-%d %H:%M')
    except (ValueError, TypeError, OverflowError, OSError):
        return 'Unknown time'


def read_cache(path, priority, search, sort, page, scope='recent', now=None, filters=None, message=None,
               *, count_matches=False):
    """Return range totals by default. Inbox tabs count the search before the priority filter."""
    now = time.time() if now is None else now
    scope = scope if scope in SCOPES else 'recent'
    counts = dict.fromkeys(PRIORITIES, 0)
    with closing(sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True, timeout=3)) as db:
        db.row_factory = sqlite3.Row
        db.execute('PRAGMA query_only=ON')
        db.execute('BEGIN')
        has_receipts = interests.table_exists(db, 'mail_receipts')
        receipt_col='r.received_at' if has_receipts else 'NULL AS received_at'
        joins=' LEFT JOIN mail_receipts r ON r.account=m.account AND r.message_id=m.message_id' if has_receipts else ''
        if priority_feedback.exists(db):
            joins+=' LEFT JOIN priority_automatic a ON a.account=m.account AND a.message_id=m.message_id LEFT JOIN priority_overrides o ON o.account=m.account AND o.message_id=m.message_id'
            feedback_cols='a.automatic_priority,a.model_priority,a.source AS priority_source,o.priority AS manual_priority'
        else:
            feedback_cols='NULL AS automatic_priority,NULL AS model_priority,NULL AS priority_source,NULL AS manual_priority'
        source=' FROM (SELECT m.*,'+receipt_col+','+feedback_cols+' FROM mail m'+joins+') AS mail'
        where, values = [], []
        age = SCOPES[scope][1]
        if age is not None:
            # Never mistake a reanalysis timestamp for a receipt timestamp.
            where.append('received_at BETWEEN ? AND ?')
            values.extend((now-age, now))
        if scope!='history':
            visible,params=reminders.visibility(db,'mail',now)
            where.append(visible); values.extend(params)
        def clause(parts):
            return ' WHERE ' + ' AND '.join(parts) if parts else ''
        def count_priorities():
            for row in db.execute(f'SELECT {GROUP} AS p, COUNT(*) AS n'+source+clause(where)+' GROUP BY p', values):
                counts[row['p']] = row['n']
        if not count_matches:
            count_priorities()
        last = db.execute('SELECT MAX(updated_at) FROM mail').fetchone()[0]
        if message:
            db.create_function('message_key', 2, lambda a, m: scroll_key('mail', a, m), deterministic=True)
            where.append('message_key(account, message_id) = ?')
            values.append(message)
        chosen_language = language.locale(db)
        if search:
            # SQLite lower() only folds ASCII. Search both versions of the
            # summary, ignoring stale translations of a previous analysis.
            db.create_function('fold', 1, lambda s: (s or '').casefold(), deterministic=True)
            fields = "COALESCE(subject,'') || ' ' || COALESCE(sender,'') || ' ' || COALESCE(summary,'') || ' ' || COALESCE(action,'')"
            if chosen_language != 'original' and language.has_version(db, 'localized_summaries'):
                fields += """ || ' ' || COALESCE((SELECT translated FROM localized_summaries s
                    WHERE s.kind='mail' AND s.account=mail.account AND s.item_id=mail.message_id
                    AND s.locale=? AND s.original=mail.summary AND s.language_version=?),'')"""
                values.extend((chosen_language, language.TRANSLATION_VERSION))
            where.append(f'instr(fold({fields}), ?) > 0')
            values.append(search.casefold())
        extra_where,extra_values=tools.predicates(db,filters or {},now)
        where.extend(extra_where); values.extend(extra_values)
        if count_matches:
            count_priorities()
        if priority != 'all':
            where.append(f'({GROUP}) = ?')
            values.append(priority)
        filtered = clause(where)
        newest = 'received_at IS NULL, received_at DESC, updated_at DESC'
        order = (f"CASE ({GROUP}) WHEN 'urgent' THEN 0 WHEN 'unknown' THEN 1 WHEN 'important' THEN 2 WHEN 'normal' THEN 3 ELSE 4 END, " + newest
                 if sort == 'priority' else newest)
        if count_matches:
            matched = sum(counts.values()) if priority == 'all' else counts[priority]
        else:
            matched = db.execute('SELECT COUNT(*)'+source+filtered, values).fetchone()[0]
        pages = max(1, (matched + PAGE_SIZE - 1) // PAGE_SIZE)
        page = max(1, min(page, pages))
        rows = db.execute(f'SELECT *, {GROUP} AS display_priority'+source+filtered+' ORDER BY '+order+', account, message_id LIMIT ? OFFSET ?',
                          [*values, PAGE_SIZE, (page - 1) * PAGE_SIZE]).fetchall()
        # Enrich only the displayed page; no remote request or AI inference.
        sender_cache={}; thread_cache={}; enriched=[]
        for row in rows:
            item=dict(row); addr=senders.address(row['sender']); key=(row['account'],addr)
            if key not in sender_cache: sender_cache[key]=senders.evidence(db,*key,now=now)
            item['sender_stats']=sender_cache[key]
            item['source_language']=language.source_language(db,row['account'],row['message_id'])
            item['original_summary'] = row['summary']
            item['summary']=language.display(db,'mail',row['account'],row['message_id'],row['summary'],chosen_language)
            conversation=threads.info(db,row['account'],row['message_id'])
            if conversation:
                tk=(row['account'],conversation['thread_id'])
                if tk not in thread_cache: thread_cache[tk]=threads.timeline(db,*tk)
                conversation['timeline']=thread_cache[tk]
                if conversation['status'] in ('ready','summary retry'):
                    conversation['summary']=language.display(db,'thread',row['account'],conversation['thread_id'],conversation['summary'],chosen_language)
            item['conversation']=conversation
            item['bill']=productivity.bill(db,row['account'],row['message_id'])
            item['action_completed']=productivity.completion(db,row['account'],row['message_id'])
            item['security']=security.get(db,row['account'],row['message_id'])
            item['reminder']=reminders.entry(db,row['account'],row['message_id'])
            enriched.append(item)
        rows=enriched
        has_deadlines = interests.table_exists(db, 'deadline_tasks')
        tasks = []
        if has_deadlines:
            tasks = db.execute("""SELECT d.id,d.account,d.message_id,d.due_at,d.source,d.completed_at,
                       d.alerted_at,m.subject,m.action,m.priority
                FROM deadline_tasks d JOIN mail m ON d.account=m.account AND d.message_id=m.message_id
                WHERE d.active=1 AND m.status='done' ORDER BY d.due_at,d.id""").fetchall()
        tasks=[dict(t) | {'reminder':reminders.entry(db,t['account'],t['message_id'])} for t in tasks]
        briefing = read_briefing(db, now)
        return counts, last, matched, pages, page, rows, tasks, has_deadlines, briefing


def read_briefing(db, now):
    picks, older = interests.select(db, now)
    chosen_language=language.locale(db)
    picks=[language.candidate(db,r,chosen_language) for r in picks]
    older=[language.candidate(db,r,chosen_language) for r in older]
    # Only the displayed recommendations need a message link.
    for item in picks[:interests.LIMIT] + older[:interests.LIMIT]:
        target = db.execute('SELECT account, message_id FROM adaptive_candidates WHERE id=?', (item['id'],)).fetchone()
        if target:
            item['mail_key'] = dict(target)
    counts = dict.fromkeys(PRIORITIES, 0)
    recent_priority = []
    has_receipts = interests.table_exists(db, 'mail_receipts')
    if has_receipts:
        joined = ' FROM mail m JOIN mail_receipts r ON r.account=m.account AND r.message_id=m.message_id WHERE r.received_at BETWEEN ? AND ?'
        group = "CASE WHEN m.status='done' AND m.priority IN ('urgent','important','normal','low') THEN m.priority ELSE 'unknown' END"
        visible,params=reminders.visibility(db,'m',now)
        joined += ' AND '+visible
        bounds = (now-86400,now,*params)
        for row in db.execute(f'SELECT {group} AS p,COUNT(*) AS n'+joined+' GROUP BY p',bounds):
            counts[row['p']] = row['n']
        pending = (' AND NOT EXISTS (SELECT 1 FROM deadline_tasks d WHERE d.account=m.account AND d.message_id=m.message_id AND d.completed_at IS NOT NULL)' if interests.table_exists(db,'deadline_tasks') else '')
        if productivity.exists(db,'action_completions'):
            pending += ' AND NOT EXISTS (SELECT 1 FROM action_completions a WHERE a.account=m.account AND a.message_id=m.message_id)'
        recent_priority = db.execute('SELECT m.account,m.message_id,m.subject,m.summary,m.action,m.deadline,m.priority,r.received_at'+joined+" AND m.status='done' AND m.priority IN ('urgent','important')"+pending+" ORDER BY CASE m.priority WHEN 'urgent' THEN 0 ELSE 1 END,r.received_at DESC LIMIT 8",bounds).fetchall()
    recent_priority=[dict(r) for r in recent_priority]
    for r in recent_priority:
        r['summary']=language.display(db,'mail',r['account'],r['message_id'],r['summary'],chosen_language)
    questions=[language.candidate(db,r,chosen_language) for r in interests.questions(db,now)]
    return counts,recent_priority,picks,older,has_receipts,questions,interests.profile(db)


def feedback_form(field, value, choices, selected=None):
    buttons = []
    for key, label in choices:
        active = selected == key
        pressed = f' aria-pressed="{str(active).lower()}"' if selected is not None else ''
        style = 'primary' if key == 'like' or active else ''
        buttons.append(f'<button type="submit" name="choice" value="{h(key)}" class="{style}"{pressed}>{h(label)}</button>')
    return (f'<form class="feedback" method="post" action="/feedback">'
            f'<input type="hidden" name="csrf" value="{h(CSRF)}">'
            f'<input type="hidden" name="{h(field)}" value="{h(value)}">{"".join(buttons)}</form>')


def render_learning(questions,profile,now=None):
    now=time.time() if now is None else now
    cards=[]; older=[]
    for item in questions:
        when='Received '+stamp(item['received_at']) if item['received_at'] is not None else 'Saved mail; receipt time unknown'
        form=feedback_form('candidate',item['id'],[('like','Yes, show me more'),('dislike','Not interested'),('skip','Skip for now')])
        target=cards if item['received_at'] is not None and now-86400 <= item['received_at'] <= now else older
        target.append(f'<article class="brief-item" data-scroll-key="candidate-{h(item["id"])}"><div class="eyebrow">Suggested by local AI</div><h3>Interested in {h(item["topic"])}?</h3><p>{h(item["summary"])}</p><div class="muted">Example: {h(item["subject"])} · {h(when)} · {h(item["source"])} · {h(item.get("interest_examples",1))} distinct recent subjects</div>{form}</article>')
    body=''.join(cards) or '<p class="brief-empty">No recurring new topics to ask about right now. New questions require at least two eligible emails with distinct subjects in the past 30 days.</p>'
    if older:
        if not cards:
            body='<p class="brief-empty">No new interest questions from the last 24 hours.</p>'
        body+=f'<details id="older-questions" class="brief-history"><summary>Older interest questions ({len(older)})</summary><p class="muted">Use these saved examples to teach the assistant whenever you want.</p>'+''.join(older)+'</details>'
    prefs=[]
    for row in profile:
        choice='dislike' if row['preference']=='like' else 'like'
        label='Show less' if choice=='dislike' else 'Show more'
        excluded=not interests.topic_eligible(row['topic'])
        form=feedback_form('topic',row['topic_key'],[('forget','Forget')] if excluded else [(choice,label),('forget','Forget')])
        vote='Interested' if row['preference']=='like' else 'Not interested'
        converted=row['converted_from'] if 'converted_from' in row.keys() else None
        status=('Saved preference: '+vote+' (not used for recommendations)' if excluded and converted else 'Ignored operational label') if excluded else vote
        origins=f'<div class="muted">Converted from: {h(converted)}</div>' if converted else ''
        prefs.append(f'<div class="brief-item" data-scroll-key="{scroll_key("profile",row["topic_key"])}"><strong>{h(row["topic"])}</strong> <span class="muted">· {h(status)}</span>{origins}{form}</div>')
    prefs_html=''.join(prefs) or '<p class="brief-empty">Your interest profile is empty. Nothing is preselected.</p>'
    return f'<section class="learning" id="learning"><h3>Teach your assistant</h3><p class="muted">New questions require recurring optional subjects, not one-off messages, transactions or flagged links. Feedback affects optional recommendations, never urgency. Skip does not change the profile.</p>{body}<details id="interest-profile" class="brief-history"><summary>Your learned profile ({len(profile)} topics)</summary><p class="muted">Stored locally; shared across mailboxes using this cache.</p>{prefs_html}</details></section>'


def render_briefing(data):
    counts, priority, picks, older, receipts, _, _ = data
    def highlight(item):
        when = ('Received '+stamp(item['received_at'])) if item['received_at'] is not None else 'Receipt time unknown'
        heading = mail_link(item['mail_key'], item['subject']) if 'mail_key' in item else h(item['subject']) or '(No subject)'
        return f'<article class="brief-item"><div class="brief-topic">{h(item["topic"])}</div><h3>{heading}</h3><p>{h(item["summary"])}</p><div class="muted brief-source">{h(item["source"])} · {h(when)}</div></article>'
    def priority_item(row):
        return f'<article class="brief-item"><div class="brief-topic {COLORS[row["priority"]]}">{h(row["priority"].title())}</div><h3>{mail_link(row,row["subject"])}</h3><p>{h(row["summary"])}</p><div class="brief-action"><strong>Action:</strong> {h(row["action"]) or "Not stated"}</div><div class="muted">{h(row["deadline"]) if row["deadline"] and row["deadline"] != "Not stated" else "No stated deadline"}</div></article>'
    numbers = [(sum(counts.values()),'Recent saved'),(counts['urgent'],'Urgent'),(counts['important'],'Important'),(len(picks),'Worth a look')]
    stats = ''.join(f'<div><strong>{n}</strong><span>{h(label)}</span></div>' for n,label in numbers)
    work = ''.join(priority_item(row) for row in priority) or '<p class="brief-empty">No recent urgent or important mail awaiting attention.</p>'
    if len(priority)==8:
        work += '<p class="muted">Showing up to 8 messages; open the inbox for more.</p>'
    if counts['unknown']:
        work += f'<p class="brief-empty">{counts["unknown"]} recent message(s) need manual review.</p>'
    fun = ''.join(highlight(item) for item in picks[:interests.LIMIT]) or '<p class="brief-empty">No recent highlights from your confirmed interests. Open Interests to teach the assistant.</p>'
    if len(picks)>interests.LIMIT:
        fun += f'<p class="muted">{len(picks)-interests.LIMIT} more highlights; search the inbox for more.</p>'
    history = ''
    if older:
        history = f'<details id="older-interests" class="brief-history"><summary>Older saved highlights ({len(older)}) · not new mail</summary><p class="muted">Up to seven days of saved history; some receipt times are unknown.</p>'+''.join(highlight(item) for item in older[:interests.LIMIT])+'</details>'
    note = 'Last 24 hours by saved receipt time. Counts exclude active snoozes. Completed tasks are counted but excluded from Needs attention.' if receipts else 'Receipt timestamps are not available yet. Start the updated monitor to collect them.'
    return f'''<section id="briefing" class="briefing" aria-label="Daily briefing"><div class="brief-top"><div><div class="eyebrow">Your personal roundup</div><h2>Daily briefing</h2><p class="muted">{h(note)}</p></div><span class="brief-date">{h(datetime.now().astimezone().strftime('%a, %d %b'))}</span></div><div class="brief-stats">{stats}</div><div class="brief-columns"><div><h3 class="brief-heading">Needs attention</h3>{work}</div><div><h3 class="brief-heading">Worth checking out</h3><p class="muted brief-desc">Based only on topics you have confirmed.</p>{fun}</div></div>{history}<p class="brief-foot">Interest highlights do not change urgency or trigger alerts. Email claims are unverified; check the original before acting.</p></section>'''


def task_state(task, now):
    if task['completed_at'] is not None:
        return 'completed'
    left = task['due_at'] - now
    if left < -GRACE:
        return 'stale'
    if left < 0:
        return 'overdue'
    return 'soon' if left <= WINDOW else 'upcoming'


def duration(seconds):
    mins = math.ceil(abs(seconds) / 60)
    days, rem = divmod(mins, 1440)
    hours, mins = divmod(rem, 60)
    return ' '.join(f'{n}{u}' for n, u in ((days,'d'),(hours,'h'),(mins,'m')) if n) or 'now'


def countdown(task, now):
    state = task_state(task, now)
    left = task['due_at'] - now
    text = ('Completed' if state == 'completed' else
            'Stale · ' + duration(left) + ' overdue' if state == 'stale' else
            'Overdue by ' + duration(left) if state == 'overdue' else
            'Due in ' + duration(left))
    return (f'<span class="countdown state-{state}" data-due-ms="{int(task["due_at"] * 1000)}" '
            f'data-completed="{int(state == "completed")}">{h(text)}</span>')


def completion_form(task):
    if task['completed_at'] is not None:
        return ''
    return feedback_form('task_id',task['id'],[('complete_deadline','Mark complete')])


def is_hidden(row,now):
    item=dict(row).get('reminder')
    return bool(item and reminders.state(item,now)=='scheduled')


def snooze_controls(row,prefix,now,task=None):
    row=dict(row); item=row.get('reminder')
    if row.get('action_completed') is not None or row.get('completed_at') is not None or (task is not None and task['completed_at'] is not None):
        return ''
    key=scroll_key('snooze-'+prefix,row['account'],row['message_id'])
    fields=(f'<input type="hidden" name="csrf" value="{h(CSRF)}">'
            f'<input type="hidden" name="mail_account" value="{h(row["account"])}"><input type="hidden" name="mail_id" value="{h(row["message_id"])}">')
    status=''
    if item:
        state=reminders.state(item,now)
        label='Snoozed until '+stamp(item['wake_at']) if state=='scheduled' else 'Returned early · urgency protection' if state=='protected' else 'Reminder ready'
        status=(f'<p class="note">{h(label)}</p><form class="feedback" method="post" action="/feedback">{fields}'
                f'<button type="submit" name="choice" value="snooze_cancel">{"Cancel snooze" if state=="scheduled" else "Dismiss reminder"}</button></form>')
    due=dict(task).get('due_at') if task is not None else row.get('due_at') if row.get('deadline_active',1)==1 else None
    if row.get('priority')=='urgent' or (due is not None and due<=now+reminders.WINDOW):
        return status+'<p class="note">Urgent mail / critical deadlines cannot be snoozed.</p>'
    latest=due-reminders.WINDOW if due is not None else now+reminders.MAX_DELAY
    if latest<=now+60:
        return status+'<p class="note">Too close to the deadline to snooze safely.</p>'
    min_time=datetime.fromtimestamp(now+60).strftime('%Y-%m-%dT%H:%M')
    max_time=datetime.fromtimestamp(min(latest-60,now+reminders.MAX_DELAY)).strftime('%Y-%m-%dT%H:%M')
    presets=''.join(f'<option value="{value}">{label}</option>' for value,label in [('hour','In 1 hour'),('tomorrow','Tomorrow · 09:00'),('week','In 7 days · 09:00')] if reminders.target(value,now)<latest)
    # A short remaining safe window can still use a custom time.
    quick=(f'<form class="feedback" method="post" action="/feedback">{fields}<select name="remind_when" aria-label="Snooze duration">{presets}</select><button type="submit" name="choice" value="snooze_set">Snooze</button></form>' if presets else '')
    custom=(f'<form class="feedback" method="post" action="/feedback">{fields}<label>Custom time (PC local)<input type="datetime-local" name="remind_when" required min="{h(min_time)}" max="{h(max_time)}"></label><button type="submit" name="choice" value="snooze_set">Set reminder</button></form>')
    return status+f'<details class="snooze-editor" id="{key}"><summary>{"Reschedule reminder" if item else "Snooze / remind me"}</summary>{quick}{custom}<p class="note">Hidden until the selected time. Urgent changes return the email early.</p></details>'


def render_reminders(path,now):
    try:
        with closing(sqlite3.connect(path.resolve().as_uri()+'?mode=ro',uri=True,timeout=3)) as db:
            db.row_factory=sqlite3.Row
            enabled,start,end=reminders.settings(db)
            quiet_now=reminders.quiet(db,now)
            entries=reminders.entries(db)
    except sqlite3.Error:
        return '<section id="reminders" class="deadline-panel"><h2>Reminders</h2><p class="muted">Local reminder data is unavailable.</p></section>'
    scheduled=[]; ready=[]
    for row in entries:
        state=reminders.state(row,now)
        if state=='completed': continue
        if state=='scheduled': scheduled.append(row)
        else: ready.append(row)
    def card(row):
        item=row | {'reminder':row}
        state=reminders.state(row,now)
        when='Early return · urgent / deadline' if state=='protected' else ('Snoozed until ' if state=='scheduled' else 'Reminder due ')+stamp(row['wake_at'])
        notice=('Notification accepted' if row['notified_at'] is not None else 'Notification pending' if state=='ready' else '')
        complete=action_form(row) if productivity.actionable(row) or row['deadline_active']==1 else ''
        return (f'<article class="brief-item" data-scroll-key="{scroll_key("reminder",row["account"],row["message_id"])}"><h3>{mail_link(row,row["subject"])}</h3>'
                f'<p class="muted">{h(when)} · {h(row["account"])} {h(notice)}</p><p>{h(row["summary"])}</p><p class="note">{h(row["action"])}</p>{complete}{snooze_controls(item,"reminder",now)}</article>')
    out='<section id="reminders" class="deadline-panel"><div class="sectionhead"><h2>Reminders</h2><span class="muted">PC local time</span></div>'
    out+=f'<p class="muted">{len(ready)} ready · {len(scheduled)} snoozed. Due reminders stay here until dismissed, even if the original email is old.</p>'
    if ready:
        out+='<div class="deadline-group"><h3>Ready to review</h3>'+''.join(card(r) for r in ready[:TASK_LIMIT])+'</div>'
        if len(ready)>TASK_LIMIT: out+=f'<p class="muted">Showing {TASK_LIMIT} of {len(ready)}; dismiss reviewed reminders to reveal more.</p>'
    out+=f'<details id="snoozed-reminders" open><summary>Snoozed ({len(scheduled)})</summary>'+(''.join(card(r) for r in scheduled[:TASK_LIMIT]) or '<p class="muted">No snoozed emails.</p>')+'</details>'
    if len(scheduled)>TASK_LIMIT: out+=f'<p class="muted">Showing {TASK_LIMIT} of {len(scheduled)}; other snoozes remain in All history.</p>'
    out+=f'<details id="quiet-hours"><summary>Quiet hours · {"Active now" if quiet_now else "Enabled" if enabled else "Off"}</summary><p class="muted">Non-urgent automatic popups pause during this interval. Due reminders and the digest retry after quiet hours; urgent and health alerts remain enabled.</p><form class="feedback" method="post" action="/feedback"><input type="hidden" name="csrf" value="{h(CSRF)}"><label>Mode<select name="quiet_enabled"><option value="off" {"selected" if not enabled else ""}>Off</option><option value="on" {"selected" if enabled else ""}>On</option></select></label><label>Start<input type="time" name="quiet_start" required value="{reminders.clock_label(start)}"></label><label>End<input type="time" name="quiet_end" required value="{reminders.clock_label(end)}"></label><button type="submit" name="choice" value="quiet_save">Save quiet hours</button></form></details>'
    return out+'</section>'


def render_deadlines(tasks, available, now, warning):
    if warning:
        return '<section class="deadline-panel"><h2>Deadlines</h2><p class="muted">Cache unavailable.</p></section>'
    if not available:
        return '<section class="deadline-panel"><h2>Deadlines</h2><p class="muted">Start mail_monitor_v3_5.py once to initialize deadline tracking.</p></section>'
    groups = {state: [] for state in TASK_GROUPS}
    for task in tasks:
        if not is_hidden(task,now): groups[task_state(task, now)].append(task)
    stats = ''.join(f'<div class="deadline-stat"><strong class="state-{state}">{len(groups[state])}</strong><span>{h(TASK_LABELS[state])}</span></div>' for state in TASK_GROUPS)
    body = ''
    for state in TASK_GROUPS:
        items = groups[state]
        if not items:
            continue
        # Stale and completed tasks are collapsed to avoid noisy old deadlines.
        collapsed = state in ('stale', 'completed')
        heading = TASK_LABELS[state]
        chunk = f'<details id="group-{state}"><summary>{h(heading)} ({len(items)})</summary>' if collapsed else f'<div class="deadline-group"><h3>{h(heading)} ({len(items)})</h3>'
        ordered = list(reversed(items)) if collapsed else items
        for task in ordered[:TASK_LIMIT]:
            alert = 'Alert recorded' if task['alerted_at'] is not None else 'No alert recorded'
            chunk += (f'<div class="deadline-row" data-scroll-key="task-{h(task["id"])}"><div><div class="task-subject">#{task["id"]} · {mail_link(task,task["subject"])}</div>'
                      f'<div class="muted">{h(task["action"] or "Review original email")}</div>'
                      f'<div class="task-note">{h(task["source"])} · {h(alert)} · {h(task["account"])}</div></div>'
                      f'<div class="due">{countdown(task, now)}<small>{h(stamp(task["due_at"]))} local</small>{completion_form(task)}{snooze_controls(task,"deadline",now,task)}</div></div>')
        if len(items) > TASK_LIMIT:
            chunk += f'<p class="muted">Showing {TASK_LIMIT} of {len(items)}. Use the monitor --deadlines command for all tasks.</p>'
        body += chunk + ('</details>' if collapsed else '</div>')
    if not tasks:
        body = '<p class="muted">No tracked deadlines yet. Unclear or missing dates may still require manual review.</p>'
    return ('<section id="deadlines" class="deadline-panel" aria-label="Tracked deadlines"><div class="sectionhead"><h2>Deadlines</h2><span class="muted">All tracked tasks · local time</span></div>'
            '<p class="muted">Countdowns are based on saved dates, not verified obligations. Confirm dates and payment status in Gmail.</p>' +
            f'<div class="deadline-counts">{stats}</div>' + body +
            '<p class="notice">Stale tasks (overdue more than 24 hours) do not trigger automatic deadline alerts. Mark complete stops deadline reminders and moves the task to Completed. The original Gmail message is unchanged.</p></section>')


def action_form(row):
    return (f'<form class="feedback" method="post" action="/feedback"><input type="hidden" name="csrf" value="{h(CSRF)}">'
            f'<input type="hidden" name="mail_account" value="{h(row["account"])}"><input type="hidden" name="mail_id" value="{h(row["message_id"])}">'
            '<button type="submit" name="choice" value="complete_action">Mark complete</button></form>')


def bill_view(bill):
    if not bill: return ''
    labels={'details':'Explicit fields found','needs_review':'Needs review','paid_notice':'Email claims payment received'}
    amount=f'{bill["amount"]} {bill["currency"]}' if bill['amount'] is not None and bill['currency'] else 'Not established'
    return (f'<div class="task-indicator"><strong>Bill details · {h(labels.get(bill["status"],"Needs review"))}</strong>'
            f'<dl class="details"><div><dt>Amount</dt><dd>{h(amount)}</dd></div><div><dt>Payment recipient</dt><dd>{h(bill["payee"] or "Not stated")}</dd></div>'
            f'<div><dt>Stated due date</dt><dd>{h(bill["due_date"] or "Not established")}</dd></div></dl>'
            f'<p class="note">{h(bill["note"])}. Unverified email text; verify recipient, amount and payment status in the official service.</p></div>')


def render_productivity(path,now,*,split=False):
    def unavailable(section):
        return (section, '<p class="notice">Bill details unavailable.</p>') if split else section
    try:
        with closing(sqlite3.connect(path.resolve().as_uri()+'?mode=ro',uri=True,timeout=3)) as db:
            db.row_factory=sqlite3.Row
            db.execute('BEGIN')
            if not productivity.exists(db,'action_completions') or not productivity.exists(db,'bill_details'):
                return unavailable('<section id="actions" class="deadline-panel"><h2>Action checklist</h2><p class="muted">Start the updated monitor once to initialize this panel.</p></section>')
            actions=productivity.undated_actions(db)
            actions=[r | {'reminder':reminders.entry(db,r['account'],r['message_id'])} for r in actions]
            actions=[r for r in actions if not is_hidden(r,now)]
            bills=db.execute("""SELECT b.*,m.subject,m.sender,r.received_at,COALESCE(d.completed_at,a.completed_at) AS completed_at
                FROM bill_details b JOIN mail m ON m.account=b.account AND m.message_id=b.message_id
                LEFT JOIN mail_receipts r ON r.account=b.account AND r.message_id=b.message_id
                LEFT JOIN deadline_tasks d ON d.account=b.account AND d.message_id=b.message_id
                LEFT JOIN action_completions a ON a.account=b.account AND a.message_id=b.message_id
                ORDER BY r.received_at DESC,b.checked_at DESC""").fetchall()
    except sqlite3.Error:
        return unavailable('<section id="actions" class="deadline-panel"><h2>Action checklist</h2><p class="muted">Local task data is unavailable. Refresh later.</p></section>')
    groups={'recent':[],'older':[],'completed':[]}
    for row in actions:
        state='completed' if row['completed_at'] is not None else 'recent' if row['received_at'] is not None and now-86400<=row['received_at']<=now else 'older'
        groups[state].append(row)
    out='<section id="actions" class="deadline-panel"><div class="sectionhead"><h2>Action checklist</h2><span class="muted"><a href="#deadlines">Timed tasks / deadlines</a></span></div><p class="muted">Saved AI action estimates without an active tracked deadline. Complete the action locally when resolved. Timed tasks are listed once in Deadlines.</p>'
    def action_row(row):
        completed=row['completed_at'] is not None
        label='Completed locally' if completed else row['priority'].title()
        received='Received '+stamp(row['received_at']) if row['received_at'] is not None else 'Receipt time unknown'
        return (f'<div class="deadline-row" data-scroll-key="{scroll_key("action",row["account"],row["message_id"])}"><div><div class="task-subject">{h(row["action"] or "Saved action")}</div><div class="muted">{mail_link(row,row["subject"])} · {h(row["sender"])}</div><div class="task-note">{h(received)} · {h(row["account"])}</div></div><div><span class="muted">{h(label)}</span>{"" if completed else action_form(row)+snooze_controls(row,"action",now)}</div></div>')
    for key,title in [('recent','Recent actions'),('older','Older / unknown-date actions'),('completed','Completed actions')]:
        items=groups[key]
        if key=='recent': out+=f'<div class="deadline-group"><h3>{title} ({len(items)})</h3>'
        elif not items: continue
        else: out+=f'<details id="actions-{key}"><summary>{title} ({len(items)})</summary>'
        out+=''.join(action_row(row) for row in items[:TASK_LIMIT]) or '<p class="muted">No recent undated actions.</p>'
        if len(items)>TASK_LIMIT: out+=f'<p class="muted">Showing {TASK_LIMIT} of {len(items)}. Other actions remain accessible in email history.</p>'
        out+='</div>' if key=='recent' else '</details>'
    checklist = out + '</section>'
    out = ''
    out+=f'<details id="bill-inventory" open><summary>Payment and bill details ({len(bills)})</summary><p class="muted">Extracted from explicit labels in email bodies. Attachments are not read. Nothing is paid automatically.</p>'
    for row in bills[:TASK_LIMIT]:
        out+=f'<div class="brief-item" data-scroll-key="{scroll_key("bill",row["account"],row["message_id"])}"><strong>{mail_link(row,row["subject"])}</strong><div class="muted">{h(row["sender"])} · {h(row["account"])}</div>{"<p class=muted>Task completed locally (not proof of payment).</p>" if row["completed_at"] is not None else ""}{bill_view(row)}</div>'
    if not bills: out+='<p class="muted">No explicit bill details collected yet.</p>'
    if len(bills)>TASK_LIMIT: out+=f'<p class="muted">Showing {TASK_LIMIT} of {len(bills)}. Open the relevant email in history for its extracted details.</p>'
    out += '</details>'
    return (checklist, out) if split else checklist + out


def priority_controls(row):
    if row['status']!='done' or row['display_priority'] not in priority_feedback.LEVELS:
        return ''
    manual=row['manual_priority'] if 'manual_priority' in row.keys() else None
    auto=(row['automatic_priority'] if 'automatic_priority' in row.keys() else None)
    raw=row['model_priority'] if 'model_priority' in row.keys() else None
    source=row['priority_source'] if 'priority_source' in row.keys() else None
    choices=''.join(f'<option value="{p}"'+(' selected' if p==row['display_priority'] else '')+f'>{p.title()}</option>' for p in reversed(priority_feedback.LEVELS))
    key=scroll_key('priority',row['account'],row['message_id'])
    reset='<button type="submit" name="choice" value="reset_priority">Use automatic rating</button>' if manual else ''
    note=(f'Automatic: {h(auto.upper())} · Model: {h(raw.upper() if raw else "not recorded / rule-only")}' if auto else 'Legacy rating; original model output not recorded.')
    if source: note+=' · '+h(source)
    if manual: note+=' · Manual override active'
    return f'''<details id="{key}" class="priority-editor"><summary>{'Manual priority · '+h(manual.title()) if manual else 'Correct priority'}</summary><p class="note">{note}</p><form class="feedback" method="post" action="/feedback"><input type="hidden" name="csrf" value="{h(CSRF)}"><input type="hidden" name="mail_account" value="{h(row['account'])}"><input type="hidden" name="mail_id" value="{h(row['message_id'])}"><label for="{key}-choice">Priority</label><select id="{key}-choice" name="new_priority">{choices}</select><button class="primary" type="submit" name="choice" value="set_priority">Save correction</button>{reset}</form><p class="note">Your correction stays until reset and may teach future classifications. Low/Normal pauses reminders for this email; Important keeps deadline reminders but the chosen priority will not auto-change. Gmail is unchanged.</p></details>'''


def render_priority_audit(path):
    try:
        with closing(sqlite3.connect(path.resolve().as_uri()+'?mode=ro',uri=True,timeout=3)) as db:
            db.row_factory=sqlite3.Row
            total,active,rows=priority_feedback.audit(db)
    except sqlite3.Error:
        return ''
    entries=[]
    for r in rows:
        choice=r['corrected_priority']
        label=(h(r['previous_priority'].upper())+' to '+h(choice.upper()) if choice else 'Reset to automatic rating')
        raw=h(r['model_priority'].upper()) if r['model_priority'] else 'not recorded / rule-only'
        entries.append(f'<article class="brief-item" data-scroll-key="correction-{r["id"]}"><strong>{h(r["subject"])}</strong><p>{label}</p><div class="muted">Model: {raw} · Automatic: {h(r["automatic_priority"].upper())} · {h(stamp(r["changed_at"]))}</div></article>')
    content=''.join(entries) or '<p class="brief-empty">No corrections yet. Open Correct priority on any successfully analyzed email.</p>'
    return f'<details id="priority-history" class="deadline-panel priority-log"><summary>Priority learning · {total} corrections · {active} active overrides</summary><p class="muted">Latest 15 changes. Counts reflect explicit feedback, not measured classifier accuracy. Reset removes the training example but retains this log.</p>{content}</details>'


def sender_buttons(stats):
    labels={'vip':'Mark VIP','muted':'Mute routine mail','auto':'Use automatic'}
    return ''.join(f'<button type="submit" name="choice" value="sender_{mode}"'+
        (' disabled' if mode==stats['mode'] else '')+f'>{label}</button>' for mode,label in labels.items())


def sender_controls(row):
    addr=senders.address(row['sender'])
    if not addr: return ''
    stats=row.get('sender_stats',{'mode':'auto','learned':False,'replies':0,'positive':0,'negative':0}) if isinstance(row,dict) else {'mode':'auto','learned':False,'replies':0,'positive':0,'negative':0}
    mode=stats['mode']; label={'auto':'Automatic','vip':'VIP','muted':'Muted'}[mode]
    if mode=='auto' and stats['learned']: label+=' (learned important)'
    key=scroll_key('sender',row['account'],row['message_id'])
    return f'''<details id="{key}" class="priority-editor"><summary>Sender · {h(label)}</summary><p class="note">{h(addr)} · {stats['replies']} sampled reply conversations · {stats['positive']} positive / {stats['negative']} conflicting corrections</p><form class="feedback" method="post" action="/feedback"><input type="hidden" name="csrf" value="{h(CSRF)}"><input type="hidden" name="mail_account" value="{h(row['account'])}"><input type="hidden" name="mail_id" value="{h(row['message_id'])}">{sender_buttons(stats)}</form><p class="note">Applies to future analyses and rechecks; existing priorities are not changed. VIP prioritizes direct mail. Muted lowers routine mail only; important and urgent mail remain protected. Interest preferences are separate. Sender addresses are not authenticated identities.</p></details>'''


def render_sender_panel(path):
    try:
        with closing(sqlite3.connect(path.resolve().as_uri()+'?mode=ro',uri=True,timeout=3)) as db:
            db.row_factory=sqlite3.Row
            prefs=senders.explicit_preferences(db)
            states=senders.sync_states(db)
            entries=[]
            for r in prefs[:100]:
                stats=senders.evidence(db,r['account'],r['address'])
                entries.append(f'''<article class="brief-item" data-scroll-key="{scroll_key('sender-mode',r['account'],r['address'])}"><strong>{h(r['address'])} · {h(r['mode'].upper())}</strong><div class="muted">{h(r['account'])} · {stats['replies']} sampled reply conversations</div><form class="feedback" method="post" action="/feedback"><input type="hidden" name="csrf" value="{h(CSRF)}"><input type="hidden" name="sender_account" value="{h(r['account'])}"><input type="hidden" name="sender_address" value="{h(r['address'])}">{sender_buttons(stats)}</form></article>''')
    except sqlite3.Error: return ''
    state=''.join(f'<p class="muted">{h(r["account"])} · {h(r["status"])}'+
        (' · Last completed sample '+h(stamp(r['last_success'])) if r['last_success'] else '')+'</p>' for r in states)
    content=''.join(entries) or '<p class="brief-empty">No VIP or muted senders yet. Open Sender on an email to choose a mode.</p>'
    if len(prefs)>100: content+='<p class="note">Showing latest 100 settings; edit others from an email.</p>'
    return f'''<details id="sender-intelligence" class="deadline-panel" open><summary>Sender intelligence · {len(prefs)} explicit settings</summary><p class="muted">Automatic mode can raise normal direct mail after two matching explicit IMPORTANT corrections or replies in three different conversations. A conflicting correction prevents automatic promotion. The reply sample uses at most 100 recent Sent IDs, within 90 days, and refreshes every six hours. No additional AI calls; no Gmail changes.</p>{state or '<p class="muted">Sent metadata sampling has not run yet.</p>'}{content}</details>'''


def render_security_report(report, key):
    if not report:
        return '<p class="note">Security review not yet run on this saved email.</p>'
    try:
        return security_details(report, key)
    except (KeyError, TypeError, AttributeError):
        # Keep the inbox usable if saved metadata is incomplete or from an
        # older analyzer. Never turn missing evidence into a clean verdict.
        return ('<p class="note"><strong class="important">Security: Review carefully.</strong> '
                'Saved security details are incomplete. Check the original message.</p>')


def security_details(report, key):
    levels={'review':'Review carefully','caution':'Caution','incomplete':'Incomplete scan','not flagged':'No obvious signals'}
    level=report['level']; label=levels.get(level,'Unknown')
    color='urgent' if level=='review' else 'important' if level=='caution' else 'muted'
    results=report['authentication']['results']
    body='<p class="note">'+h(report['authentication']['source'])+' · '+h(' · '.join(k.upper()+': '+results.get(k,'not reported') for k in security.METHODS))+'</p>'
    body+='<p class="muted">Reported SPF, DKIM and DMARC results are not independent verification. A pass does not mean the email is safe.</p>'
    if report.get('from_domains'): body+='<p>From host: '+h(', '.join(report['from_domains']))+'</p>'
    if report.get('reply_to_domains'): body+='<p>Reply-To host: '+h(', '.join(report['reply_to_domains']))+'</p>'
    body+='<p>'+h(str(report['link_count'])+' unique link observations; '+str(report['domain_count'])+' destination host(s).')+'</p>'
    if report.get('domains'): body+='<p class="note">Hosts (text only): '+h(', '.join(report['domains']))+'</p>'
    if report.get('signals'):
        body+='<ul>'+''.join('<li>'+h(security.SIGNALS.get(code,'Unrecognized signal'))+'</li>' for code in report['signals'])+'</ul>'
    for finding in report.get('findings',[])[:12]:
        detail=finding['host']
        if finding.get('displayed'): detail+=' · displayed: '+', '.join(finding['displayed'])
        if finding.get('redirect_hosts'): detail+=' · encoded target: '+', '.join(finding['redirect_hosts'])
        body+='<p class="note"><strong>'+h(detail)+'</strong> · '+h(', '.join(code.replace('_',' ') for code in finding['flags']))+'</p>'
    if len(report.get('findings',[]))>12: body+='<p class="note">Only the first 12 flagged destinations are displayed.</p>'
    for note in report.get('notes',[]): body+='<p class="note">Coverage: '+h(note)+'</p>'
    body+='<p class="note">Local heuristic review only. Links and redirects are never opened; attachments and QR images are not inspected. Verify sensitive requests through a known official channel.</p>'
    return f'<details class="brief-history" id="{h(key)}"><summary><strong class="{color}">Security: {h(label)}</strong></summary>{body}</details>'


def render_security_panel(path,now):
    try:
        with closing(sqlite3.connect(path.resolve().as_uri()+'?mode=ro',uri=True,timeout=3)) as db:
            db.row_factory=sqlite3.Row
            counts,rows=security.recent(db,now)
    except sqlite3.Error:
        return ''
    review=counts.get('review',0); caution=counts.get('caution',0)
    checked=sum(v for k,v in counts.items() if k!='not checked')
    inner=f'<p class="muted">Last 24 hours: {review} review · {caution} caution · {checked} checked · {counts.get("not checked",0)} not checked · {counts.get("incomplete",0)} incomplete. Includes snoozed mail.</p>'
    for row in rows:
        key=scroll_key('security-panel',row['account'],row['message_id'])
        inner+=f'<article class="brief-item"><h3>{mail_link(row,row["subject"])}</h3><p class="muted">{h(row["sender"])} · {h(stamp(row["received_at"]))}</p>'+render_security_report(row['report'],key)+'</article>'
    if review+caution>len(rows): inner+='<p class="note">More flagged mail is available in the saved email list.</p>'
    if not rows: inner+='<p class="note">No flagged recent messages in the local cache. This is not a safety verdict.</p>'
    return f'<section id="security-review" class="briefing"><details id="security-recent" open><summary><strong>Security review</strong> · {review} review · {caution} caution</summary>{inner}</details></section>'


def render_mail(row, task=None, now=None):
    """One saved analysis. Show the action first and keep supporting evidence close."""
    now = time.time() if now is None else now
    row = dict(row)
    priority = row['display_priority']
    key = key_for(row)
    sender, avatar, addr = sender_info(row['sender'])
    received = row.get('received_at')
    receipt = 'Received ' + stamp(received) if received is not None else 'Receipt time unknown · history only'
    report = row.get('security')
    security_box = render_security_report(report, scroll_key('security-mail', row['account'], row['message_id']))
    flagged = report and report['level'] in ('review', 'caution')
    top_warning = f'<div class="warning">{security_box}</div>' if flagged else ''
    summary = notes = action = ''
    details = f'<p class="note">Analyzed {h(stamp(row["updated_at"]))} · {h(row["account"])}</p>'
    if priority != 'unknown':
        summary = (f'<section class="ai-summary"><h3>{icon("spark")}AI summary</h3>'
                   f'<p class="summary" dir="auto">{h(row["summary"]) or "No summary available."}</p>')
        if row.get('original_summary') and row['original_summary'] != row['summary'] and not row['summary'].startswith('[Translation '):
            summary += f'<details id="original-{key}"><summary>Show original summary</summary><p dir="auto">{h(row["original_summary"])}</p></details>'
        summary += '</section>'
        try:
            warnings = json.loads(row['warnings'] or '[]')
            if not isinstance(warnings, list):
                warnings = []
        except (TypeError, ValueError):
            warnings = ['Analysis notes could not be read.']
        for warning in warnings:
            notes += f'<p class="note">{icon("warn")}Note: {h(warning)}</p>'

        def stated(value):
            return (value or '').strip().casefold().strip('.') not in {
                '', 'none', 'none stated', 'none apparent', 'not stated', 'n/a', 'no action',
                'no action needed', 'no action required', 'not specified',
            }

        needed = productivity.actionable(row)
        if task or stated(row['action']) or stated(row['deadline']):
            content = f'<p dir="auto">{h(row["action"])}</p>' if stated(row['action']) else ''
            complete = ''
            if task:
                content += (f'<div class="due-line">{icon("calendar")}{countdown(task, now)}'
                            f'<time>{h(stamp(task["due_at"]))} local</time></div>')
                source = f'Deadline #{task["id"]} · {h(task["source"])}'
                if stated(row['deadline']):
                    source += f' · {h(row["deadline"])}'
                details += f'<p class="note">{source}</p>'
                if task['source'] != 'source-text rule':
                    content += '<small>Estimated deadline. Check the original email.</small>'
                complete = completion_form(task)
            else:
                if stated(row['deadline']):
                    content += f'<div class="due-line">{icon("calendar")}Deadline · {h(row["deadline"])}</div>'
                if row.get('action_completed') is not None:
                    content += f'<p class="done">{icon("done")}Action completed locally.</p>'
                elif needed:
                    complete = action_form(row)
            title = 'Required action' if needed or task else 'Action & timing'
            action = (f'<section class="next-action"><div><h3>{title}</h3>{content}</div>{complete}</section>')
        if stated(row['reason']):
            details += f'<p>Why this priority · {h(row["reason"])}</p>'
    else:
        summary = f'<section class="warning"><h3>Manual review needed.</h3><p class="summary">{h(row["error"])}</p>'
        if row['status'] == 'failed':
            summary += f'<p class="note">Failed attempts: {h(row["attempts"])} / 3.'
            if row['attempts'] < 3:
                summary += f' Eligible for retry after {h(stamp(row["retry_at"]))}.'
            else:
                summary += ' Automatic retry limit reached.'
            summary += '</p>'
        summary += '</section>'
    if row.get('source_language'):
        detected = row['source_language']
        details += f'<p class="note">Detected source language: {h(detected["language"])} · {h(detected["evidence"])} (AI estimate).</p>'
    conversation = row.get('conversation')
    if conversation and conversation['status'] in ('ready', 'summary retry') and conversation['reply_at'] is not None:
        notes += f'<p class="note">Direct reply sent {h(stamp(conversation["reply_at"]))}. Reply evidence only. Verify whether the request is resolved.</p>'
    details += '<p class="note">AI can miss details. Check the original before acting. Attachments and omitted text are excluded. Changes here are local to Mail Assistant.</p>'
    controls = snooze_controls(row, 'mail', now, task) + priority_controls(row) + sender_controls(row)
    if not flagged:
        controls += security_box
    controls += f'<details id="details-{key}"><summary>Analysis details</summary>{details}</details>'
    return f'''<article class="mail" id="{key}" data-scroll-key="{key}" tabindex="-1">
      <header class="mail-head">
        <div class="mail-label"><span class="pill {COLORS[priority]}">{label_for(priority)}</span>
        <span class="muted">{h(receipt)}</span>{gmail_link(row)}</div>
        <h2 dir="auto">{h(row["subject"]) or "(No subject)"}</h2>
        <div class="byline">{avatar}<div><bdi>{sender}</bdi><span class="sender-address">{addr}</span>
        <div class="muted">To {h(row["account"])}</div></div></div>
      </header>
      {top_warning}{summary}{action}{bill_view(row.get("bill"))}{notes}
      <div class="message-options">{controls}</div>
    </article>'''



def render_conversation(rows,task_map,now):
    """Group the current filtered page without changing per-message counts or controls."""
    groups={}; order=[]
    for row in rows:
        c=row.get('conversation') if isinstance(row,dict) else None
        key=(row['account'],c['thread_id'],'thread') if c else (row['account'],row['message_id'],'message')
        if key not in groups: groups[key]=[];order.append(key)
        groups[key].append(row)
    rendered=[]
    for key in order:
        items=groups[key];c=items[0].get('conversation') if isinstance(items[0],dict) else None
        cards=''.join(render_mail(r,task_map.get((r['account'],r['message_id'])),now) for r in items)
        if not c or (c['total']<2 and len(items)<2):
            rendered.append(cards);continue
        stable=scroll_key('thread',key[0],key[1])
        usable=c['status'] in ('ready','summary retry')
        detail=f'{c["total"]} messages in saved conversation · {len(items)} in this view'
        inner=f'<p class="muted">{h(detail)}</p>'
        if usable:
            inner+=f'<p class="summary">{h(c["summary"]) or "No AI conversation summary available."}</p><p class="note">{h(c["coverage"])} Last checked: {h(stamp(c["checked_at"]))}.</p>'
            inner+='<ol class="conversation-timeline">'
            for m in c['timeline']:
                direction={'sent':'You sent','received':'Received','uncertain':'Direction unverified'}.get(m['role'],'Unknown')
                when=stamp(m['sent_at']) if m['sent_at'] is not None else 'Time unknown'
                reply=' · Direct reply observed' if m['reply_at'] is not None else ''
                inner+=f'<li><strong>{h(direction)}</strong> · {h(when)} · {h(m["sender"])}<br>{h(m["subject"])}{h(reply)}</li>'
            inner+='</ol>'
            if c['total']>len(c['timeline']): inner+='<p class="note">Timeline shows only the latest 30 messages.</p>'
            inner+='<p class="note">A sent reply is not proof that an action is complete. Priorities and reminders are unchanged.</p>'
        else:
            inner+='<p class="note">Conversation refresh pending or unavailable; previous reply evidence is not displayed as current.</p>'
        rendered.append(f'<section class="conversation" data-scroll-key="{stable}">{cards}<details id="{stable}"><summary>Conversation · {h(items[0]["subject"])} · {h(detail)}</summary>{inner}</details></section>')
    return ''.join(rendered)

def render_health(path, snapshot=None):
    status,detail,state=snapshot or reliability.health_view(path.parent/'monitor_health.json')
    name={'healthy':'Healthy','working':'Working','degraded':'Needs attention','stalled':'Stalled','stopped':'Stopped','unknown':'Unknown'}.get(status,'Unknown')
    extra=[]
    if isinstance(state.get('last_success'),(int,float)): extra.append('Last successful scan: '+stamp(state['last_success']))
    if isinstance(state.get('covered_until'),(int,float)): extra.append('Inbox discovery through: '+stamp(state['covered_until']))
    if isinstance(state.get('pending'),int): extra.append('Queued messages: '+str(state['pending']))
    if isinstance(state.get('last_backup'),(int,float)): extra.append('Last backup check: '+stamp(state['last_backup']))
    if isinstance(state.get('unknown_this_scan'),int): extra.append('Needs review this scan: '+str(state['unknown_this_scan']))
    return ('<section id="health" class="health-card" aria-label="Monitor health">'
            f'<strong>Monitor: {h(name)}</strong><p>{h(detail)}</p>'
            + ('<p class="muted">'+h(' · '.join(extra))+'</p>' if extra else '')+'</section>')


def render_language_subscriptions(path, *, split=False):
    try:
        with closing(sqlite3.connect(path.resolve().as_uri()+'?mode=ro',uri=True,timeout=3)) as db:
            db.row_factory=sqlite3.Row
            choice=language.locale(db)
            groups=subscriptions.inventory(db)
    except sqlite3.Error:
        unavailable = '<section id="language-subscriptions"><p class="note">Language and subscription settings unavailable; refresh later.</p></section>'
        return (unavailable, '<p>Subscription list unavailable.</p>') if split else unavailable
    form=feedback_form('summary_language', 'set', list(language.LOCALES.items()), choice)
    cards=[]
    for group in groups[:subscriptions.DISPLAY_LIMIT]:
        stats=f'{group["recent"]} saved messages in 90 days · {group["disliked"]} disliked · {group["liked"]} liked'
        if group['known_read']:
            stats+=f' · {group["unread_count"]}/{group["known_read"]} unread at scan time'
        recent=stamp(group['received_at']) if group['received_at'] is not None else 'Receipt time unknown'
        options=[]
        for option in group['options']:
            if isinstance(option,dict) and isinstance(option.get('value'),str):
                options.append(f'<div class="note"><strong>{h(option.get("kind","Option"))}</strong><br><code style="overflow-wrap:anywhere;user-select:all">{h(option["value"])}</code></div>')
        opts=''.join(options) or '<p class="note">No supported unsubscribe address in the latest saved headers. Review the original email.</p>'
        suggestion='<p class="note"><strong>Consider unsubscribing</strong> · repeated confirmed dislikes, no liked or important messages in the sample, no known replies.</p>' if group['suggest'] else ''
        one='<p class="note">Sender claims one-click support. No request will be sent.</p>' if group['one_click_claim'] else ''
        key=scroll_key('subscription',group['account'],group['list_key'])
        cards.append(f'<article class="brief-item" data-scroll-key="{key}"><h3>{h(group["list_name"])}</h3><p class="muted">{h(group["sender"])} · {h(group["account"])} · {h(stats)}</p>{suggestion}<details id="{key}"><summary>Unsubscribe options · latest saved message</summary><p class="note">{h(recent)}. These are unverified sender-supplied addresses, possibly expired. No external link is opened automatically. Prefer Gmail’s own unsubscribe control for a recognized sender.</p>{opts}{one}</details></article>')
    listing=''.join(cards) or '<p class="brief-empty">No mailing-list headers recorded yet. Start the monitor or run the subscription metadata sync with the monitor stopped.</p>'
    if len(groups)>subscriptions.DISPLAY_LIMIT:
        listing+=f'<p class="note">Showing {subscriptions.DISPLAY_LIMIT} of {len(groups)} saved lists, suggestions first.</p>'
    n=sum(g['suggest'] for g in groups)
    settings = f'<section id="language-subscriptions" class="briefing"><details id="language-preferences" open><summary><strong>Summary language</strong> · {h(language.LOCALES[choice])}</summary><p class="note">Choose a display language. New and recent saved email, interest and conversation summaries are translated locally in the background while the monitor is running. Pending or failed translations show the original. Subject, topic labels, actions, deadlines and priority rules are unchanged.</p>{form}</details></section>'
    lists = f'<details id="subscription-manager" open><summary><strong>Subscriptions</strong> · {len(groups)} lists · {n} suggestions</summary><p class="note">Based on mailing-list headers, not verified sender identity. Unread status is a snapshot, not evidence of engagement. Suggestions use your confirmed dislikes; no automatic unsubscribe or link checks.</p>{listing}</details>'
    return (settings, lists) if split else settings + lists


def tool_views(path, now, scope, tasks, has_deadlines, briefing, warning, health, last_text):
    """Render secondary screens independently of the message list and its filters."""
    fallback = f'<p class="empty">{h(warning) if warning else "This view is unavailable. Try refreshing."}</p>'
    parts = []
    if not warning:
        if scope == 'recent':
            parts.append(view('briefing', 'Daily briefing', render_briefing(briefing)))
        actions, bills = render_productivity(path, now, split=True)
        deadlines = render_deadlines(tasks, has_deadlines, now, warning)
        tabs = [('deadlines', 'Deadlines'), ('actions', 'Checklist'), ('bill-inventory', 'Bills')]
        for (key, label), panel in zip(tabs, (deadlines, actions, bills)):
            parts.append(view(key, 'Tasks', panel or fallback, tabs, 'deadlines'))
        parts.append(view('reminders', 'Reminders', render_reminders(path, now)))
        parts.append(view('security-review', 'Security', render_security_panel(path, now) or fallback))
        parts.append(view('learning', 'Interests', render_learning(briefing[5], briefing[6], now)))
        parts.append(view('sender-intelligence', 'Senders', render_sender_panel(path) or fallback))
        language_panel, lists = render_language_subscriptions(path, split=True)
        parts.append(view('subscription-manager', 'Subscriptions', lists))
    else:
        for key, title in (('briefing', 'Daily briefing'), ('deadlines', 'Tasks'), ('reminders', 'Reminders'),
                           ('security-review', 'Security'), ('learning', 'Interests'),
                           ('sender-intelligence', 'Senders'), ('subscription-manager', 'Subscriptions')):
            parts.append(view(key, title, fallback))
        language_panel = fallback
    appearance = f'''<section id="settings" class="settings-card">
      <h2>Appearance</h2>
      <label for="theme">Theme</label>
      <select id="theme"><option value="system">Use device setting</option>
      <option value="light">Light</option><option value="dark">Dark</option></select>
      <p class="note">Saved on this device.</p>
      <label class="refresh-setting"><input type="checkbox" id="auto-setting"> Refresh this tab every 30 seconds</label>
      </section>'''
    shortcuts = '''<details id="shortcuts"><summary>Keyboard shortcuts</summary>
      <p><kbd>/</kbd> Search · <kbd>J</kbd> Next message · <kbd>K</kbd> Previous message ·
      <kbd>Esc</kbd> Back to the list or close a menu</p></details>'''
    quiet = '<a class="setting-link" href="#quiet-hours">Quiet hours for notifications ' + icon('arrow') + '</a>' if not warning else ''
    settings = appearance + language_panel + tools.render_mobile(CSRF, now) + quiet + shortcuts
    parts.append(view('settings', 'Settings', settings))
    info = (f'<div id="system">{health}<p class="muted" id="last-analysis">{h(last_text)}</p>'
            '<p class="note">This dashboard reads the local cache. Refresh reloads saved results. '
            'The monitor scans Gmail separately. Gmail is read-only.</p></div>')
    operations = tools.render_services() + tools.render_classification(path, SCOPES[scope][1], now)
    if not warning:
        operations += render_priority_audit(path)
    parts.append(view('system', 'System', info + operations))
    return ''.join(parts)


def page_html(path, params):
    priority = params.get('priority', ['all'])[0]
    if priority not in ('all', *PRIORITIES):
        priority = 'all'
    scope = params.get('scope', ['recent'])[0]
    if scope not in SCOPES:
        scope = 'recent'
    search = params.get('q', [''])[0][:200].strip()
    sort = params.get('sort', ['priority'])[0]
    if sort not in ('priority', 'newest'):
        sort = 'priority'
    try:
        page = max(1, min(1000000, int(params.get('page', ['1'])[0])))
    except ValueError:
        page = 1
    filters = tools.normalized_filters({k: params.get(k, ['any'])[0] for k in tools.FILTERS})
    if filters['reminder'] == 'scheduled':
        scope = 'history'
    message = params.get('message', [''])[0]
    if not re.fullmatch(r'mail-[a-f0-9]{24}', message):
        message = None

    def url(**overrides):
        query = dict(scope=scope, priority=priority, q=search, sort=sort, page=page) | filters | overrides
        if message and not overrides:
            query['message'] = message
        if query['scope'] != 'history' and query['reminder'] == 'scheduled':
            query['reminder'] = 'any'
        return '/?' + urlencode({k: v for k, v in query.items() if k not in tools.FILTERS or v != 'any'})

    warning = None
    now = time.time()
    try:
        counts, last, matched, pages, page, rows, tasks, has_deadlines, briefing = read_cache(
            path, priority, search, sort, page, scope, now, filters, message, count_matches=True)
    except sqlite3.Error:
        counts, last, matched, pages, page = dict.fromkeys(PRIORITIES, 0), None, 0, 1, 1
        rows, tasks, has_deadlines, briefing = [], [], False, None
        warning = ('No cache found yet. Start mail_monitor_v3_5.py to create it, then refresh.' if not path.exists()
                   else 'The cache is unavailable or busy. Check the monitor and refresh. No counts are available.')
    snapshot = reliability.health_view(path.parent / 'monitor_health.json')
    status = snapshot[0]
    status_text = {'healthy': 'Monitor online', 'working': 'Scanning mail', 'degraded': 'Needs attention',
                   'stalled': 'Monitor stalled', 'stopped': 'Monitor stopped'}.get(status, 'Status unknown')
    last_text = ('Last saved result: ' + stamp(last)) if last else 'No saved results yet'
    if warning:
        status_text = last_text = 'Cache unavailable'
        status = 'degraded'
    due = sum(task_state(t, now) in ('soon', 'overdue') and not is_hidden(t, now) for t in tasks)
    navigation = sidebar(sum(counts.values()), due, status, status_text, scope == 'recent' or bool(warning))
    panels = tool_views(path, now, scope, tasks, has_deadlines, briefing, warning, render_health(path, snapshot), last_text)
    clear_url = url(priority='all', q='', sort='priority', page=1, **dict.fromkeys(tools.FILTERS, 'any'))
    form = toolbar(url, scope, search, priority, sort, filters, PRIORITIES, tools.filter_form(filters), clear_url)
    captions = [tools.FILTERS[k][v] for k, v in filters.items() if v != 'any']
    if priority in ('normal', 'low'):
        captions.insert(0, label_for(priority))
    if search:
        captions.insert(0, '“' + search + '”')
    if message:
        captions.insert(0, 'Linked message')
    if sort == 'newest':
        captions.append('Newest first')
    narrowed = ' · '.join(captions)
    list_top = list_header(url, scope, counts, priority, matched, warning, narrowed, clear_url)
    reader = pagination = ''
    if rows:
        listing = ''.join(mail_row(r, now) for r in rows)
        task_map = {(t['account'], t['message_id']): t for t in tasks}
        reader = (f'<section class="reader" aria-label="Reading pane">{reader_bar()}'
                  f'<div class="reader-content">{render_conversation(rows, task_map, now)}</div></section>')
    elif warning:
        listing = (f'<div class="empty">{icon("warn")}<h2>Mail unavailable</h2><p>{h(warning)}</p>'
                   '<a href="#system" class="btn">Check system</a></div>')
    else:
        reset = f'<a href="{h(clear_url)}" class="btn">Clear filters</a>' if narrowed or priority != 'all' else ''
        wider = (f'<a href="{h(url(scope="history",page=1))}" class="btn">All history</a>'
                 if scope != 'history' else '')
        title = 'No matching messages' if reset else 'No saved emails in this range'
        listing = f'<div class="empty">{icon("inbox")}<h2>{title}</h2>{reset}{wider}</div>'
    if pages > 1:
        prev = f'<a class="btn" href="{h(url(page=page-1))}">Previous</a>' if page > 1 else '<span></span>'
        nxt = f'<a class="btn" href="{h(url(page=page+1))}">Next</a>' if page < pages else '<span></span>'
        pagination = (f'<nav id="mail-pagination" class="pagination" aria-label="Pagination">{prev}'
                      f'<span class="muted">Page {page} of {pages}</span>{nxt}</nav>')
    return f'''<!doctype html><html lang="en"><head><meta charset="utf-8">
    <meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
    <meta name="color-scheme" content="light dark"><title>AI Mail Assistant</title><style>{CSS}</style></head>
    <body><a class="skip" href="#mail-results">Skip to messages</a>
    <div id="live-content" data-cache-ok="{int(not warning)}" data-refresh="{REFRESH_SECONDS}" data-ui="{UI_VERSION}">
      {navigation}
      <main id="workspace">
        {topbar(form, url())}
        <section id="inbox" data-view="inbox" data-group="inbox" class="view inbox{' no-results' if not rows else ''}" aria-label="Inbox">
          <div class="message-list">
            {list_top}
            <nav class="rows" id="mail-results" aria-label="Messages" tabindex="-1">{listing}</nav>
            {pagination}
          </div>{reader}
        </section>
        {panels}
      </main>
    </div>
    <div id="action-status" role="status" aria-live="polite" hidden></div>
    <script>{JS}</script></body></html>'''



class Handler(BaseHTTPRequestHandler):
    timeout=15

    def require_password(self):
        config=getattr(self.server,'password_config',None)
        values=self.headers.get_all('Authorization',[])
        if (len(values)<=1 and auth.authorized(values[0] if values else '',config)):
            return True
        self.send_response(401)
        self.send_header('WWW-Authenticate','Basic realm="AI Mail Assistant", charset="UTF-8"')
        self.send_header('Cache-Control','no-store')
        self.send_header('Content-Length','0')
        self.send_header('Connection','close')
        self.end_headers()
        self.close_connection=True
        return False

    def do_POST(self):
        if not tailscale_access.allowed(self, post=True):
            self.send_error(403); return
        if not self.require_password(): return
        if self.path!='/feedback':
            self.send_error(404); return
        try:
            n=int(self.headers.get('Content-Length','0'))
            if not 0<n<=4096 or self.headers.get_content_type()!='application/x-www-form-urlencoded':
                raise ValueError('bad body')
            form=parse_qs(self.rfile.read(n).decode('utf-8'),keep_blank_values=True,max_num_fields=8,strict_parsing=True)
            if any(len(v)!=1 for v in form.values()):
                raise ValueError('duplicate field')
            fields={k:v[0] for k,v in form.items()}
            if not hmac.compare_digest(fields.get('csrf','').encode('utf-8'),CSRF.encode('utf-8')):
                self.send_error(403); return
            choice=fields.get('choice','')
            redirect='/#learning'
            with closing(sqlite3.connect(self.server.db_path.resolve().as_uri()+'?mode=rw',uri=True,timeout=3)) as db:
                db.row_factory=sqlite3.Row
                if set(fields)==tools.MOBILE_FIELDS and choice=='mobile_save':
                    ok=tools.save_mobile(fields)
                    redirect='/#mobile-preferences'
                elif set(fields)=={'csrf','choice','candidate'}:
                    cid=int(fields['candidate'])
                    if not 0<cid<=2**63-1: raise ValueError('bad id')
                    ok=interests.feedback(db,cid,choice)
                elif set(fields)=={'csrf','choice','summary_language'} and fields['summary_language']=='set':
                    ok=language.set_locale(db,choice)
                    redirect='/#language-subscriptions'
                elif set(fields)=={'csrf','choice','task_id'} and choice=='complete_deadline':
                    from mail_monitor_v3_5 import complete_deadline
                    task_id=int(fields['task_id'])
                    if not 0<task_id<=2**63-1: raise ValueError('bad task id')
                    ok=complete_deadline(db,task_id)
                    redirect='/#deadlines'
                elif set(fields)=={'csrf','choice','topic'}:
                    ok=interests.change_preference(db,fields['topic'],choice)
                elif set(fields)=={'csrf','choice','mail_account','mail_id'} and choice=='complete_action':
                    from mail_monitor_v3_5 import complete_action
                    ok=complete_action(db,fields['mail_account'],fields['mail_id'])
                    redirect='/#actions'
                elif set(fields)=={'csrf','choice','mail_account','mail_id','remind_when'} and choice=='snooze_set':
                    ok=reminders.schedule(db,fields['mail_account'],fields['mail_id'],fields['remind_when'])
                    if not ok:
                        self.send_error(400,'Email is urgent, completed or the reminder overlaps its critical deadline window'); return
                    redirect='/#reminders'
                elif set(fields)=={'csrf','choice','mail_account','mail_id'} and choice=='snooze_cancel':
                    ok=reminders.cancel(db,fields['mail_account'],fields['mail_id'])
                    redirect='/#reminders'
                elif set(fields)=={'csrf','choice','quiet_enabled','quiet_start','quiet_end'} and choice=='quiet_save':
                    ok=reminders.set_quiet(db,fields['quiet_enabled'],fields['quiet_start'],fields['quiet_end'])
                    redirect='/#reminders'
                elif set(fields)=={'csrf','choice','mail_account','mail_id','new_priority'} and choice in ('set_priority','reset_priority'):
                    from mail_store import track_result
                    if choice=='set_priority' and fields['new_priority'] not in priority_feedback.LEVELS:
                        raise ValueError('bad priority')
                    selected='reset' if choice=='reset_priority' else fields['new_priority']
                    ok=priority_feedback.correct(db,fields['mail_account'],fields['mail_id'],selected,track_result=track_result)
                    redirect='/#mail-results'
                elif set(fields)=={'csrf','choice','mail_account','mail_id'} and choice in ('sender_vip','sender_muted','sender_auto'):
                    ok=senders.set_mode(db,fields['mail_account'],'',choice.removeprefix('sender_'),mid=fields['mail_id'])
                    redirect='/#mail-results'
                elif set(fields)=={'csrf','choice','sender_account','sender_address'} and choice in ('sender_vip','sender_muted','sender_auto'):
                    ok=senders.set_mode(db,fields['sender_account'],fields['sender_address'],choice.removeprefix('sender_'))
                    redirect='/#sender-intelligence'
                else:
                    raise ValueError('bad fields')
            if not ok:
                self.send_error(400,'Invalid or unavailable feedback'); return
        except (ValueError,UnicodeError,OverflowError):
            self.send_error(400); return
        except BlockingIOError:
            self.send_error(409,'Mobile delivery busy; try again'); return
        except (sqlite3.Error,OSError):
            self.send_error(503,'Local preference storage unavailable'); return
        # AJAX feedback returns no redirect; preserve the current view. Native
        # form submission remains a safe fallback when JavaScript is unavailable.
        if self.headers.get('Accept') == 'application/json':
            self.send_response(204)
        else:
            self.send_response(303)
            self.send_header('Location',redirect)
        self.send_header('Cache-Control','no-store')
        self.send_header('Content-Length','0')
        self.end_headers()

    def do_GET(self):
        if not tailscale_access.allowed(self):
            self.send_error(403); return
        if not self.require_password(): return
        try:
            target = urlsplit(self.path)
            if target.scheme or target.netloc or target.path != '/':
                self.send_error(404)
                return
            params = parse_qs(target.query, keep_blank_values=True, max_num_fields=20)
        except ValueError:
            self.send_error(400)
            return
        payload = page_html(self.server.db_path, params).encode('utf-8', errors='replace')
        self.send_response(200)
        self.send_header('Content-Type', 'text/html; charset=utf-8')
        self.send_header('Content-Length', str(len(payload)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('Content-Security-Policy', f"default-src 'none'; style-src 'unsafe-inline'; script-src 'sha256-{SCRIPT_HASH}'; connect-src 'self'; form-action 'self'; base-uri 'none'; frame-ancestors 'none'")
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('X-Frame-Options', 'DENY')
        self.send_header('Referrer-Policy', 'no-referrer')
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, format, *args):
        # Avoid logging private search terms in HTTP request URLs.
        pass


def run():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--port', type=int, default=8765)
    modes=parser.add_mutually_exclusive_group()
    modes.add_argument('--set-password',action='store_true',help='Set an optional local dashboard password interactively; restart the dashboard afterwards.')
    modes.add_argument('--remove-password',action='store_true',help='Remove local password protection; restart the dashboard afterwards.')
    args = parser.parse_args()
    if args.set_password or args.remove_password:
        try:
            if args.set_password:
                auth.set_password(); print('Password saved. Username: mail. Restart the dashboard.')
            else:
                auth.remove_password(); print('Password removed. Restart the dashboard.')
            return 0
        except (ValueError,OSError,EOFError,KeyboardInterrupt) as exc:
            print('Password configuration was not changed. '+(str(exc) if isinstance(exc,ValueError) else type(exc).__name__))
            return 1
    try:
        password_config=auth.load_password()
        tailscale_hostname,tailscale_login=tailscale_access.load_endpoint()
    except ValueError as exc:
        print(str(exc)); return 1
    if not 1024 <= args.port <= 65535:
        parser.error('port must be between 1024 and 65535')
    try:
        with ThreadingHTTPServer((HOST, args.port), Handler) as server:
            server.db_path = DB_PATH
            server.password_config=password_config
            server.tailscale_hostname=tailscale_hostname
            server.tailscale_login=tailscale_login
            if tailscale_hostname:
                print('Tailscale HTTPS: '+('https://'+tailscale_hostname+'/' if password_config or tailscale_login else 'blocked until authentication is configured'),flush=True)
            print('Password protection: '+('enabled (username: mail)' if password_config else ('disabled; Tailscale account authentication enabled' if tailscale_login else 'disabled; localhost only')),flush=True)
            print(f'AI Mail Dashboard v5.5: http://{HOST}:{args.port}/', flush=True)
            print('Local cache only. Ctrl+C to stop. Keep the mail monitor running separately.', flush=True)
            server.serve_forever()
    except KeyboardInterrupt:
        print('\nDashboard stopped.')
    except OSError:
        print('Could not bind the dashboard port. Try --port 8766.')
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(run())
