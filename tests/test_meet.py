import json
import threading
import time
from unittest.mock import Mock

import pytest
import requests
from fastapi.testclient import TestClient

import main
import meet
from phone_line import _recall_bot
from shared.models import Dossier

LINK = 'https://meet.google.com/abc-defg-hij'


class FakeRecall:
    """Stands in for Recall's API: records calls, and reports the statuses it's given."""
    def __init__(self):
        self.calls, self.changes, self.fail = [], [], None

    def __call__(self, method, url, json=None, **kw):
        path = url.split('/api/v1/bot/')[1]
        self.calls.append((method, path, json))
        r = Mock(status_code=self.fail or 200, content=b'{}', text='')
        r.json.return_value = ({'id': 'bot-1'} if method == 'POST' and not path
                               else {'status_changes': [{'code': c, 'sub_code': s} for c, s in self.changes]})
        r.raise_for_status.side_effect = requests.HTTPError(response=r)
        return r

    def paths(self):
        return [p for _, p, _ in self.calls]


@pytest.fixture
def recall(monkeypatch):
    fake = FakeRecall()
    monkeypatch.setattr(meet.requests, 'request', fake)
    monkeypatch.setattr(meet, 'POLL_SECS', 0.01)
    return fake


@pytest.fixture
def client(settings, recall, monkeypatch, tmp_path):
    main._teardown()
    settings = settings.model_copy(update={'recall_api_key': 'rk', 'data_dir': str(tmp_path)})
    monkeypatch.setattr(main, 'get_settings', lambda: settings)
    monkeypatch.setattr(main, 'meeting_identity', lambda *a: 'recall-user')
    monkeypatch.setattr(main, '_begin_session_logs', Mock())
    monkeypatch.setattr(main.dossier_mod, 'build_dossier', lambda jd, resume: Dossier(
        candidate_name='Asha', role='AI Engineer', panel=['hiring_manager', 'technical', 'coding']))
    main._report = main._panel_record = None
    with TestClient(main.app) as c:
        monkeypatch.setattr(main, '_phone_line', Mock())
        yield c
    main._report = main._panel_record = None


def wait_for(check, timeout=3):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if check():
            return True
        time.sleep(0.01)
    return False


def start(client, **extra):
    return client.post('/session/meet', json={'jd': 'jd', 'meeting_url': LINK, **extra})


def let_in(client, monkeypatch, auto_start=False):
    """Send the panel and connect its voice, as when someone clicks Admit."""
    session = Mock()
    session.speak.return_value = Mock(interrupted=False, text='')
    make = Mock(return_value=session)
    monkeypatch.setattr(main, 'LiveKitSession', make)
    assert start(client, auto_start=auto_start).status_code == 200
    done = main._on_meeting('recall-room', 'bot-1', 'job-token')
    return session, make, done


@pytest.mark.parametrize('text,link', [
    (LINK, LINK), ('meet.google.com/abc-defg-hij?authuser=0', LINK),
    ('Join: https://meet.google.com/ABC-defg-hij please', LINK),
    ('https://zoom.us/j/123', None), ('https://meet.google.com/new', None), ('', None),
])
def test_normalize_link(text, link):
    assert meet.normalize_link(text) == link


@pytest.mark.parametrize('metadata,bot', [
    (json.dumps({'recall': {'bot_id': 'b1'}}), 'b1'), ('', None), (None, None),
    ('not json', None), (json.dumps({'other': 1}), None), ('[]', None),
])
def test_worker_tells_meetings_from_phone_calls(metadata, bot):
    assert _recall_bot(metadata) == bot


def test_tile_shows_the_whole_panel():
    small = meet.render_tile(('orchestrator', 'hiring_manager'), 'hiring_manager', 'Maya is speaking')
    full = meet.render_tile(('orchestrator', *main.prompts.PANEL_IDS), None, 'Listening')
    assert small[:2] == full[:2] == b'\xff\xd8'            # both JPEGs
    assert max(len(small), len(full)) < 1_300_000          # Recall's limit


def test_bot_keeps_no_recording_and_uses_our_agent(client, recall):
    body = start(client).json()
    assert body['status'] == 'joining' and body['panel'] == ['hiring_manager', 'technical', 'coding']
    sent = recall.calls[0][2]
    assert sent['meeting_url'] == LINK and sent['recording_config'] == {'retention': None}
    assert sent['output_media']['audio']['kind'] == 'livekit'


def test_bad_link_or_missing_key_is_actionable(client, settings, recall, monkeypatch):
    assert client.post('/session/meet', json={'meeting_url': 'https://zoom.us/j/1'}).status_code == 400
    monkeypatch.setattr(main, 'get_settings', lambda: settings)     # no Recall key
    r = start(client)
    assert r.status_code == 503 and 'RECALL_API_KEY' in r.json()['detail']
    assert recall.calls == []


def test_recall_refusing_the_bot_is_explained(client, recall):
    recall.fail = 401
    r = start(client)
    assert r.status_code == 502 and 'RECALL_API_KEY' in r.json()['detail']
    assert main._meet is None


def test_nothing_is_heard_until_the_recruiter_starts(client, monkeypatch):
    session, make, done = let_in(client, monkeypatch)
    assert make.call_args.kwargs['token'] == 'job-token'    # Recall only hears this agent
    assert done is not None and client.get('/session/meet').json()['status'] == 'ready'
    pipeline = main._pipeline
    assert pipeline.voice_only and not pipeline._thread.is_alive() and not pipeline._opened

    assert client.post('/session/meet/begin').json()['status'] == 'live'
    session.clear_user_turn.assert_called_once()            # small talk before the start is dropped
    assert session.on_text == pipeline.submit_text and pipeline._opened
    assert client.post('/session/meet/begin').status_code == 409


def test_begin_needs_the_panel_in_the_meeting(client):
    start(client)
    assert client.post('/session/meet/begin').status_code == 409


def test_an_unknown_bot_is_refused(client, monkeypatch):
    monkeypatch.setattr(main, 'LiveKitSession', Mock())
    start(client)
    assert main._on_meeting('room', 'someone-elses-bot', 't') is None
    main.LiveKitSession.assert_not_called()


def test_phone_call_cannot_cut_into_a_meeting_being_joined(client):
    start(client)
    assert main._on_phone_call('call-1') is None and main._meet is not None


def test_cancel_takes_the_bot_out(client, recall, monkeypatch):
    session, _, done = let_in(client, monkeypatch)
    client.post('/session/stop')
    assert 'bot-1/leave_call/' in recall.paths() and done.is_set()
    session.stop.assert_called()
    assert client.get('/session/meet').json()['status'] is None


def test_voice_failure_is_reported_and_bot_leaves(client, recall, monkeypatch):
    session = Mock()
    session.start.side_effect = RuntimeError('no room')
    monkeypatch.setattr(main, 'LiveKitSession', Mock(return_value=session))
    start(client)
    assert main._on_meeting('room', 'bot-1', 't') is None
    assert client.get('/session/meet').json()['status'] == 'error'
    assert 'bot-1/leave_call/' in recall.paths() and main._pipeline is None


@pytest.fixture(autouse=True)
def data_dir(tmp_path):
    call.data_dir = str(tmp_path)


def call(recall, on_status=None):
    settings = Mock(recall_region='r', recall_api_key='k', phone_agent_name='panel-phone',
                    data_dir=call.data_dir)
    c = meet.MeetCall(settings, LINK, 'iv', ['hiring_manager'], on_status or Mock())
    c.start()
    return c


def test_statuses_follow_the_bot(recall):
    seen = []
    c = call(recall, lambda s, d: seen.append(s))
    recall.changes = [('joining_call', ''), ('in_waiting_room', ''), ('in_call_recording', '')]
    assert wait_for(lambda: c.status == 'connecting')
    c.set_status('ready')
    c.set_status('live')
    recall.changes = recall.changes + [('call_ended', 'bot_kicked_from_call')]
    assert wait_for(c.done.is_set)
    assert seen == ['waiting_room', 'connecting', 'ready', 'live', 'ended']


def test_not_admitted_is_explained(recall):
    c = call(recall)
    recall.changes = [('in_waiting_room', ''), ('call_ended', 'timeout_exceeded_waiting_room')]
    assert wait_for(c.done.is_set)
    assert c.status == 'error' and 'let the panel in' in c.detail


def test_missing_livekit_keys_in_recall_are_explained(recall, monkeypatch):
    monkeypatch.setattr(meet, 'CONNECT_SECS', 0)
    c = call(recall)
    recall.changes = [('in_call_recording', '')]
    assert wait_for(lambda: c.over)
    assert 'Agents → LiveKit' in c.detail


def test_tile_lights_up_whoever_speaks(recall, monkeypatch):
    shown = []
    monkeypatch.setattr(meet, 'render_tile', lambda agents, who, caption: shown.append((who, caption)) or b'x')
    c = call(recall)
    c.on_event({'type': 'speaking', 'agent': 'hiring_manager'})
    assert wait_for(lambda: shown[-1] == ('hiring_manager', 'Maya is speaking'))
    c.on_event({'type': 'idle'})
    assert wait_for(lambda: shown[-1] == (None, 'Listening'))
    c.leave()


def test_julian_says_goodbye_before_the_panel_leaves(recall):
    c, order = call(recall), []
    c.set_status('live')
    session = Mock()
    session.speak.side_effect = lambda who, text: order.append((who, text))
    session.stop.side_effect = lambda: order.append('stopped')
    c.close(session, main.prompts.closing_line(Mock(candidate_name='Asha')))
    assert wait_for(lambda: 'stopped' in order, 5)
    assert order[0][0] == 'orchestrator' and 'Asha' in order[0][1]
    assert recall.paths().count('bot-1/leave_call/') == 1
    c.leave()                                               # a second call does nothing
    assert recall.paths().count('bot-1/leave_call/') == 1


def test_liam_asks_out_loud_instead_of_a_coding_round(settings, monkeypatch):
    import pipeline as p
    session = Mock()
    session.speak.return_value = Mock(interrupted=False, text='')
    iv = p.InterviewPipeline(session, settings, 'iv', voice_only=True)
    iv._reply_n = p.CODING_TRIGGER_TURNS + 3
    iv._enter_coding_round = Mock()
    bids = {a: p.orchestrator.Bid(a, 0.9 if a == 'coding' else 0.1, '') for a in iv.panel}
    monkeypatch.setattr(p.orchestrator, 'collect_bids', lambda *a: bids)
    prompts_sent = []
    monkeypatch.setattr(p.llm_router, 'chat', lambda messages, **kw: prompts_sent.append(messages) or 'A question?')
    iv._add_turn('candidate', 'I built a parser.')
    iv._worker_state = threading.local()
    iv._panel_reply()
    iv._enter_coding_round.assert_not_called()
    assert session.speak.call_args.args[0] == 'coding'
    assert 'voice only' in json.dumps(prompts_sent[-1])


def test_quitting_takes_the_bot_out_before_anything_slow(client, recall, monkeypatch):
    session, _, _ = let_in(client, monkeypatch)
    left_first = []
    session.stop.side_effect = lambda: left_first.append('bot-1/leave_call/' in recall.paths())
    main._teardown()
    assert left_first == [True]


def test_bot_left_by_a_killed_app_is_removed_at_startup(recall, tmp_path):
    c = call(recall)
    remembered = tmp_path / 'meet_bot.txt'
    assert remembered.read_text() == 'bot-1'                # the app is killed here
    c.done.set()
    meet.remove_leftover_bot(c.settings)
    assert recall.paths()[-1] == 'bot-1/leave_call/' and not remembered.exists()
    calls = len(recall.calls)
    meet.remove_leftover_bot(c.settings)                    # nothing left to do
    assert len(recall.calls) == calls


def test_leaving_normally_forgets_the_bot(recall, tmp_path):
    call(recall).leave()
    assert not (tmp_path / 'meet_bot.txt').exists()


def test_cancel_before_the_bot_has_started_keeps_asking(recall, tmp_path):
    c = call(recall)
    recall.fail = 400                                       # "bot has not been started"
    c.leave()
    assert (tmp_path / 'meet_bot.txt').exists()
    recall.fail = None
    assert wait_for(lambda: not (tmp_path / 'meet_bot.txt').exists())
    assert recall.paths().count('bot-1/leave_call/') >= 2


def test_interview_starts_by_itself_once_let_in(client, monkeypatch):
    session, _, done = let_in(client, monkeypatch, auto_start=True)
    assert client.get('/session/meet').json()['status'] == 'live' and not done.is_set()
    assert main._pipeline._opened and session.on_text == main._pipeline.submit_text
    session.clear_user_turn.assert_called_once()
    assert client.post('/session/meet/begin').status_code == 409     # already going


def test_auto_start_is_the_default(client):
    assert start(client).json()['auto_start'] is True
