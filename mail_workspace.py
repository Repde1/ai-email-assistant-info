"""Static, server-rendered controls for the local mail workspace.

Only trusted path data is used for icons. Message text stays in escaped HTML.
"""
from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime
from email.utils import parseaddr
from html import escape
from urllib.parse import urlencode

ICONS = {
    'mail': 'M3 5h18v14H3z M3 6l9 7 9-7',
    'inbox': 'M3 12l3-8h12l3 8v7a1 1 0 0 1-1 1H4a1 1 0 0 1-1-1z M3 12h5l2 3h4l2-3h5',
    'briefing': 'M4 4h13v14a2 2 0 0 0 4 0V8h-4 M4 4v14a2 2 0 0 0 2 2h13 M8 8h5 M8 12h5 M8 16h3',
    'tasks': 'M20 12v7a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V6a2 2 0 0 1 2-2h10 M8 11l4 4 9-11',
    'clock': 'M21 12a9 9 0 1 1-18 0 9 9 0 1 1 18 0 M12 7v5l3 2',
    'shield': 'M12 3L4 6v5c0 5 3 8 8 10 5-2 8-5 8-10V6z M9 12l2 2 4-4',
    'spark': 'M10 3c0 6-2 9-8 10 6 1 8 3 8 9 1-6 3-8 9-9-6-1-8-4-9-10z M19 2v6 M16 5h6',
    'people': 'M15 20v-2a4 4 0 0 0-4-4H6a4 4 0 0 0-4 4v2 M12 7a3.5 3.5 0 1 1-7 0 3.5 3.5 0 1 1 7 0 M16 4a3.5 3.5 0 0 1 0 7 M18 14a4 4 0 0 1 4 4v2',
    'list': 'M8 6h13 M8 12h13 M8 18h13 M3 6h.5 M3 12h.5 M3 18h.5',
    'settings': 'M9 4l1-2h4l1 2 2 1 2-.3 2 3.5-1.5 1.7v4.2L21 16l-2 3.4-2-.4-2 1-1 2h-4l-1-2-2-1-2 .4L3 16l1.5-1.9V10L3 8.2l2-3.5 2 .3z M15.5 12a3.5 3.5 0 1 1-7 0 3.5 3.5 0 1 1 7 0',
    'pulse': 'M2 12h5l3-9 4 18 3-9h5',
    'refresh': 'M20 9a8 8 0 1 0-.5 7 M20 4v5h-5',
    'arrow': 'M6 18L18 6 M7 6h11v11',
    'back': 'M20 12H4 M11 5l-7 7 7 7',
    'up': 'M6 15l6-6 6 6',
    'down': 'M6 9l6 6 6-6',
    'search': 'M17 10a7 7 0 1 1-14 0 7 7 0 1 1 14 0 M15 15l6 6',
    'filter': 'M3 7h3m5 0h10 M3 17h10m5 0h3 M11 7a2.5 2.5 0 1 1-5 0 2.5 2.5 0 1 1 5 0 M18 17a2.5 2.5 0 1 1-5 0 2.5 2.5 0 1 1 5 0',
    'menu': 'M3 6h18 M3 12h18 M3 18h18',
    'close': 'M6 6l12 12 M6 18L18 6',
    'done': 'M4 12l5 5L20 6',
    'warn': 'M12 3L2 20h20z M12 9v4 M12 16v.5',
    'calendar': 'M4 5h16v16H4z M8 3v4 M16 3v4 M4 10h16',
    'thread': 'M4 4h16v13H9l-5 4z M8 9h8 M8 12h5',
    'clear': 'M21 12a9 9 0 1 1-18 0 9 9 0 1 1 18 0 M9 9l6 6 M15 9l-6 6',
}


def icon(name):
    return ('<svg aria-hidden="true" focusable="false" viewBox="0 0 24 24" '
            'fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" '
            f'stroke-linejoin="round"><path d="{ICONS[name]}"/></svg>')


def h(value):
    return escape(str(value if value is not None else ''), quote=True)


def scroll_key(prefix, *parts):
    raw = json.dumps(parts, ensure_ascii=True).encode('ascii')
    return prefix + '-' + hashlib.sha256(raw).hexdigest()[:24]


def key_for(row):
    return scroll_key('mail', row['account'], row['message_id'])


def mail_link(row, text):
    """Use a stable, account-scoped key even for a task outside the current list."""
    key = key_for(row)
    return f'<a class="open-message" href="/?scope=history&amp;message={key}#{key}">{h(text) or "(No subject)"}</a>'


def gmail_link(row):
    # Never construct links from the sender, text, or List-Unsubscribe header.
    mid = str(row['message_id'])
    if not re.fullmatch(r'[a-fA-F0-9]{10,32}', mid):
        return ''
    account = urlencode({'authuser': row['account']})
    return (f'<a class="gmail btn" href="https://mail.google.com/mail/?{h(account)}#all/{mid}" '
            f'target="_blank" rel="noopener noreferrer" title="Open original email in Gmail in a new tab">'
            f'Open in Gmail{icon("arrow")}</a>')


def sender_info(value):
    text = str(value or '')
    try:
        name, address = parseaddr(text)
    except (ValueError, IndexError, RecursionError):
        name, address = '', ''
    label = name.strip() or (address if '@' in address else text) or 'Unknown sender'
    words = label.split('@', 1)[0].split()
    initials = ''.join(part[0] for part in words[:2]).upper()[:2] or '?'
    color = hashlib.sha256((address or label).lower().encode()).digest()[0] % 6
    avatar = f'<span aria-hidden="true" class="avatar hue-{color}">{h(initials)}</span>'
    # Keep the complete From header when the parser cannot account for all
    # its text. For an ordinary display name, show the mailbox only once.
    detail = text if text != label else ''
    if name and address and text.endswith('<' + address + '>') and text.rsplit('<', 1)[0].strip().strip('"') == name:
        detail = address
    return h(label), avatar, h(detail)


def receipt_time(value, now):
    try:
        received = datetime.fromtimestamp(float(value))
    except (ValueError, TypeError, OverflowError, OSError):
        return 'No date'
    today = datetime.fromtimestamp(now).date()
    if received.date() == today:
        return received.strftime('%H:%M')
    if (today - received.date()).days == 1:
        return 'Yesterday'
    return received.strftime('%d %b' if received.year == today.year else '%d %b %Y')


def label_for(priority):
    return {'unknown': 'Review', 'all': 'All'}.get(priority, priority.title())


def mail_row(row, now):
    key = key_for(row)
    sender, avatar, _ = sender_info(row['sender'])
    priority = row['display_priority']
    conversation = row.get('conversation') or {}
    report = row.get('security') or {}
    labels = ''
    if report.get('level') in ('review', 'caution'):
        labels += f'<span class="risk" title="Security review recommended">{icon("shield")}<span class="sr-only">Security warning</span></span>'
    if row.get('reminder'):
        labels += f'<span title="Saved reminder">{icon("clock")}<span class="sr-only">Reminder</span></span>'
    if conversation.get('total', 0) > 1:
        labels += f'<span title="Conversation">{icon("thread")}{int(conversation["total"])}</span>'
    snippet = row['summary'] if priority != 'unknown' else 'Review the original message in Gmail.'
    return (f'<a href="#{key}" class="mail-row" data-message="{key}">{avatar}'
            f'<span class="row-text"><span class="row-head"><bdi>{sender}</bdi>'
            f'{labels}<time>{h(receipt_time(row["received_at"], now))}</time></span>'
            f'<bdi class="row-subject">{h(row["subject"]) or "(No subject)"}</bdi>'
            f'<span class="row-bottom"><span class="tag {priority}">{label_for(priority)}</span>'
            f'<bdi>{h(snippet) or "No summary"}</bdi></span></span></a>')


def sidebar(total, due, health, health_text, links_local=True):
    def nav(name, label, symbol, count=None):
        suffix = f'<span class="nav-count">{h(count)}</span>' if count else ''
        href = '#' + name if links_local or name != 'briefing' else '/#' + name
        return (f'<a class="nav-link" href="{href}" data-nav="{name}">{icon(symbol)}'
                f'<span>{h(label)}</span>{suffix}</a>')

    return f'''<aside id="sidebar" aria-label="Mail navigation">
    <div class="brand"><span class="brand-icon">{icon("mail")}</span>Mail Assistant
    <button type="button" id="close-menu" aria-label="Close navigation">{icon("close")}</button></div>
    <nav aria-label="Mail">
    {nav("inbox", "Inbox", "inbox", total)}
    {nav("briefing", "Daily briefing", "briefing")}
    {nav("deadlines", "Tasks", "tasks", due)}
    {nav("reminders", "Reminders", "clock")}
    {nav("security-review", "Security", "shield")}
    <div class="nav-group">Organize</div>
    {nav("learning", "Interests", "spark")}
    {nav("sender-intelligence", "Senders", "people")}
    {nav("subscription-manager", "Subscriptions", "list")}
    </nav>
    <nav aria-label="Preferences and service status" class="nav-foot">
    {nav("settings", "Settings", "settings")}
    <a class="nav-link health-link" href="#system" data-nav="system">
    {icon("pulse")}<span>System<span class="sync"><i class="dot {h(health)}"></i>{h(health_text)}</span></span></a>
    </nav></aside><button id="shade" type="button" aria-label="Dismiss menu" tabindex="-1"></button>'''


def toolbar(url, scope, search, priority, sort, filters, priorities, advanced, clear_url):
    chosen = sum(value != 'any' for value in filters.values()) + (priority != 'all') + (sort != 'priority')
    badge = f'<b>{chosen}</b>' if chosen else ''
    clear = f'<a class="clear-search" aria-label="Clear search" href="{h(url(q="",page=1))}">{icon("clear")}</a>' if search else '<kbd>/</kbd>'
    options = ''.join(f'<option value="{p}" {"selected" if p == priority else ""}>'
                      f'{"All priorities" if p == "all" else "Needs review" if p == "unknown" else p.title()}</option>'
                      for p in ('all', *priorities))
    order = ''.join(f'<option value="{p}" {"selected" if p == sort else ""}>{label}</option>'
                    for p, label in [('priority', 'Priority first'), ('newest', 'Newest received first')])
    return f'''<form id="toolbar" role="search" method="get" action="/">
       <input type="hidden" name="scope" value="{h(scope)}">
       <div class="search">
         <button type="submit" aria-label="Search emails">{icon("search")}</button>
         <input type="search" id="q" name="q" value="{h(search)}" maxlength="200" aria-label="Search emails"
          placeholder="Search mail" autocomplete="off" spellcheck="false">{clear}
       </div>
       <details id="filters" class="popover">
         <summary aria-label="Filters and sorting" title="Filters and sorting">{icon("filter")}<span>Filters</span>{badge}</summary>
         <div class="popup">
          <div class="sectionhead"><h3>Filter &amp; sort</h3>
          <button class="close-popup" type="button" aria-label="Close filters">{icon("close")}</button></div>
          <div class="field"><label for="priority">Priority</label><select id="priority" name="priority">{options}</select></div>
          <div class="field"><label for="sort">Sort by</label><select id="sort" name="sort">{order}</select></div>
          {advanced}
          <div class="filter-actions"><a class="btn" href="{h(clear_url)}">Clear all</a><button class="primary" type="submit">Apply filters</button></div>
         </div>
       </details></form>'''


def view(name, title, panel, tabs=(), group=None):
    links = ''
    if tabs:
        items = ''.join(f'<a href="#{key}"'+(' aria-current="page"' if key == name else '')+
                        f'>{h(label)}</a>' for key, label in tabs)
        links = f'<nav class="tabs" aria-label="{h(title)}">{items}</nav>'
    return (f'<section class="view tool-view" data-view="{name}" data-group="{group or name}" '
            f'aria-label="{h(title)}" tabindex="-1"><div class="tool-body">{links}{panel}</div></section>')


def list_header(url, scope, counts, priority, matched, warning, narrowed, clear_url):
    labels = {'recent': 'Last 24 hours', 'week': 'Last 7 days', 'history': 'All history'}
    notes = {'recent': 'Received in the last 24 hours. Snoozed and unknown-date messages are in All history.',
             'week': 'Received in the last seven days. Snoozed and unknown-date messages are in All history.',
             'history': 'All saved mail includes snoozed and unknown-date messages. Past priorities are not new alerts.'}
    options = ''.join(f'<a href="{h(url(scope=key,page=1))}"'+(' aria-current="page"' if key == scope else '')+
                      f'>{label}</a>' for key, label in labels.items())
    scope_menu = (f'<details class="popover" id="scope-nav"><summary>{labels[scope]}{icon("down")}</summary>'
                  f'<nav class="popup" aria-label="Email history range">{options}'
                  f'<p class="note" id="scope-note">{notes[scope]}</p></nav></details>')
    tabs = []
    for p in ('all', 'urgent', 'important', 'unknown'):
        if p == 'unknown' and not counts[p] and priority != p:
            continue
        count = sum(counts.values()) if p == 'all' else counts[p]
        tally = '' if warning or p == 'all' else f'<span class="count">{count}</span>'
        current = ' aria-current="page"' if p == priority else ''
        tabs.append(f'<a class="stat {p}" href="{h(url(priority=p,page=1))}"{current}>{label_for(p)}{tally}</a>')
    total = '—' if warning else matched
    chips = f'<div class="filter-bar"><span>{h(narrowed)}</span><a href="{h(clear_url)}">Clear{icon("close")}</a></div>' if narrowed else ''
    return (f'<div class="list-top"><h1>Inbox <span>{total}</span></h1>{scope_menu}</div>'
            f'<nav class="stats" id="mail-stats" aria-label="Filter matching emails by priority">{"".join(tabs)}</nav>{chips}')


def reader_bar():
    return f'''<div class="reader-bar">
        <a class="back-list btn" href="#inbox">{icon("back")}Inbox</a>
        <span id="position"></span>
        <button type="button" data-step="-1" aria-label="Previous message" title="Previous message (K)">{icon("up")}</button>
        <button type="button" data-step="1" aria-label="Next message" title="Next message (J)">{icon("down")}</button>
    </div>'''


def topbar(toolbar_html, refresh_url):
    return f'''<header class="top">
      <button type="button" aria-label="Open navigation" id="menu" aria-controls="sidebar" aria-expanded="false">{icon("menu")}</button>
      <h1 id="view-title" tabindex="-1"></h1>
      {toolbar_html}
      <div class="sync-tools">
        <span class="sr-only" role="status" id="live-status"></span>
        <button id="auto-toggle" type="button" aria-label="Auto-refresh" title="Pause auto-refresh" aria-pressed="true"><i class="dot"></i><span>Live</span></button>
        <a id="refresh-view" class="btn" href="{h(refresh_url)}" aria-label="Refresh" title="Refresh saved mail">{icon("refresh")}</a>
      </div></header>'''
