"""Move a single session task via a device archive or an SSH request/reply."""
from __future__ import annotations

import json
import os
import tempfile

from .client import Client
from .session_mail import (MAX_BODY, address, checked_id, checked_message, parse_manifest,
                           require_member, save_message, save_task)
from .util import file_lock, valid_device_id


def peer(spec, device, via):
    devices = {m.split('/')[0] for m in spec['members']}
    if spec['via'] != via or device not in devices or len(devices) != 2:
        raise ValueError('Wrong transport or endpoints for this task')
    return (devices - {device}).pop()


def packet(db, spec, device, via, *, sender=None, recipient=None):
    """An agent exports its own outbox. An SSH reply only returns mail for its caller."""
    target = peer(spec, device, via)
    if sender:
        require_member(spec, sender)
        rows = db.execute('SELECT * FROM mail WHERE task=? AND sender=? ORDER BY created,id',
                          (spec['id'], sender))
    else:
        require_member(spec, recipient)
        rows = db.execute('SELECT * FROM mail WHERE task=? AND recipient=? ORDER BY created,id',
                          (spec['id'], recipient))
    messages = [checked_message(spec, row) for row in rows
                if row['sender'].split('/')[0] == device and row['recipient'].split('/')[0] == target]
    return {'version': 2, 'task': spec, 'source': device, 'target': target, 'messages': messages}


def receive(db, task, device, via, data, *, who=None, writer=None, requester=None):
    spec = parse_manifest(data['task'])
    source = peer(spec, device, via)
    if spec['id'] != task or data['target'] != device or data['source'] != source:
        raise ValueError('Bundle belongs to a different task or device')
    if data['version'] not in (1, 2):
        raise ValueError('Unsupported session-mail version')
    if data['version'] == 2 and writer and data['writer'] != writer:
        raise ValueError('Archive writer does not match the requested device')
    if who:
        require_member(spec, who)
    if requester:
        require_member(spec, requester)
        if requester.split('/')[0] != source:
            raise ValueError('Wrong SSH request origin')
    save_task(db, spec)
    if writer:
        db.execute('INSERT OR IGNORE INTO writers VALUES (?,?)', (task, writer))
        known = db.execute('SELECT device FROM writers WHERE task=?', (task,)).fetchone()[0]
        if known != writer:
            raise ValueError('This task is already bound to another archive writer')
    added = 0
    for item in data['messages']:
        # Version 1 stored the task ID only in the enclosing bundle.
        if data['version'] == 2 and 'task' not in item:
            raise ValueError('Message has no task ID')
        if item.get('task', task) != task:
            raise ValueError('Unexpected message task ID')
        msg = checked_message(spec, item)
        if (msg['sender'].split('/')[0] != source or msg['recipient'].split('/')[0] != device
                or (requester and msg['sender'] != requester)):
            raise ValueError('Message address does not match the transfer route')
        if not who or msg['recipient'] == who:
            added += save_message(db, msg)
    if requester:
        return packet(db, spec, device, via, recipient=requester)
    return {'task': task, 'received': added}


def exchange(db, task, device, data):
    """SSH-side service. Bind the reply to the return address in this exact request."""
    if data['version'] != 2:
        raise ValueError('Use the same session-handoff version on both ends of the SSH connection')
    requester = address(data['requester'])
    return receive(db, task, device, 'ssh', data, requester=requester)


def bind_archive(db, device, state=None):
    if device == 'company-mac':
        raise ValueError('This mailbox accepts SSH tasks only')
    saved = db.execute('SELECT state,client_id,device,remote FROM archive WHERE id=1').fetchone()
    client = Client(state or (saved['state'] if saved else None))
    client.require_config()
    binding = (str(client.state), client.cfg['client_id'], client.device, client.cfg['remote'])
    if saved and tuple(saved) != binding:
        raise ValueError('This mailbox is already bound to another archive')
    if not client.cfg.get('push'):
        raise ValueError('Archive sync is disabled for this environment')
    if client.cfg.get('privacy') not in ('github', 'trusted'):
        raise ValueError('Unknown archive privacy setting')
    client.check_remote()
    if not saved:
        db.execute('INSERT INTO archive VALUES (1,?,?,?,?)', binding)
    return client


def _folder(client, writer, task):
    root = client.repo
    folder = root / 'devices' / valid_device_id(writer) / 'session-mail' / checked_id(task)
    if root.is_symlink() or folder.resolve() != folder:
        raise ValueError('Unexpected symbolic link in the archive path')
    return folder


def _read(path):
    if path.is_symlink() or not path.is_file():
        raise ValueError('Missing or unsafe archive record. Refresh the selected task directory.')
    if path.stat().st_size > MAX_BODY * 6 + 8192:
        raise ValueError('Archive record is too large')
    value = json.loads(path.read_text(encoding='utf-8'))
    if not isinstance(value, dict):
        raise ValueError('Malformed session-mail record')
    return value


def _write(path, record, tmp_dir):
    # A hard link publishes a complete file without replacing a concurrent writer's record.
    if not path.exists():
        tmp = tempfile.NamedTemporaryFile(dir=tmp_dir, delete=False)
        try:
            with tmp:
                tmp.write((json.dumps(record, ensure_ascii=False, sort_keys=True) + '\n').encode())
            os.link(tmp.name, path)
        except FileExistsError:
            pass
        finally:
            os.unlink(tmp.name)
    if _read(path) != record:
        raise ValueError('An immutable archive record has conflicting contents')


def vault_put(db, client, device, spec, who):
    data = packet(db, spec, device, 'git', sender=who)
    messages = data.pop('messages')
    data['writer'] = client.device
    with file_lock(client.runtime / 'write.lock', wait=True):
        folder = _folder(client, client.device, spec['id'])
        client.check_identity()
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        client.local.mkdir(parents=True, exist_ok=True)
        head = folder / 'task.json'
        if head.exists() and _read(head).get('version') == 1:
            # Keep a v1 writer's existing manifest and message files immutable.
            legacy = _read(head)
            if (parse_manifest(legacy['task']) != spec or legacy['source'] != device
                    or legacy['target'] != data['target']):
                raise ValueError('Conflicting legacy session-mail manifest')
            data = legacy
        _write(head, data, client.local)
        for msg in messages:
            path = folder / (msg['id'] + '.json')
            if data['version'] == 1 and path.exists() and 'task' not in _read(path):
                del msg['task']
            _write(path, msg, client.local)
    return {'task': spec['id'], 'writer': client.device, 'messages_staged_for_backup': len(messages)}


def vault_get(db, client, device, task, writer, who):
    if writer == client.device:
        raise ValueError('Choose the peer archive device ID')
    with file_lock(client.runtime / 'write.lock', wait=True):
        folder = _folder(client, writer, task)
        data = _read(folder / 'task.json')
        require_member(parse_manifest(data['task']), who)
        data['messages'] = []
        for path in sorted(folder.glob('*.json')):
            if path.name == 'task.json':
                continue
            msg = _read(path)
            if checked_id(path.stem) != msg['id']:
                raise ValueError('Archive filename does not match its message ID')
            data['messages'].append(msg)
        return receive(db, task, device, 'git', data, who=who, writer=writer)
