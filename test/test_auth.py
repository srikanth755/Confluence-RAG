"""Auth, authorization and error-handling tests. No database, AWS or Pinecone needed: the DB layer is faked.

Run:  conrag\\Scripts\\python.exe test/test_auth.py -v      (or: pytest test/test_auth.py)

Limits: the SQL itself (including the single-admin unique index and the ownership joins in memory.py)
is not exercised here; that needs a real Postgres. See docs/AUTH_ADMIN_AND_MEMBERS.md section 12.
"""
import hashlib
import os
import sys
import unittest
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.chdir(ROOT)

ADMIN_TOKEN, MEMBER_TOKEN, DISABLED_TOKEN, EXPIRED_TOKEN = 'rag_admin-t', 'rag_member-t', 'rag_disabled-t', 'rag_expired-t'
h = lambda t: hashlib.sha256(t.encode()).hexdigest()
os.environ.update(AUTH_ENABLED='true', APP_ENV='prod', ADMIN_TOKEN_HASH=h(ADMIN_TOKEN), AUTH_FAIL_LIMIT_PER_MINUTE='5')

import psycopg  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from app import auth, main  # noqa: E402
from app.memory import ConversationNotFound, MessageNotFound  # noqa: E402

NOW = datetime.now(timezone.utc)
ADMIN_ID, MEMBER_ID = uuid.uuid4(), uuid.uuid4()
USERS = {  # token hash -> row, mirroring rag.users
    h(ADMIN_TOKEN): dict(user_id=ADMIN_ID, external_id='admin', display_name='Admin', role='admin', is_active=True, exp=None),
    h(MEMBER_TOKEN): dict(user_id=MEMBER_ID, external_id='alice', display_name='Alice', role='member', is_active=True, exp=None),
    h(DISABLED_TOKEN): dict(user_id=uuid.uuid4(), external_id='bob', display_name='Bob', role='member', is_active=False, exp=None),
    h(EXPIRED_TOKEN): dict(user_id=uuid.uuid4(), external_id='eve', display_name='Eve', role='member', is_active=True,
                           exp=NOW - timedelta(days=1)),
}


class _Result:
    def __init__(self, row): self.row = row
    def fetchone(self): return self.row
    def fetchall(self): return [] if self.row is None else [self.row]


class FakeConn:
    def execute(self, sql, params=None):
        if 'WHERE token_hash=%s' in sql:  # emulates the lookup's "is_active AND not expired" conditions
            u = USERS.get(params[0])
            if u and u['is_active'] and (u['exp'] is None or u['exp'] > NOW):
                return _Result({**u, 'token_hash': params[0]})
            return _Result(None)
        return _Result(None)


@contextmanager
def fake_connection():
    yield FakeConn()


def bearer(token): return {'Authorization': f'Bearer {token}'}


class Base(unittest.TestCase):
    def setUp(self):
        auth.reset_rate_limit()
        auth._bootstrapped = True  # skip the admin upsert (needs a DB)
        self.stack = mock.patch.object(auth, 'get_connection', fake_connection)
        self.stack.start()
        self.addCleanup(self.stack.stop)
        self.client = TestClient(main.app, raise_server_exceptions=False)


class TokenTests(unittest.TestCase):
    def test_generate_and_hash(self):
        a, b = auth.generate_token(), auth.generate_token()
        self.assertNotEqual(a, b)
        self.assertTrue(a.startswith('rag_') and len(a) >= 40)
        self.assertEqual(len(auth.hash_token(a)), 64)
        self.assertNotEqual(auth.hash_token(a), auth.hash_token(b))
        self.assertNotIn(a, auth.hash_token(a))


class StartupConfigTests(unittest.TestCase):
    def check(self, **kw):
        cfg = SimpleNamespace(**{'auth_enabled': True, 'app_env': 'prod', 'admin_token_hash': h('x'), **kw})
        with mock.patch.object(auth, 'settings', lambda: cfg):
            auth.validate_startup_config()

    def test_ok(self): self.check()
    def test_dev_may_disable_auth(self): self.check(auth_enabled=False, app_env='dev')
    def test_prod_cannot_disable_auth(self):
        with self.assertRaises(RuntimeError): self.check(auth_enabled=False, app_env='prod')
    def test_missing_admin_hash(self):
        with self.assertRaises(RuntimeError): self.check(admin_token_hash='')
    def test_malformed_admin_hash(self):
        with self.assertRaises(RuntimeError): self.check(admin_token_hash='not-a-hash')


class AuthenticationTests(Base):
    def test_no_header(self): self.assertEqual(self.client.get('/api/me').status_code, 401)
    def test_wrong_scheme(self):
        self.assertEqual(self.client.get('/api/me', headers={'Authorization': 'Basic abc'}).status_code, 401)
    def test_empty_bearer(self):
        self.assertEqual(self.client.get('/api/me', headers={'Authorization': 'Bearer '}).status_code, 401)
    def test_unknown_token(self): self.assertEqual(self.client.get('/api/me', headers=bearer('nope')).status_code, 401)
    def test_disabled_user(self): self.assertEqual(self.client.get('/api/me', headers=bearer(DISABLED_TOKEN)).status_code, 401)
    def test_expired_token(self): self.assertEqual(self.client.get('/api/me', headers=bearer(EXPIRED_TOKEN)).status_code, 401)

    def test_valid_tokens(self):
        r = self.client.get('/api/me', headers=bearer(MEMBER_TOKEN)); self.assertEqual(r.status_code, 200)
        self.assertEqual((r.json()['role'], r.json()['subject']), ('member', 'alice'))
        r = self.client.get('/api/me', headers=bearer(ADMIN_TOKEN)); self.assertEqual(r.json()['role'], 'admin')

    def test_401_message_is_generic(self):
        for t in ('nope', DISABLED_TOKEN, EXPIRED_TOKEN):
            self.assertEqual(self.client.get('/api/me', headers=bearer(t)).json()['detail'],
                             'Authentication required or token invalid.')

    def test_rate_limit_after_failures(self):  # limit set to 5 above
        codes = [self.client.get('/api/me', headers=bearer('bad')).status_code for _ in range(7)]
        self.assertEqual(codes[:5], [401] * 5)
        self.assertEqual(codes[5], 429)
        self.assertEqual(self.client.get('/api/me', headers=bearer(MEMBER_TOKEN)).status_code, 429)

    def test_public_routes_need_no_token(self):
        self.assertEqual(self.client.get('/health/live').status_code, 200)

    def test_db_down_during_auth_is_503(self):
        @contextmanager
        def broken():
            raise psycopg.OperationalError('down'); yield
        with mock.patch.object(auth, 'get_connection', broken):
            self.assertEqual(self.client.get('/api/me', headers=bearer(MEMBER_TOKEN)).status_code, 503)


class AuthorizationTests(Base):
    ADMIN_ONLY = [('get', '/api/admin/metrics'), ('get', '/api/admin/users'),
                  ('post', '/api/admin/users'), ('post', f'/api/admin/users/{uuid.uuid4()}/rotate-token'),
                  ('delete', f'/api/admin/users/{uuid.uuid4()}'), ('post', '/api/documents/ingest'),
                  ('delete', '/api/documents/123'), ('get', '/api/pinecone/namespaces'),
                  ('get', '/api/pinecone/indexes'), ('get', '/api/pinecone/projects'),
                  ('post', '/api/pinecone/upsert'), ('post', '/api/pinecone/search')]

    def test_member_is_forbidden_on_admin_routes(self):
        for method, path in self.ADMIN_ONLY:
            r = getattr(self.client, method)(path, headers=bearer(MEMBER_TOKEN))
            self.assertEqual(r.status_code, 403, f'{method} {path}')

    def test_admin_routes_require_a_token(self):
        for method, path in self.ADMIN_ONLY:
            auth.reset_rate_limit()  # 12 unauthenticated calls would otherwise trip the 429 limiter
            self.assertEqual(getattr(self.client, method)(path).status_code, 401, f'{method} {path}')

    def test_admin_can_list_users(self):
        with mock.patch.object(auth, 'list_users', return_value=[{'external_id': 'alice'}]):
            r = self.client.get('/api/admin/users', headers=bearer(ADMIN_TOKEN))
        self.assertEqual(r.status_code, 200)
        self.assertNotIn('token_hash', r.text)

    def test_member_can_list_documents(self):
        class C:
            def execute(self, *a, **k): return _Result(None)
        @contextmanager
        def conn(): yield C()
        with mock.patch.object(main, 'get_connection', conn):
            self.assertEqual(self.client.get('/api/documents', headers=bearer(MEMBER_TOKEN)).status_code, 200)


class UserManagementTests(Base):
    BODY = {'external_id': 'carol', 'display_name': 'Carol'}

    def test_create_returns_token_once_and_no_store(self):
        row = {'user_id': str(uuid.uuid4()), 'external_id': 'carol', 'role': 'member'}
        with mock.patch.object(auth, 'create_member', return_value=(row, 'rag_secret')):
            r = self.client.post('/api/admin/users', json=self.BODY, headers=bearer(ADMIN_TOKEN))
        self.assertEqual(r.status_code, 201)
        self.assertEqual(r.json()['token'], 'rag_secret')
        self.assertEqual(r.headers['cache-control'], 'no-store')

    def test_duplicate_is_409(self):
        with mock.patch.object(auth, 'create_member', side_effect=auth.UserExists):
            self.assertEqual(self.client.post('/api/admin/users', json=self.BODY, headers=bearer(ADMIN_TOKEN)).status_code, 409)

    def test_role_cannot_be_chosen_by_caller(self):
        with mock.patch.object(auth, 'create_member', return_value=({}, 't')) as m:
            self.client.post('/api/admin/users', json={**self.BODY, 'role': 'admin'}, headers=bearer(ADMIN_TOKEN))
        self.assertNotIn('role', m.call_args.kwargs)
        self.assertNotIn('admin', m.call_args.args)

    def test_validation(self):
        for bad in ({'external_id': 'bad id!', 'display_name': 'x'}, {'external_id': 'ok', 'display_name': ''},
                    {**self.BODY, 'email': 'nope'}, {**self.BODY, 'expires_in_days': 0}):
            self.assertEqual(self.client.post('/api/admin/users', json=bad, headers=bearer(ADMIN_TOKEN)).status_code, 422)

    def test_admin_cannot_be_disabled_or_rotated(self):
        with mock.patch.object(auth, 'disable_user', side_effect=auth.ProtectedUser):
            self.assertEqual(self.client.delete(f'/api/admin/users/{ADMIN_ID}', headers=bearer(ADMIN_TOKEN)).status_code, 400)
        with mock.patch.object(auth, 'rotate_token', side_effect=auth.ProtectedUser):
            self.assertEqual(self.client.post(f'/api/admin/users/{ADMIN_ID}/rotate-token', headers=bearer(ADMIN_TOKEN)).status_code, 400)

    def test_unknown_user_is_404(self):
        with mock.patch.object(auth, 'disable_user', side_effect=auth.UserNotFound):
            self.assertEqual(self.client.delete(f'/api/admin/users/{uuid.uuid4()}', headers=bearer(ADMIN_TOKEN)).status_code, 404)


class ChatTests(Base):
    Q = {'question': 'What is a transformer?'}

    def post(self, **kw): return self.client.post('/api/chat', json=self.Q, headers=bearer(MEMBER_TOKEN), **kw)

    def patches(self, **over):
        base = dict(classify_input=lambda q: None, ensure_conversation=lambda *a: None, history=lambda *a: [],
                    chat=lambda *a, **k: {'answer': 'A [1]', 'sources': [], 'status': 'answered', 'trace': {}},
                    save_turn=lambda *a: (1, 2), save_trace=mock.Mock(return_value=uuid.uuid4()))
        base.update(over)
        stack = [mock.patch.object(main, k, v) for k, v in base.items()]
        for p in stack: p.start(); self.addCleanup(p.stop)
        return base

    def test_requires_auth(self):
        self.assertEqual(self.client.post('/api/chat', json=self.Q).status_code, 401)

    def test_success(self):
        self.patches()
        r = self.post(); self.assertEqual(r.status_code, 200)
        self.assertEqual({'answer', 'conversation_id', 'message_id', 'trace_id'} - set(r.json()), set())

    def test_validation(self):
        self.patches()
        for q in ('hi', 'x' * 2001): self.assertEqual(self.client.post('/api/chat', json={'question': q}, headers=bearer(MEMBER_TOKEN)).status_code, 422)
        self.assertEqual(self.client.post('/api/chat', json={**self.Q, 'conversation_id': 'nope'}, headers=bearer(MEMBER_TOKEN)).status_code, 422)

    def test_guardrail_block_is_400(self):
        self.patches(classify_input=lambda q: 'prompt_injection')
        self.assertEqual(self.post().status_code, 400)

    def test_foreign_conversation_is_404(self):
        def deny(*a): raise ConversationNotFound()
        self.patches(ensure_conversation=deny)
        self.assertEqual(self.post().status_code, 404)

    def test_llm_failure_is_502_and_traced(self):
        def boom(*a, **k): raise RuntimeError('bedrock exploded: secret-internal-detail')
        p = self.patches(chat=boom)
        r = self.post()
        self.assertEqual(r.status_code, 502)
        self.assertNotIn('secret-internal-detail', r.text)
        args, kw = p['save_trace'].call_args
        self.assertEqual(args[6], 'error'); self.assertIn('RuntimeError', kw['error'])

    def test_db_failure_is_503(self):
        def down(*a): raise psycopg.OperationalError('connection refused')
        self.patches(save_turn=down)
        r = self.post(); self.assertEqual(r.status_code, 503); self.assertNotIn('refused', r.text)

    def test_db_down_opening_conversation_is_503(self):
        def down(*a): raise psycopg.OperationalError('x')
        self.patches(ensure_conversation=down)
        self.assertEqual(self.post().status_code, 503)

    def test_guardrail_service_failure_is_not_a_raw_500(self):
        def boom(q): raise RuntimeError('bedrock down')
        self.patches(classify_input=boom)
        self.assertEqual(self.post().status_code, 502)

    def test_uses_callers_identity_not_a_default(self):
        seen = {}
        def capture(p, q, hist, input_checked=False): seen.update(p=p, input_checked=input_checked); return {'answer': 'ok', 'sources': [], 'status': 'answered', 'trace': {}}
        self.patches(chat=capture)
        self.post()
        self.assertEqual((seen['p'].subject, seen['p'].user_id, seen['p'].groups), ('alice', MEMBER_ID, ('workspace',)))
        self.assertTrue(seen['input_checked'])   # the API ran the guardrail, so the graph must not repeat it


class FeedbackAndMessagesTests(Base):
    FB = {'message_id': 5, 'rating': 1}

    def test_feedback_requires_auth(self):
        self.assertEqual(self.client.post('/api/feedback', json=self.FB).status_code, 401)

    def test_feedback_for_foreign_or_unknown_message_is_404(self):
        with mock.patch.object(main, 'check_feedback_target', side_effect=MessageNotFound):
            self.assertEqual(self.client.post('/api/feedback', json=self.FB, headers=bearer(MEMBER_TOKEN)).status_code, 404)

    def test_feedback_db_down_is_503(self):
        with mock.patch.object(main, 'check_feedback_target', side_effect=psycopg.OperationalError('x')):
            self.assertEqual(self.client.post('/api/feedback', json=self.FB, headers=bearer(MEMBER_TOKEN)).status_code, 503)

    def test_feedback_ok(self):
        class C:
            def execute(self, *a, **k): return _Result(None)
        @contextmanager
        def conn(): yield C()
        with mock.patch.object(main, 'check_feedback_target'), mock.patch.object(main, 'get_connection', conn):
            r = self.client.post('/api/feedback', json=self.FB, headers=bearer(MEMBER_TOKEN))
        self.assertEqual((r.status_code, r.json()), (200, {'saved': True}))

    def test_feedback_validation(self):
        for bad in ({**self.FB, 'rating': 2}, {**self.FB, 'reason': 'bogus'}, {**self.FB, 'comment': 'x' * 501}, {'rating': 1}):
            self.assertEqual(self.client.post('/api/feedback', json=bad, headers=bearer(MEMBER_TOKEN)).status_code, 422)

    def test_foreign_conversation_messages_is_404(self):
        with mock.patch.object(main, 'list_messages', side_effect=ConversationNotFound):
            self.assertEqual(self.client.get(f'/api/conversations/{uuid.uuid4()}/messages', headers=bearer(MEMBER_TOKEN)).status_code, 404)

    def test_admin_flag_is_passed_for_reads(self):
        with mock.patch.object(main, 'list_messages', return_value=[]) as m:
            self.client.get(f'/api/conversations/{uuid.uuid4()}/messages', headers=bearer(ADMIN_TOKEN))
            self.client.get(f'/api/conversations/{uuid.uuid4()}/messages', headers=bearer(MEMBER_TOKEN))
        self.assertEqual([c.kwargs['is_admin'] for c in m.call_args_list], [True, False])


if __name__ == '__main__':
    unittest.main()
