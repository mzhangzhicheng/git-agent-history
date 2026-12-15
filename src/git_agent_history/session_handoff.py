"""CLI for explicit, session-addressed handoffs."""
from __future__ import annotations

import argparse
from contextlib import closing
import json
import os
import sqlite3
import subprocess
import sys
import uuid

from . import session_mail as mail
from . import session_transport as transport
from .client import describe_error
from .util import valid_device_id


def parser():
    cli = argparse.ArgumentParser(prog='session-handoff', description=__doc__)
    cli.add_argument('--agent', choices=mail.AGENTS)
    cli.add_argument('--session', help='full session ID when no native ID is available')
    sub = cli.add_subparsers(dest='command', required=True)
    setup = sub.add_parser('setup', help='register a local mailbox alias')
    setup.add_argument('device')
    setup.add_argument('--history-state', help='bind to an existing git-agent-history state directory')
    sub.add_parser('address', help='print the address of this exact conversation')
    new = sub.add_parser('new', help='create a task with a fixed set of sessions')
    new.add_argument('--title', required=True)
    new.add_argument('--with', dest='peers', action='append', required=True, metavar='DEVICE/AGENT/SESSION')
    new.add_argument('--via', choices=('git', 'ssh'), help='transport for this task (default: git, company-mac: ssh)')

    def task_command(name, help_text):
        command = sub.add_parser(name, help=help_text)
        command.add_argument('task')
        return command

    send = task_command('send', 'save a note for one task member')
    send.add_argument('--to', required=True)
    send.add_argument('-m', '--message', help='defaults to standard input')
    task_command('inbox', 'read mail for this session and task').add_argument(
        '--all', action='store_true', help='also show acknowledged notes')
    task_command('ack', 'mark a received note as handled locally').add_argument('message_id')
    put = task_command('vault-put', 'stage this session’s outgoing notes for the next backup')
    get = task_command('vault-get', 'import this session’s notes from the local archive checkout')
    for item in (put, get):
        item.add_argument('--history-state', help='existing git-agent-history state directory')
    get.add_argument('--from-device', required=True, help='sender’s archive device ID')
    task_command('pack', 'build an SSH request for the current session').add_argument('--for-device', required=True)
    task_command('exchange', 'receive an SSH request and return notes addressed to its sender')
    task_command('merge', 'import an SSH reply for this session')
    return cli


def dispatch(db, args):
    cmd = args.command
    if cmd == 'setup':
        db.execute('INSERT OR IGNORE INTO machine VALUES (1,?)', (valid_device_id(args.device),))
    row = db.execute('SELECT device FROM machine WHERE id=1').fetchone()
    if not row:
        raise ValueError('Run session-handoff setup first')
    device = row['device']
    if cmd == 'setup':
        if device != args.device:
            raise ValueError('This mailbox is already registered to another device')
        result = {'device': device}
        if args.history_state:
            result['archive_device'] = transport.bind_archive(db, device, args.history_state).device
        return result

    if cmd == 'exchange':
        if mail.caller(device, args, required=False):
            raise ValueError('Run exchange in an SSH transport process, outside agent sessions')
        return transport.exchange(db, mail.checked_id(args.task), device, json.load(sys.stdin))
    who = mail.caller(device, args)
    if cmd == 'address':
        return who
    if cmd == 'new':
        spec = mail.manifest(uuid.uuid4().hex, args.title, [who] + args.peers, args.via)
        mail.save_task(db, spec)
        return spec['id']

    task = mail.checked_id(args.task)
    if cmd == 'merge':
        return transport.receive(db, task, device, 'ssh', json.load(sys.stdin), who=who)
    if cmd == 'vault-get':
        client = transport.bind_archive(db, device, args.history_state)
        return transport.vault_get(db, client, device, task, args.from_device, who)

    spec = mail.load_task(db, task)
    mail.require_member(spec, who)
    if cmd == 'send':
        body = args.message if args.message is not None else sys.stdin.read()
        return mail.send(db, spec, who, args.to, body)
    if cmd == 'inbox':
        return mail.inbox(db, spec, who, args.all)
    if cmd == 'ack':
        return mail.acknowledge(db, task, who, args.message_id)
    if cmd == 'pack':
        data = transport.packet(db, spec, device, 'ssh', sender=who)
        if data['target'] != args.for_device:
            raise ValueError('Wrong target device for this SSH task')
        data['requester'] = who
        return data
    if cmd == 'vault-put':
        client = transport.bind_archive(db, device, args.history_state)
        return transport.vault_put(db, client, device, spec, who)
    raise ValueError('Unknown command')


def main(argv=None):
    os.umask(0o077)
    cli = parser()
    args = cli.parse_args(argv)
    try:
        with closing(mail.open_mailbox(args.command == 'setup')) as db, db:
            result = dispatch(db, args)
    except (KeyError, TypeError, AttributeError, json.JSONDecodeError):
        cli.exit(1, 'session-handoff: malformed mailbox or transfer record\n')
    except (ValueError, OSError, sqlite3.Error, subprocess.SubprocessError) as exc:
        cli.exit(1, 'session-handoff: ' + describe_error(exc) + '\n')
    print(result if isinstance(result, str) else json.dumps(result, ensure_ascii=False))


if __name__ == '__main__':
    main()
