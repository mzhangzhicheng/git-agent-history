"""Exercise the real command dispatch, local Git worker and SSH wire format offline."""
import contextlib
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / 'src'))
from git_agent_history import cli, service, session_handoff  # noqa: E402
from git_agent_history.client import Client  # noqa: E402


class MailTests(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.root = Path(td.name)
        self.addCleanup(os.umask, os.umask(0o077))
        self.a, self.b, self.c, self.d = (str(uuid.uuid4()) for _ in range(4))
        self.work = 'company-mac/codex/' + self.a
        self.server = 'dsw/codex/' + self.b
        self.personal = 'personal-mac/claude-code/' + self.c
        self.second = 'personal-mac/codex/' + self.d
        for device in ('company-mac', 'dsw', 'personal-mac'):
            self.run_cli(device, 'setup', device)

    def run_cli(self, who, *args, packet=None, fail=False, extra=None):
        device, _, identity = who.partition('/')
        env = dict(SESSION_HANDOFF_HOME=str(self.root / device), SESSION_HANDOFF_AGENT='',
                   SESSION_HANDOFF_SESSION='', CODEX_THREAD_ID='', CODEX_SESSION_ID='',
                   CLAUDE_CODE_SESSION_ID='', GIT_AGENT_HISTORY_HOME=str(self.root / (device + '-state')))
        if identity:
            agent, sid = identity.split('/')
            key = {'codex': 'CODEX_THREAD_ID', 'claude-code': 'CLAUDE_CODE_SESSION_ID'}[agent]
            env[key] = sid
        env.update(extra or {})
        output = io.StringIO()
        stdin = io.StringIO(json.dumps(packet) if packet is not None else '')
        with mock.patch.dict(os.environ, env), mock.patch('sys.stdin', stdin), \
                contextlib.redirect_stdout(output), contextlib.redirect_stderr(io.StringIO()):
            if fail:
                with self.assertRaises(SystemExit) as error:
                    session_handoff.main(args)
                self.assertEqual(error.exception.code, 1)
                self.assertEqual(output.getvalue(), '')
                return
            session_handoff.main(args)
        text = output.getvalue().strip()
        return json.loads(text) if text.startswith('{') else text

    def archives(self):
        remote = self.root / 'archive.git'
        subprocess.run(['git', 'init', '-q', '--bare', str(remote)], check=True)
        subprocess.run(['git', '-C', str(remote), 'symbolic-ref', 'HEAD', 'refs/heads/main'], check=True)
        clients = []
        for name in ('dsw', 'personal-mac'):
            state = self.root / (name + '-state')
            cli.dispatch(cli.build_parser().parse_args(
                ['--state-dir', str(state), 'init', '--repo', str(remote), '--trust-remote',
                 '--device', 'archive-' + name, '--handoff-only']))
            client = Client(state)
            client.require_config()
            clients.append(client)
        return clients

    def test_native_identity_cannot_be_overridden_or_guessed(self):
        self.assertEqual(self.run_cli(self.personal, 'address'), self.personal)
        self.run_cli(self.personal, '--agent', 'codex', '--session', self.d, 'address', fail=True)
        self.run_cli(self.personal, 'address', extra={'SESSION_HANDOFF_AGENT': 'claude-code',
                                                       'SESSION_HANDOFF_SESSION': self.a}, fail=True)
        self.run_cli(self.personal, 'address', extra={'CODEX_THREAD_ID': self.b}, fail=True)
        self.run_cli('dsw', 'address', fail=True)
        self.run_cli('dsw', '--agent', 'claude-code', '--session', self.d, 'address', fail=True)
        self.run_cli('dsw', 'setup', 'personal-mac', fail=True)
        self.run_cli(self.work, 'new', '--title', 'invalid', '--with', self.personal, fail=True)
        self.run_cli(self.work, 'new', '--title', 'invalid', '--with', self.server, '--via', 'git', fail=True)
        self.assertEqual(self.run_cli('company-mac', '--agent', 'agy', '--session', 'run-02', 'address'),
                         'company-mac/agy/run-02')

    def test_ssh_filters_both_directions_and_replay_preserves_ack(self):
        other = 'company-mac/codex/' + self.c
        outsider = 'company-mac/codex/' + self.d
        task = self.run_cli(self.work, 'new', '--with', self.server, '--with', other, '--title', 'metrics')
        for agent in (self.work, other):
            self.run_cli(agent, 'send', task, '--to', self.server, '-m', agent)
        self.run_cli(self.work, 'send', task, '--to', outsider, '-m', 'wrong', fail=True)
        for agent in ('company-mac', outsider):
            self.run_cli(agent, 'pack', task, '--for-device', 'dsw', fail=True)
        request = self.run_cli(self.work, 'pack', task, '--for-device', 'dsw')
        self.assertEqual([m['sender'] for m in request['messages']], [self.work])
        self.run_cli('dsw/codex/' + self.d, 'exchange', task, packet=request, fail=True)
        self.run_cli('dsw', 'exchange', uuid.uuid4().hex, packet=request, fail=True)
        self.run_cli('dsw', 'exchange', task, packet=dict(request, requester=other), fail=True)
        self.run_cli('dsw', 'exchange', task, packet=request)
        self.run_cli('dsw/codex/' + self.d, 'inbox', task, fail=True)
        for agent in (self.work, other):
            self.run_cli(self.server, 'send', task, '--to', agent, '-m', 'reply')
        reply = self.run_cli('dsw', 'exchange', task, packet=request)
        self.assertEqual([m['recipient'] for m in reply['messages']], [self.work])
        self.assertEqual(self.run_cli(self.work, 'merge', task, packet=reply)['received'], 1)
        mid = reply['messages'][0]['id']
        self.run_cli(other, 'ack', task, mid, fail=True)
        self.run_cli(self.work, 'ack', task, mid)
        self.assertEqual(self.run_cli(self.work, 'merge', task, packet=reply)['received'], 0)
        self.assertEqual(self.run_cli(self.work, 'inbox', task)['messages'], [])
        self.assertEqual(len(self.run_cli(self.work, 'inbox', task, '--all')['messages']), 1)
        self.run_cli(self.work, 'vault-put', task, fail=True)

    def test_corrupt_packet_rolls_back_and_cannot_change_a_task(self):
        task = self.run_cli(self.work, 'new', '--with', self.server, '--title', 'trial')
        self.run_cli(self.work, 'send', task, '--to', self.server, '-m', 'ok')
        req = self.run_cli(self.work, 'pack', task, '--for-device', 'dsw')
        msg = req['messages'][0]
        for changed in (dict(msg, body='conflict'), dict(msg, task=uuid.uuid4().hex),
                        dict(msg, id='bad'), dict(msg, recipient=self.work)):
            self.run_cli('dsw', 'exchange', task, packet=dict(req, messages=[msg, changed]), fail=True)
            self.run_cli(self.server, 'inbox', task, fail=True)
        self.run_cli('dsw', 'exchange', task, packet=req)
        self.run_cli('dsw', 'exchange', task, packet=dict(req, task=dict(req['task'], title='changed')), fail=True)
        self.assertEqual(len(self.run_cli(self.server, 'inbox', task)['messages']), 1)

    def test_git_roundtrip_with_multiple_senders_receivers_and_redaction(self):
        server, personal = self.archives()
        secret = 'gh' + 'p_' + 'abcd' * 10
        task = self.run_cli(self.personal, 'new', '--title', 'Review ' + secret,
                            '--with', self.server, '--with', self.second)
        self.run_cli(self.personal, 'send', task, '--to', self.server, '-m', 'first ' + secret)
        self.run_cli(self.second, 'send', task, '--to', self.server, '-m', 'different session')
        self.run_cli(self.personal, 'vault-put', task)
        self.run_cli(self.personal, 'vault-put', task)
        self.assertEqual(service.once(personal)['agents'], {})
        folder = personal.device_dir / 'session-mail' / task
        files = sorted(folder.glob('*.json'))
        self.assertEqual(len(files), 2)
        data = ''.join(p.read_text(encoding='utf-8') for p in files)
        self.assertNotIn(secret, data)
        self.assertNotIn('different session', data)
        self.assertIn('REDACTED', data)
        self.assertFalse((personal.device_dir / 'prompts').exists())
        self.assertFalse((personal.device_dir / 'codex').exists())
        server.pull()
        get = ('vault-get', task, '--from-device', personal.device)
        self.run_cli('dsw/codex/' + self.a, *get, fail=True)
        self.assertEqual(self.run_cli(self.server, *get)['received'], 1)
        self.assertEqual(self.run_cli(self.server, *get)['received'], 0)
        self.run_cli(self.server, 'pack', task, '--for-device', 'personal-mac', fail=True)
        for addr in (self.personal, self.second):
            self.run_cli(self.server, 'send', task, '--to', addr, '-m', 'review for ' + addr)
        self.run_cli(self.server, 'vault-put', task)
        service.once(server)
        personal.pull()
        for addr in (self.personal, self.second):
            self.assertEqual(self.run_cli(addr, 'vault-get', task, '--from-device', server.device)['received'], 1)
            self.assertEqual([m['body'] for m in self.run_cli(addr, 'inbox', task)['messages']],
                             ['review for ' + addr])
        other = self.run_cli(self.server, 'new', '--title', 'same pair', '--with', self.personal)
        self.assertEqual(self.run_cli(self.server, 'inbox', other)['messages'], [])

    def test_archive_guards_and_device_binding(self):
        server, personal = self.archives()
        task = self.run_cli(self.server, 'new', '--title', 'inspect', '--with', self.personal)
        self.run_cli('dsw', 'setup', 'dsw', '--history-state', str(server.state))
        self.run_cli(self.server, 'vault-put', task, '--history-state', str(personal.state), fail=True)
        self.run_cli(self.personal, 'vault-get', task, '--from-device', '../bad', fail=True)
        server.git('config', 'remote.origin.pushurl', str(self.root / 'unrelated.git'))
        self.run_cli(self.server, 'vault-put', task, fail=True)
        with self.assertRaises(ValueError):
            server.verify_private()
        server.git('config', '--unset', 'remote.origin.pushurl')
        self.run_cli(self.server, 'vault-put', task)
        with self.assertRaises(ValueError):
            Client(self.root / 'mixed').init(str(self.root / 'archive.git'), trust_remote=True,
                                             agents=['codex'], handoff_only=True)
        existing = Client(self.root / 'existing')
        existing.init(str(self.root / 'archive.git'), trust_remote=True, agents=['codex'],
                      homes={'codex': str(self.root / 'synthetic-home')})
        with self.assertRaises(ValueError):
            existing.init(handoff_only=True)

    def test_legacy_mailbox_and_archive_import(self):
        server, personal = self.archives()
        task = uuid.uuid4().hex
        spec = dict(id=task, title='legacy', members=[self.personal, self.server])
        folder = personal.repo / 'devices' / server.device / 'session-mail' / task
        folder.mkdir(parents=True)
        (folder / 'task.json').write_text(json.dumps(dict(version=1, source='dsw',
                                                         target='personal-mac', task=spec)))
        mid = uuid.uuid4().hex
        (folder / (mid + '.json')).write_text(json.dumps(dict(id=mid, created='2026-01-01T00:00:00+00:00',
                                                              sender=self.server, recipient=self.personal, body='v1')))
        with contextlib.closing(sqlite3.connect(self.root / 'personal-mac' / 'mail.sqlite3')) as db, db:
            db.execute('DROP TABLE archive')
            db.execute('DROP TABLE writers')
            db.execute('INSERT INTO tasks VALUES (?,?)', (task, json.dumps(spec)))
        self.run_cli(self.personal, 'vault-get', task, '--from-device', server.device)
        self.assertEqual(self.run_cli(self.personal, 'inbox', task)['messages'][0]['body'], 'v1')


if __name__ == '__main__':
    unittest.main()
