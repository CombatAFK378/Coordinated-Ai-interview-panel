from unittest.mock import Mock

import pytest

from shared import llm_router
from shared.config import Settings


@pytest.mark.parametrize('model_id,expected', [
    ('ollama:gpt-oss:120b', ('ollama', 'gpt-oss:120b')),
    ('ollama:minimax-m3', ('ollama', 'minimax-m3')),
    ('groq:openai/gpt-oss-120b', ('groq', 'openai/gpt-oss-120b')),
    ('nvidia/nemotron:free', ('openrouter', 'nvidia/nemotron:free')),
])
def test_provider_prefix(model_id, expected):
    assert llm_router._split(model_id) == expected


@pytest.mark.parametrize('provider,model,asked,sent', [
    ('ollama', 'gpt-oss:120b', 'low', 'low'),        # gpt-oss: effort just caps reasoning
    ('groq', 'openai/gpt-oss-120b', 'low', 'low'),
    ('ollama', 'minimax-m3', 'low', 'none'),         # thinking models: thinking off
    ('gemini', 'gemini-2.5-flash', 'low', 'none'),
    ('openrouter', 'google/gemma-4-31b-it:free', 'low', None),  # no knob: dropped
    ('ollama', 'minimax-m3', None, None),
])
def test_reasoning_effort_per_model(provider, model, asked, sent):
    assert llm_router._effort_for(provider, model, asked) == sent


@pytest.fixture(autouse=True)
def no_refused_keys():
    llm_router._refused.clear()
    yield
    llm_router._refused.clear()


def _response(status, content='ok'):
    resp = Mock(status_code=status)
    resp.json.return_value = {'choices': [{'message': {'content': content}}]}
    return resp


def test_fast_path_falls_back_from_ollama_to_groq_pool(monkeypatch):
    settings = Settings(_env_file=None, ollama_api_key='o-key', groq_api_keys='g1,g2')
    monkeypatch.setattr(llm_router, 'get_settings', lambda: settings)
    monkeypatch.setattr(llm_router.time, 'sleep', lambda s: None)
    calls = []

    def post(url, headers, json, timeout):
        calls.append((url, headers['Authorization'], json))
        return _response(429) if 'ollama.com' in url else _response(200, 'from groq')

    monkeypatch.setattr(llm_router.requests, 'post', post)
    assert llm_router.chat([{'role': 'user', 'content': 'hi'}], reasoning_effort='low') == 'from groq'
    ollama = [c for c in calls if 'ollama.com' in c[0]]
    assert len(ollama) == 3                                  # first try + 2 retries
    assert {c[1] for c in ollama} == {'Bearer o-key'}
    assert ollama[0][2]['model'] == 'gpt-oss:120b'
    assert 'groq.com' in calls[-1][0]


def test_explicit_fallbacks_and_no_wait_when_rotating_keys(monkeypatch):
    """Ask the Panel: Groq pool first, then Ollama. A rate-limited key rotates to
    the next key at once; only after every key is tried does it back off."""
    settings = Settings(_env_file=None, ollama_api_key='o-key', groq_api_keys='g1,g2,g3')
    monkeypatch.setattr(llm_router, 'get_settings', lambda: settings)
    sleeps = []
    monkeypatch.setattr(llm_router.time, 'sleep', sleeps.append)
    calls = []

    def post(url, headers, json, timeout):
        calls.append((url, headers['Authorization']))
        return _response(429) if 'groq.com' in url else _response(200, 'from ollama')

    monkeypatch.setattr(llm_router.requests, 'post', post)
    out = llm_router.chat([{'role': 'user', 'content': 'hi'}], model='groq:openai/gpt-oss-120b',
                          fallbacks=['ollama:gpt-oss:120b'], retries=2)
    assert out == 'from ollama'
    assert sorted(c[1] for c in calls[:3]) == ['Bearer g1', 'Bearer g2', 'Bearer g3']
    assert sleeps == [0.0, 0.0]            # fresh keys: no wait; out of retries: no wait


def test_ask_the_panel_uses_its_own_fast_lane(record, monkeypatch):
    from shared import ask_panel
    settings = Settings(_env_file=None)
    monkeypatch.setattr(ask_panel, 'get_settings', lambda: settings)
    seen = Mock(return_value='Grounded')
    monkeypatch.setattr(ask_panel.llm_router, 'chat', seen)
    ask_panel.answer(record, 'Liam, why that score?', 'addressed', 'coding')
    assert seen.call_args.kwargs['model'] == 'groq:openai/gpt-oss-120b'
    assert seen.call_args.kwargs['fallbacks'] == ['ollama:gpt-oss:120b', 'gemini:gemini-2.5-flash']


def _router(monkeypatch, refuse, **keys):
    """The router with fake providers; `refuse` maps a key to the status it gets."""
    settings = Settings(_env_file=None, **keys)
    monkeypatch.setattr(llm_router, 'get_settings', lambda: settings)
    used = []

    def post(url, headers, **kw):
        used.append(headers['Authorization'].removeprefix('Bearer '))
        return _response(refuse.get(used[-1], 200))
    monkeypatch.setattr(llm_router.requests, 'post', post)
    return used


def test_unpaid_provider_is_not_asked_on_every_call(monkeypatch):
    used = _router(monkeypatch, {'unpaid': 402}, ollama_api_key='unpaid', groq_api_key='g')
    for _ in range(3):
        assert llm_router.chat([], model='ollama:gpt-oss:120b', fallbacks=['groq:x']) == 'ok'
    assert used == ['unpaid', 'g', 'g', 'g']


def test_invalid_key_in_a_pool_moves_to_a_good_key(monkeypatch):
    used = _router(monkeypatch, {'bad': 401}, groq_api_keys='bad,good', gemini_api_key='gem')
    for _ in range(4):
        assert llm_router.chat([], model='groq:x', fallbacks=['gemini:y']) == 'ok'
    assert used.count('bad') == 1 and 'gem' not in used


def test_refused_key_is_tried_again_later(monkeypatch):
    refuse = {'o': 402}
    used = _router(monkeypatch, refuse, ollama_api_key='o', groq_api_key='g')
    llm_router.chat([], model='ollama:m', fallbacks=['groq:x'])
    refuse.clear()                                          # the account was topped up
    monkeypatch.setitem(llm_router._refused, 'o', 0.0)      # and the rest is over
    llm_router.chat([], model='ollama:m', fallbacks=['groq:x'])
    assert used == ['o', 'g', 'o']


def test_when_every_key_is_resting_it_asks_again(monkeypatch):
    refuse = {'o': 402}
    used = _router(monkeypatch, refuse, ollama_api_key='o')
    with pytest.raises(llm_router.LLMError):
        llm_router.chat([], model='ollama:m', fallbacks=[])
    refuse.clear()
    assert llm_router.chat([], model='ollama:m', fallbacks=[]) == 'ok' and used == ['o', 'o']


GPT = {'groq': 'groq:openai/gpt-oss-120b', 'ollama': 'ollama:gpt-oss:120b'}


@pytest.mark.parametrize('first,second,reasoning,then', [
    ('groq', 'ollama', 'groq:openai/gpt-oss-120b', 'ollama:minimax-m3'),
    ('ollama', 'groq', 'ollama:minimax-m3', 'groq:openai/gpt-oss-120b'),
])
def test_llm_primary_swaps_the_main_model_and_its_fallback(first, second, reasoning, then):
    s = Settings(_env_file=None, llm_primary=first)
    assert s.llm_fast_model == GPT[first]
    assert s.fallback_models == [GPT[second], 'gemini:gemini-2.5-flash']
    assert s.llm_reasoning_model == reasoning
    assert s.reasoning_fallbacks == [then, 'gemini:gemini-2.5-flash']
    assert s.llm_ask_model == GPT['groq']              # fastest for one-off answers


def test_a_model_set_by_hand_wins_over_llm_primary():
    s = Settings(_env_file=None, llm_primary='groq', llm_reasoning_model='gemini:g')
    assert s.llm_reasoning_model == 'gemini:g' and s.llm_fast_model == GPT['groq']


def test_scoring_skips_an_unpaid_provider_too(monkeypatch):
    from shared import scoring
    settings = dict(ollama_api_key='unpaid', groq_api_key='g')
    used = _router(monkeypatch, {'unpaid': 402}, **settings)
    monkeypatch.setattr(scoring, 'get_settings', lambda: Settings(_env_file=None, **settings))
    monkeypatch.setattr(llm_router, '_call', _json_call(llm_router._call))
    for _ in range(3):
        assert scoring.reason([]) == '{}'
    assert used == ['unpaid', 'g', 'g', 'g']


def _json_call(real):
    def call(*args, **kw):
        real(*args, **kw)
        return '{}'
    return call
