"""Offline tests for the agentic graph and tools (no Bedrock, Pinecone or Postgres needed).

Run:  python -m pytest test/test_agent_graph.py -q
"""
import os
import sys
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest

from app import agent_tools, graph
from app.agent_tools import ToolOutput

P = SimpleNamespace(tenant='default', groups=('workspace',), subject='u1', user_id='uid')


def hit(cid, doc='11111111-1111-1111-1111-111111111111', score=0.9, text='some text'):
    return {'id': cid, 'score': score, 'metadata': {'document_id': doc, 'title': 'T', 'heading_path': 'H', 'text': text}}


def tool_msg(name, args, uid='t1'):
    return {'role': 'assistant', 'content': [{'toolUse': {'toolUseId': uid, 'name': name, 'input': args}}]}


DONE = {'role': 'assistant', 'content': [{'text': 'DONE'}]}


@pytest.fixture(autouse=True)
def _stubs(monkeypatch):
    monkeypatch.setattr(graph, 'check_input', lambda q: q)
    monkeypatch.setattr(graph, 'check_output', lambda a: a)
    monkeypatch.setattr(graph, 'answer', lambda q, ev, hist: (f'answer from: {ev[:40]}', {'inputTokens': 1, 'outputTokens': 1}))
    monkeypatch.setattr(graph, 'plan_question', lambda q, h=None: {'intent': 'document_question', 'standalone_question': q,
                                                                    'sub_questions': [], 'usage': {}})
    monkeypatch.setattr(graph, 'grade_answer', lambda q, a, p: {'grounded': True, 'answers_question': True, 'issues': '', 'usage': {}})
    from app.config import settings
    settings.cache_clear()
    yield
    settings.cache_clear()


def script_agent(monkeypatch, turns):
    it = iter(turns)
    monkeypatch.setattr(graph, 'agent_step', lambda system, messages, tools: (next(it), 'x', {'inputTokens': 5, 'outputTokens': 2}))


def test_search_then_done_answers_with_sources(monkeypatch):
    script_agent(monkeypatch, [tool_msg('search_confluence', {'query': 'vpn'}), DONE])
    monkeypatch.setattr(graph, 'run_tool', lambda p, n, a, q='': ToolOutput(
        hits=[hit('c1'), hit('c2')], grade={'verdict': 'relevant', 'reason': 'ok', 'suggestion': ''},
        stats={'raw': [hit('c1'), hit('c2'), hit('c3', score=0.1)], 'candidate_ids': ['c1', 'c2'], 'embed_ms': 3}))
    r = graph.chat(P, 'how do I use the vpn?')
    assert r['status'] == 'answered'
    assert [s['index'] for s in r['sources']] == [1, 2]
    tr = r['trace']
    assert tr['agent_steps'] == 2 and tr['agent_tool_calls'] == 1 and tr['embed_ms'] == 3
    assert [x['chunk_id'] for x in tr['retrieved'] if x['used']] == ['c1', 'c2']
    assert tr['agent_log'][0]['grade'] == 'relevant' and 'sig' not in tr['agent_log'][0]


def test_no_tool_calls_means_no_evidence(monkeypatch):
    script_agent(monkeypatch, [DONE])
    r = graph.chat(P, 'hello')
    assert r['status'] == 'no_evidence' and r['sources'] == []


def test_step_cap_stops_loop(monkeypatch):
    monkeypatch.setenv('AGENT_MAX_STEPS', '2')
    from app.config import settings
    settings.cache_clear()
    n = {'i': 0}

    def forever(system, messages, tools):
        n['i'] += 1
        return tool_msg('search_confluence', {'query': f'q{n["i"]}'}, uid=f't{n["i"]}'), 'x', {}
    monkeypatch.setattr(graph, 'agent_step', forever)
    monkeypatch.setattr(graph, 'run_tool', lambda p, n_, a, q='': ToolOutput(hits=[hit(f'c{a["query"]}')], stats={}))
    r = graph.chat(P, 'q')
    assert n['i'] == 2 and r['trace']['agent_steps'] == 2 and r['status'] == 'answered'


def test_duplicate_call_is_rejected_not_executed(monkeypatch):
    calls = []
    script_agent(monkeypatch, [tool_msg('search_confluence', {'query': 'a'}, 't1'),
                               tool_msg('search_confluence', {'query': 'a'}, 't2'), DONE])
    monkeypatch.setattr(graph, 'run_tool', lambda p, n, a, q='': calls.append(a) or ToolOutput(hits=[hit('c1')], stats={}))
    graph.chat(P, 'q')
    assert len(calls) == 1


def test_passages_dedupe_and_cap(monkeypatch):
    monkeypatch.setenv('AGENT_MAX_PASSAGES', '2')
    from app.config import settings
    settings.cache_clear()
    script_agent(monkeypatch, [tool_msg('search_confluence', {'query': 'a'}, 't1'),
                               tool_msg('search_confluence', {'query': 'b'}, 't2'), DONE])
    monkeypatch.setattr(graph, 'run_tool', lambda p, n, a, q='': ToolOutput(
        hits=[hit('c1', score=0.5), hit('c2' if a['query'] == 'a' else 'c3', score=0.9)], stats={}))
    r = graph.chat(P, 'q')
    assert len(r['sources']) == 2  # c1 appeared twice but is one passage; capped to the best 2


def test_run_tool_strips_unknown_args_and_never_raises(monkeypatch):
    seen = {}
    monkeypatch.setitem(agent_tools._TOOLS, 'find_documents', lambda p, **kw: seen.update(kw) or ToolOutput(text='ok'))
    out = agent_tools.run_tool(P, 'find_documents', {'title_query': 'x', 'principal': 'evil', 'tenant': 'other'})
    assert seen == {'title_query': 'x'} and out.text == 'ok'
    assert agent_tools.run_tool(P, 'nope', {}).error
    monkeypatch.setitem(agent_tools._TOOLS, 'find_documents', lambda p, **kw: 1 / 0)
    assert agent_tools.run_tool(P, 'find_documents', {'title_query': 'x'}).error


def test_get_page_denies_without_acl(monkeypatch):
    class Conn:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def execute(self, sql, params=()):
            rows = {'rag.documents': {'title': 'T', 'url': 'u'},
                    'rag.chunks': [{'chunk_id': 'c0', 'heading_path': 'H', 'content': 'secret'}]}
            return SimpleNamespace(fetchone=lambda: rows['rag.documents'], fetchall=lambda: rows['rag.chunks'])
    monkeypatch.setattr(agent_tools, 'get_connection', lambda: Conn())
    monkeypatch.setattr(agent_tools, 'accessible_chunk_ids', lambda *a, **k: set())
    out = agent_tools.run_tool(P, 'get_page', {'document_id': '11111111-1111-1111-1111-111111111111'})
    assert out.error and 'secret' not in out.text
    monkeypatch.setattr(agent_tools, 'accessible_chunk_ids', lambda *a, **k: {'c0'})
    out = agent_tools.run_tool(P, 'get_page', {'document_id': '11111111-1111-1111-1111-111111111111'})
    assert not out.error and 'secret' in out.hits[0]['metadata']['text']
    assert agent_tools.run_tool(P, 'get_page', {'document_id': 'not-a-uuid'}).error


def test_grade_retrieval_fails_soft(monkeypatch):
    assert agent_tools.grade_retrieval('q', [])['verdict'] == 'irrelevant'
    monkeypatch.setattr(agent_tools, 'grade', lambda s, p: ('not json', {}))
    assert agent_tools.grade_retrieval('q', [hit('c1')])['verdict'] == 'unknown'
    monkeypatch.setattr(agent_tools, 'grade', lambda s, p: ('{"verdict":"Partial","reason":"r","suggestion":"s"}', {}))
    assert agent_tools.grade_retrieval('q', [hit('c1')])['verdict'] == 'partial'


# ----------------------------------------------------------------------------- planner routing
def test_chitchat_and_out_of_scope_skip_the_agent(monkeypatch):
    def boom(*a, **k): raise AssertionError('agent must not run')
    monkeypatch.setattr(graph, 'agent_step', boom)
    monkeypatch.setattr(graph, 'plan_question', lambda q, h=None: {'intent': 'chitchat', 'standalone_question': q, 'sub_questions': [], 'usage': {}})
    r = graph.chat(P, 'hi')
    assert r['answer'] == graph.CHITCHAT_REPLY and r['status'] == 'answered' and r['sources'] == []
    monkeypatch.setattr(graph, 'plan_question', lambda q, h=None: {'intent': 'out_of_scope', 'standalone_question': q, 'sub_questions': [], 'usage': {}})
    r = graph.chat(P, 'write me a poem')
    assert r['answer'] == graph.OUT_OF_SCOPE_REPLY and r['status'] == 'no_evidence'


def test_plan_goes_into_the_agent_prompt(monkeypatch):
    seen = {}
    monkeypatch.setattr(graph, 'plan_question', lambda q, h=None: {'intent': 'document_question', 'standalone_question': 'What is the VPN policy?',
                                                                    'sub_questions': ['VPN on Mac?', 'VPN on Windows?'], 'usage': {}})
    monkeypatch.setattr(graph, 'agent_step', lambda system, messages, tools: seen.update(m=messages, t=tools) or (DONE, 'x', {}))
    graph.chat(P, 'and that?')
    text = seen['m'][0]['content'][0]['text']
    assert 'STANDALONE QUESTION:\nWhat is the VPN policy?' in text and '- VPN on Mac?' in text


def test_plan_question_fails_open(monkeypatch):
    from app import agent_planner
    monkeypatch.setattr(agent_planner, 'grade', lambda *a, **k: ('garbage', {}))
    assert agent_planner.plan_question('q')['intent'] == 'document_question'
    monkeypatch.setattr(agent_planner, 'grade', lambda *a, **k: (
        '{"intent":"chitchat","standalone_question":"hello","sub_questions":["only one"]}', {}))
    p = agent_planner.plan_question('hello')
    assert p['intent'] == 'chitchat' and p['sub_questions'] == []   # a single sub-question is not a decomposition
    monkeypatch.setattr(agent_planner, 'grade', lambda *a, **k: ('{"intent":"weird"}', {}))
    assert agent_planner.plan_question('q')['intent'] == 'document_question'


# ----------------------------------------------------------------------------- ask_user
def test_ask_user_ends_with_clarification(monkeypatch):
    script_agent(monkeypatch, [tool_msg('ask_user', {'question': 'Which product?'})])
    r = graph.chat(P, 'how do I reset it?')
    assert r['status'] == 'needs_clarification' and r['answer'] == 'Which product?' and r['sources'] == []


def test_ask_user_and_web_search_hidden_unless_enabled(monkeypatch):
    from app.config import settings
    names = lambda: {s['toolSpec']['name'] for s in agent_tools.tool_specs()}
    assert 'ask_user' in names() and 'web_search' not in names()
    assert agent_tools.run_tool(P, 'web_search', {'query': 'x'}).error
    monkeypatch.setenv('HITL_ENABLED', 'false'); monkeypatch.setenv('WEB_SEARCH_ENABLED', 'true'); monkeypatch.setenv('TAVILY_API_KEY', 'k')
    settings.cache_clear()
    assert 'ask_user' not in names() and 'web_search' in names()
    assert agent_tools.run_tool(P, 'ask_user', {'question': 'x'}).error


# ----------------------------------------------------------------------------- answer grading and retry
def roles_alternate(messages):
    return all(a['role'] != b['role'] for a, b in zip(messages, messages[1:]))


def test_failed_answer_check_sends_agent_back_to_search(monkeypatch):
    grades = iter([{'grounded': False, 'answers_question': True, 'issues': 'claim 2 unsupported', 'usage': {}},
                   {'grounded': True, 'answers_question': True, 'issues': '', 'usage': {}}])
    monkeypatch.setattr(graph, 'grade_answer', lambda q, a, p: next(grades))
    calls = []
    turns = iter([tool_msg('search_confluence', {'query': 'a'}, 't1'), DONE, tool_msg('search_confluence', {'query': 'b'}, 't2'), DONE])
    monkeypatch.setattr(graph, 'agent_step', lambda system, messages, tools: calls.append([dict(m) for m in messages]) or (next(turns), 'x', {}))
    monkeypatch.setattr(graph, 'run_tool', lambda p, n, a, q='': ToolOutput(hits=[hit('c_' + a['query'])], stats={}))
    r = graph.chat(P, 'q')
    assert len(calls) == 4 and r['trace']['answer_attempts'] == 1 and len(r['sources']) == 2
    third = calls[2]
    assert third[-1]['role'] == 'user' and 'claim 2 unsupported' in third[-1]['content'][-1]['text']
    assert all(roles_alternate(c) for c in calls)
    assert 'not be fully supported' not in r['answer']


def test_retry_after_step_cap_keeps_roles_alternating(monkeypatch):
    monkeypatch.setenv('AGENT_MAX_STEPS', '1')
    from app.config import settings
    settings.cache_clear()
    grades = iter([{'grounded': True, 'answers_question': False, 'issues': 'missing', 'usage': {}},
                   {'grounded': True, 'answers_question': True, 'issues': '', 'usage': {}}])
    monkeypatch.setattr(graph, 'grade_answer', lambda q, a, p: next(grades))
    calls, n = [], {'i': 0}

    def step(system, messages, tools):
        n['i'] += 1
        calls.append([dict(m) for m in messages])
        return tool_msg('search_confluence', {'query': f'q{n["i"]}'}, f't{n["i"]}'), 'x', {}
    monkeypatch.setattr(graph, 'agent_step', step)
    monkeypatch.setattr(graph, 'run_tool', lambda p, n_, a, q='': ToolOutput(hits=[hit('c_' + a['query'])], stats={}))
    graph.chat(P, 'q')
    assert n['i'] == 2 and all(roles_alternate(c) for c in calls)
    assert any('text' in b for b in calls[1][-1]['content']) and any('toolResult' in b for b in calls[1][-1]['content'])


def test_unresolved_ungrounded_answer_gets_caveat(monkeypatch):
    monkeypatch.setattr(graph, 'grade_answer', lambda q, a, p: {'grounded': False, 'answers_question': True, 'issues': 'x', 'usage': {}})
    script_agent(monkeypatch, [tool_msg('search_confluence', {'query': 'a'}, 't1'), DONE,
                               tool_msg('search_confluence', {'query': 'b'}, 't2'), DONE])
    monkeypatch.setattr(graph, 'run_tool', lambda p, n, a, q='': ToolOutput(hits=[hit('c_' + a['query'])], stats={}))
    r = graph.chat(P, 'q')
    assert r['answer'].endswith(graph.CLARIFY_NOTE) and r['trace']['answer_attempts'] == 1


def test_grade_answer_fails_open(monkeypatch):
    from app import agent_planner
    monkeypatch.setattr(agent_planner, 'grade', lambda *a, **k: ('nope', {}))
    g = agent_planner.grade_answer('q', 'a', [hit('c1')])
    assert g['grounded'] and g['answers_question']
    assert agent_planner.grade_answer('q', 'a', [])['grounded']


# ----------------------------------------------------------------------------- remaining tools
class FakeConn:
    """Context-manager connection whose successive execute() calls return the queued row sets."""
    def __init__(self, *results): self.results = list(results)
    def __enter__(self): return self
    def __exit__(self, *a): return False
    def execute(self, sql, params=()):
        rows = self.results.pop(0)
        return SimpleNamespace(fetchone=lambda: rows[0] if rows else None, fetchall=lambda: rows)


def test_calculator_is_safe_and_exact():
    run = lambda e: agent_tools.run_tool(P, 'calculator', {'expression': e})
    assert run('(1250 * 12) / 100').text.endswith('= 150.0')
    assert run('2 ** 10 + abs(-5)').text.endswith('= 1029')
    assert run('1,000 * 3').text.endswith('= 3000')
    for bad in ('__import__("os").system("echo hi")', '9 ** 9 ** 9', '1/0', 'open("x")', 'a + 1', '[1,2]'):
        assert run(bad).error, bad


def test_keyword_search_filters_by_acl(monkeypatch):
    monkeypatch.setenv('RERANKER_ENABLED', 'false')
    from app.config import settings
    settings.cache_clear()
    rows = [{'chunk_id': f'1#000{i}', 'heading_path': 'H', 'content': f'error E{i}', 'document_id': 'd', 'title': 'T', 'url': None, 'score': 0.5 - i / 10}
            for i in range(3)]
    monkeypatch.setattr(agent_tools, 'get_connection', lambda: FakeConn(rows))
    monkeypatch.setattr(agent_tools, 'accessible_chunk_ids', lambda t, ids, g, o: {'1#0000', '1#0002'})
    monkeypatch.setattr(agent_tools, 'grade_retrieval', lambda q, h: {'verdict': 'relevant', 'reason': '', 'suggestion': ''})
    out = agent_tools.run_tool(P, 'keyword_search', {'query': 'E0'})
    assert [h['id'] for h in out.hits] == ['1#0000', '1#0002'] and out.grade['verdict'] == 'relevant'
    assert out.stats['candidate_ids'] == ['1#0000', '1#0002']


def test_get_neighbor_chunks_acl_and_result(monkeypatch):
    base = [{'document_id': 'dd', 'chunk_index': 5}]
    nbrs = [{'chunk_id': f'1#000{i}', 'heading_path': 'H', 'content': f'c{i}', 'title': 'T', 'url': None} for i in (4, 5, 6)]
    monkeypatch.setattr(agent_tools, 'get_connection', lambda: FakeConn(base, nbrs))
    monkeypatch.setattr(agent_tools, 'accessible_chunk_ids', lambda *a, **k: set())
    out = agent_tools.run_tool(P, 'get_neighbor_chunks', {'chunk_id': '1#0005'})
    assert out.error and not out.hits
    monkeypatch.setattr(agent_tools, 'get_connection', lambda: FakeConn(base, nbrs))
    monkeypatch.setattr(agent_tools, 'accessible_chunk_ids', lambda *a, **k: {'1#0005'})
    out = agent_tools.run_tool(P, 'get_neighbor_chunks', {'chunk_id': '1#0005', 'window': 1})
    assert [h['id'] for h in out.hits] == ['1#0004', '1#0005', '1#0006']


def test_find_documents_hides_inaccessible(monkeypatch):
    rows = [{'document_id': 'd1', 'title': 'Public', 'space_key': 'S', 'url': None, 'confluence_version': 1, 'source_updated_at': None, 'chunk_id': 'a#0'},
            {'document_id': 'd2', 'title': 'Secret', 'space_key': 'S', 'url': None, 'confluence_version': 1, 'source_updated_at': None, 'chunk_id': 'b#0'}]
    monkeypatch.setattr(agent_tools, 'get_connection', lambda: FakeConn(rows))
    monkeypatch.setattr(agent_tools, 'accessible_chunk_ids', lambda t, ids, g, o: {'a#0'})
    out = agent_tools.run_tool(P, 'find_documents', {'title_query': 'x'})
    assert 'Public' in out.text and 'Secret' not in out.text


def test_web_search_maps_results(monkeypatch):
    monkeypatch.setenv('WEB_SEARCH_ENABLED', 'true'); monkeypatch.setenv('TAVILY_API_KEY', 'k')
    from app.config import settings
    settings.cache_clear()
    resp = SimpleNamespace(raise_for_status=lambda: None, json=lambda: {'results': [{'title': 'X', 'url': 'https://x.test', 'content': 'body', 'score': 0.8}, {'title': 'bad'}]})
    sent = {}
    monkeypatch.setattr(agent_tools.httpx, 'post', lambda url, **kw: sent.update(kw) or resp)
    out = agent_tools.run_tool(P, 'web_search', {'query': 'public fact'})
    assert len(out.hits) == 1 and out.hits[0]['metadata']['title'].startswith('[web]') and sent['json']['query'] == 'public fact'


# ----------------------------------------------------------------------------- memory summary
def test_history_summarizes_older_turns(monkeypatch):
    from app import memory
    recent = [{'message_id': 10, 'role': 'user', 'content': 'q'}, {'message_id': 11, 'role': 'assistant', 'content': 'a'}]
    older = [{'role': 'user', 'content': 'old q'}]
    memory._summaries.clear()
    monkeypatch.setattr(memory, 'get_connection', lambda: FakeConn(recent, older))
    from app import agent_planner
    n = {'i': 0}
    monkeypatch.setattr(agent_planner, 'summarize_history', lambda msgs: n.update(i=n['i'] + 1) or 'we discussed VPN')
    h = memory.history('c1', 'u1')
    assert h[0] == {'role': 'summary', 'content': 'we discussed VPN'} and [m['role'] for m in h[1:]] == ['user', 'assistant']
    monkeypatch.setattr(memory, 'get_connection', lambda: FakeConn(recent, older))
    memory.history('c1', 'u1')
    assert n['i'] == 1   # cached while the window has not moved


# ----------------------------------------------------------------------------- duplicate guardrail
def test_input_checked_skips_the_graph_guard(monkeypatch):
    calls = []
    monkeypatch.setattr(graph, 'check_input', lambda q: calls.append(q) or q)
    script_agent(monkeypatch, [DONE, DONE])
    graph.chat(P, 'q', input_checked=True)
    assert calls == []                      # the API layer already ran the guardrail
    graph.chat(P, 'q')
    assert calls == ['q']                   # other callers (e.g. RAGAS eval) still get it


# ----------------------------------------------------------------------------- deadline
class Clock:
    """Fake time module for graph.py: monotonic() is advanced by the stubs, perf_counter stays real."""
    def __init__(self): self.now = 0.0
    def monotonic(self): return self.now
    def perf_counter(self):
        import time
        return time.perf_counter()


def test_deadline_before_tools_stops_with_no_evidence(monkeypatch):
    clock = Clock(); monkeypatch.setattr(graph, 'time', clock)

    def slow_agent(system, messages, tools):
        clock.now += 100                    # this turn took longer than AGENT_TIMEOUT_SECONDS (40)
        return tool_msg('search_confluence', {'query': 'a'}), 'x', {}
    ran = []
    monkeypatch.setattr(graph, 'agent_step', slow_agent)
    monkeypatch.setattr(graph, 'run_tool', lambda *a, **k: ran.append(1) or ToolOutput(hits=[hit('c1')], stats={}))
    r = graph.chat(P, 'q')
    assert ran == [] and r['status'] == 'no_evidence' and r['trace']['agent_timed_out'] is True


def test_deadline_after_tools_answers_and_skips_answer_check(monkeypatch):
    clock = Clock(); monkeypatch.setattr(graph, 'time', clock)
    script_agent(monkeypatch, [tool_msg('search_confluence', {'query': 'a'}), DONE])
    monkeypatch.setattr(graph, 'run_tool', lambda *a, **k: setattr(clock, 'now', 100) or ToolOutput(hits=[hit('c1')], stats={}))
    graded = []
    monkeypatch.setattr(graph, 'grade_answer', lambda *a: graded.append(1) or {'grounded': False, 'answers_question': False, 'issues': 'x', 'usage': {}})
    r = graph.chat(P, 'q')
    assert r['status'] == 'answered' and len(r['sources']) == 1
    assert graded == [] and r['trace']['agent_timed_out'] is True and r['trace']['agent_steps'] == 1
    assert 'answer_attempts' not in r['trace'] or r['trace']['answer_attempts'] == 0   # no retry round either


def test_timeout_zero_disables_the_deadline(monkeypatch):
    monkeypatch.setenv('AGENT_TIMEOUT_SECONDS', '0')
    from app.config import settings
    settings.cache_clear()
    clock = Clock(); monkeypatch.setattr(graph, 'time', clock)
    script_agent(monkeypatch, [tool_msg('search_confluence', {'query': 'a'}), DONE])
    monkeypatch.setattr(graph, 'run_tool', lambda *a, **k: setattr(clock, 'now', 10 ** 6) or ToolOutput(hits=[hit('c1')], stats={}))
    r = graph.chat(P, 'q')
    assert r['trace']['agent_timed_out'] is False and r['trace']['agent_steps'] == 2


# ----------------------------------------------------------------------------- Bedrock client config
def test_boto_client_gets_retries_and_timeouts(monkeypatch):
    from app import aws
    seen = {}
    monkeypatch.setattr(aws.boto3, 'client', lambda service, **kw: seen.update(service=service, **kw) or object())
    aws.client.cache_clear()
    aws.client('bedrock-runtime')
    aws.client.cache_clear()
    cfg = seen['config']
    assert cfg.retries == {'mode': 'adaptive', 'max_attempts': 5}
    assert cfg.connect_timeout == 5 and cfg.read_timeout == 60


# ----------------------------------------------------------------------------- tool failures are not "no evidence"
def failed_out(exc=None):
    return ToolOutput(text='Error: the tool failed. Try a different approach.', error=True, failed=True,
                      exc=exc or RuntimeError('pinecone down'))


def test_infrastructure_error_in_tool_is_flagged_but_bad_arguments_are_not(monkeypatch):
    # a plain ValueError from deeper code (e.g. configuration) is an outage, not a bad argument
    monkeypatch.setitem(agent_tools._TOOLS, 'find_documents', lambda p, **kw: (_ for _ in ()).throw(ValueError('Missing in .env: RDS_DB_NAME')))
    out = agent_tools.run_tool(P, 'find_documents', {'title_query': 'x'})
    assert out.failed and out.error and isinstance(out.exc, ValueError)
    assert 'RDS_DB_NAME' not in out.text                     # internals are not shown to the model
    for name, args in [('get_page', {'document_id': 'nope'}), ('calculator', {'expression': 'sqrt(-1)'}),
                       ('calculator', {'expression': '1/0'}), ('keyword_search', {'query': ''}),
                       ('get_neighbor_chunks', {'chunk_id': ''})]:
        out = agent_tools.run_tool(P, name, args)
        assert out.error and not out.failed and out.exc is None, (name, args)


def test_all_searches_failing_fails_the_question(monkeypatch):
    script_agent(monkeypatch, [tool_msg('search_confluence', {'query': 'a'}, 't1'),
                               tool_msg('keyword_search', {'query': 'b'}, 't2'), DONE])
    monkeypatch.setattr(graph, 'run_tool', lambda *a, **k: failed_out(RuntimeError('pinecone down')))
    with pytest.raises(RuntimeError, match='pinecone down'):
        graph.chat(P, 'q')


def test_database_error_keeps_its_type_so_the_api_can_answer_503(monkeypatch):
    import psycopg
    script_agent(monkeypatch, [tool_msg('find_documents', {'title_query': 'a'}), DONE])
    monkeypatch.setattr(graph, 'run_tool', lambda *a, **k: failed_out(psycopg.OperationalError('rds down')))
    with pytest.raises(psycopg.OperationalError):
        graph.chat(P, 'q')


def test_one_failed_tool_but_another_found_nothing_is_still_no_evidence(monkeypatch):
    script_agent(monkeypatch, [tool_msg('search_confluence', {'query': 'a'}, 't1'),
                               tool_msg('keyword_search', {'query': 'b'}, 't2'), DONE])
    monkeypatch.setattr(graph, 'run_tool', lambda p, n, a, q='': failed_out() if n == 'search_confluence' else ToolOutput(hits=[], stats={}))
    r = graph.chat(P, 'q')                                   # the keyword search really ran and found nothing
    assert r['status'] == 'no_evidence' and r['trace']['agent_tool_failures'] == 1


def test_partial_failure_with_evidence_still_answers(monkeypatch):
    script_agent(monkeypatch, [tool_msg('search_confluence', {'query': 'a'}, 't1'),
                               tool_msg('keyword_search', {'query': 'b'}, 't2'), DONE])
    monkeypatch.setattr(graph, 'run_tool', lambda p, n, a, q='': failed_out() if n == 'search_confluence' else ToolOutput(hits=[hit('c1')], stats={}))
    r = graph.chat(P, 'q')
    assert r['status'] == 'answered' and len(r['sources']) == 1
    assert r['trace']['agent_tool_failures'] == 1 and r['trace']['agent_log'][0]['failed'] is True


def test_calculator_success_does_not_hide_failed_search(monkeypatch):
    script_agent(monkeypatch, [tool_msg('search_confluence', {'query': 'a'}, 't1'), tool_msg('calculator', {'expression': '1+1'}, 't2'), DONE])
    monkeypatch.setattr(graph, 'run_tool', lambda p, n, a, q='': failed_out() if n == 'search_confluence' else ToolOutput(text='1+1 = 2', stats={}))
    with pytest.raises(RuntimeError):                        # calculator is not a retrieval tool
        graph.chat(P, 'q')


def test_bad_argument_errors_alone_are_still_no_evidence(monkeypatch):
    script_agent(monkeypatch, [tool_msg('get_page', {'document_id': 'x'}), DONE])
    monkeypatch.setattr(graph, 'run_tool', lambda *a, **k: ToolOutput(text='Error: No accessible page with that document_id.', error=True))
    assert graph.chat(P, 'q')['status'] == 'no_evidence'


def test_acl_fetch_outage_raises_instead_of_looking_like_not_found(monkeypatch):
    from app import vector
    class Boom:
        def fetch(self, **kw): raise RuntimeError('pinecone fetch failed')
    monkeypatch.setattr(vector, 'index', lambda: Boom())
    with pytest.raises(RuntimeError):                        # fails closed: no id is returned as accessible
        vector.accessible_chunk_ids('default', ['a#0001'], ('workspace',), 'u1')
    # and through a tool it is reported as an infrastructure failure, not "No accessible page"
    base = [{'document_id': 'dd', 'chunk_index': 5}]
    monkeypatch.setattr(agent_tools, 'get_connection', lambda: FakeConn(base))
    monkeypatch.setattr(agent_tools, 'accessible_chunk_ids', vector.accessible_chunk_ids)
    out = agent_tools.run_tool(P, 'get_neighbor_chunks', {'chunk_id': '1#0005'})
    assert out.failed and 'No accessible' not in out.text
