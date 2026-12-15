"""Address a task to specific agent sessions and store their notes locally."""
from __future__ import annotations

import datetime as dt
import json
import os
from pathlib import Path
import re
import sqlite3
import uuid

from . import secrets
from .util import valid_device_id

AGENTS = ('codex', 'claude-code', 'agy', 'deepseek-harness')
# Retain the restrictions of the original three mailbox profiles.
PROFILES = {'company-mac': ('codex', 'agy'), 'dsw': ('codex',),
            'personal-mac': ('codex', 'agy', 'claude-code')}
MAX_BODY = 256 * 1024
SCHEMA = """
CREATE TABLE IF NOT EXISTS machine (id INTEGER PRIMARY KEY CHECK(id=1), device TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS tasks (id TEXT PRIMARY KEY, manifest TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS mail (
    task TEXT NOT NULL REFERENCES tasks(id), id TEXT NOT NULL, sender TEXT NOT NULL,
    recipient TEXT NOT NULL, created TEXT NOT NULL, body TEXT NOT NULL,
    seen INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(task, id)
);
CREATE TABLE IF NOT EXISTS archive (
    id INTEGER PRIMARY KEY CHECK(id=1), state TEXT NOT NULL, client_id TEXT NOT NULL,
    device TEXT NOT NULL, remote TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS writers (
    task TEXT PRIMARY KEY REFERENCES tasks(id), device TEXT NOT NULL
);
"""


def mailbox_path():
    root = os.environ.get('SESSION_HANDOFF_HOME') or Path.home() / '.local/share/session-handoff'
    return Path(root).expanduser().resolve() / 'mail.sqlite3'


def open_mailbox(setup=False):
    path = mailbox_path()
    if setup:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    elif not path.is_file():
        raise ValueError('Run session-handoff setup on this device first')
    db = sqlite3.connect(path, timeout=30)
    db.row_factory = sqlite3.Row
    db.execute('PRAGMA foreign_keys=ON')
    try:
        db.executescript(SCHEMA)
    except sqlite3.Error:
        db.close()
        raise
    return db


def checked_id(value):
    if not isinstance(value, str) or not re.fullmatch(r'[0-9a-f]{32}', value):
        raise ValueError('Expected a full 32-character task or message ID')
    return value


def address(value):
    parts = value.split('/') if isinstance(value, str) else []
    if len(parts) != 3:
        raise ValueError('Use a full device/agent/session address')
    device, agent, session = parts
    valid_device_id(device)
    if agent not in PROFILES.get(device, AGENTS):
        raise ValueError('Unsupported agent on this device')
    if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,127}', session) or secrets.find(session.encode()):
        raise ValueError('Invalid session ID')
    if agent in ('codex', 'claude-code'):
        session = session.lower()
        if str(uuid.UUID(session)) != session:
            raise ValueError('Use the complete native session UUID')
    return '/'.join((device, agent, session))


def caller(device, args, *, required=True):
    """A manual binding can fill in a missing native ID but cannot override one."""
    identities = set()
    for key, agent in (('CODEX_THREAD_ID', 'codex'), ('CODEX_SESSION_ID', 'codex'),
                       ('CLAUDE_CODE_SESSION_ID', 'claude-code')):
        if os.getenv(key):
            identities.add(address(f'{device}/{agent}/{os.environ[key]}'))
    for agent, sid in ((os.getenv('SESSION_HANDOFF_AGENT'), os.getenv('SESSION_HANDOFF_SESSION')),
                       (args.agent, args.session)):
        if agent and sid:
            identities.add(address(f'{device}/{agent}/{sid}'))
        elif agent or sid:
            raise ValueError('Supply both agent and session ID')
    if not identities:
        if not required:
            return None
        raise ValueError('No native session ID. Supply --agent and --session for this conversation.')
    if len(identities) != 1:
        raise ValueError('Conflicting session identities. Run inside the intended conversation.')
    return identities.pop()


def clean_text(value, limit):
    if not isinstance(value, str) or not value.strip() or len(value.encode()) > limit:
        raise ValueError(f'Expected nonempty text of at most {limit} bytes')
    return secrets.redact(value.encode())[0].decode()


def manifest(task_id, title, members, via=None):
    checked_id(task_id)
    if not isinstance(members, list):
        raise ValueError('Invalid task members')
    members = sorted({address(v) for v in members})
    devices = {v.split('/')[0] for v in members}
    if len(members) < 2 or len(devices) > 2:
        raise ValueError('Choose at least two sessions on one or two devices')
    if len(members) > 64:
        raise ValueError('A task can include at most 64 sessions')
    if 'company-mac' in devices and 'personal-mac' in devices:
        raise ValueError('Create separate SSH and archive tasks')
    if via is None:  # Original manifests inferred the transport from their endpoints.
        via = 'ssh' if 'company-mac' in devices else 'git'
    if via not in ('ssh', 'git') or ('company-mac' in devices and via != 'ssh'):
        raise ValueError('Invalid transport for this task')
    return {'id': task_id, 'title': clean_text(title, 1024).strip(), 'members': members, 'via': via}


def parse_manifest(value):
    return manifest(value['id'], value['title'], value['members'], value.get('via'))


def load_task(db, task):
    row = db.execute('SELECT manifest FROM tasks WHERE id=?', (checked_id(task),)).fetchone()
    if not row:
        raise ValueError('Unknown task on this device')
    spec = parse_manifest(json.loads(row[0]))
    if spec['id'] != task:
        raise ValueError('Stored task ID does not match')
    return spec


def save_task(db, spec):
    db.execute('INSERT OR IGNORE INTO tasks VALUES (?, ?)', (spec['id'], json.dumps(spec, ensure_ascii=False)))
    if load_task(db, spec['id']) != spec:
        raise ValueError('This task ID already has a different title, route or member list')


def require_member(spec, who):
    if who not in spec['members']:
        raise ValueError('This session is not a member of the requested task')


def checked_message(spec, msg):
    mid = checked_id(msg['id'])
    sender, recipient = address(msg['sender']), address(msg['recipient'])
    require_member(spec, sender)
    require_member(spec, recipient)
    created = msg['created']
    if not isinstance(created, str) or not dt.datetime.fromisoformat(created).tzinfo:
        raise ValueError('Expected a timezone-aware timestamp')
    return {'task': spec['id'], 'id': mid, 'sender': sender, 'recipient': recipient,
            'created': created, 'body': clean_text(msg['body'], MAX_BODY)}


def save_message(db, msg):
    cur = db.execute("""INSERT OR IGNORE INTO mail(task,id,sender,recipient,created,body)
                        VALUES(:task,:id,:sender,:recipient,:created,:body)""", msg)
    if not cur.rowcount:
        old = db.execute("""SELECT task,id,sender,recipient,created,body FROM mail
                            WHERE task=:task AND id=:id""", msg).fetchone()
        previous = dict(old)
        previous['body'] = clean_text(previous['body'], MAX_BODY)
        if previous != msg:
            raise ValueError('Conflicting contents for an existing message')
    return cur.rowcount


def send(db, spec, who, recipient, body):
    msg = checked_message(spec, {'id': uuid.uuid4().hex, 'sender': who, 'recipient': recipient,
                                 'created': dt.datetime.now(dt.timezone.utc).isoformat(), 'body': body})
    save_message(db, msg)
    return {'task': spec['id'], 'message': msg['id'], 'to': msg['recipient'], 'redacted': body != msg['body']}


def acknowledge(db, task, who, mid):
    cur = db.execute('UPDATE mail SET seen=1 WHERE task=? AND id=? AND recipient=?',
                     (task, checked_id(mid), who))
    if not cur.rowcount:
        raise ValueError('No such message addressed to this session')
    return {'acknowledged': mid}


def inbox(db, spec, who, include_seen):
    rows = db.execute("""SELECT id,sender,created,body,seen FROM mail
                         WHERE task=? AND recipient=? AND (seen=0 OR ?) ORDER BY created,id""",
                      (spec['id'], who, include_seen))
    return {'task': spec['id'], 'title': spec['title'], 'messages': [dict(row) for row in rows]}
