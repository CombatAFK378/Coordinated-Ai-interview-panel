import asyncio
import base64
import json
import threading
import time
from fractions import Fraction
from unittest.mock import Mock

import av
import pytest
from fastapi.testclient import TestClient
from PIL import Image
from starlette.websockets import WebSocketDisconnect

import coding_live
import main
import pipeline as p
from shared.ledger import INTEGRITY_FLAG
from test_meet import FakeRecall, client, data_dir, let_in, recall, start, wait_for  # noqa: F401


# ---- the shared screen ----

def h264(colour, size=(640, 416)):
    enc = av.CodecContext.create('libx264', 'w')
    enc.width, enc.height, enc.pix_fmt, enc.time_base = *size, 'yuv420p', Fraction(1, 5)
    enc.options = {'tune': 'zerolatency'}
    frame = av.VideoFrame.from_image(Image.new('RGB', size, colour))
    return b''.join(bytes(x) for i in range(3) for x in enc.encode(frame)) + b''.join(bytes(x) for x in enc.encode(None))


def video(data, kind='screenshare'):
    return {'event': 'video_separate_h264.data', 'data': {'data': {
        'type': kind, 'participant': {'id': 7}, 'buffer': base64.b64encode(data).decode()}}}


def test_feed_keeps_the_latest_screen_and_ignores_cameras():
    feed = coding_live.ScreenFeed()
    feed.handle(video(h264('red'), kind='webcam'))
    assert not feed.shared.is_set() and feed.jpeg() is None
    feed.handle(video(b'not video at all'))                     # joined mid-stream: no crash
    data = h264('red')
    feed.handle(video(data[:200]))                              # frames arrive in pieces
    feed.handle(video(data[200:]))
    assert feed.shared.is_set() and feed.sharing
    assert base64.b64decode(feed.jpeg())[:2] == b'\xff\xd8'
    feed.handle({'event': 'participant_events.screenshare_off', 'data': {}})
    assert not feed.sharing and feed.stopped_at is not None


# ---- Gemini session ----

class FakeGemini:
    """Plays back scripted server messages, and records what was sent."""
    def __init__(self, *script):
        self.script, self.sent = list(script), []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def send(self, raw):
        self.sent.append(json.loads(raw))

    async def recv(self):
        return '{"setupComplete": {}}'

    async def __aiter__(self):
        for message in self.script:
            await asyncio.sleep(0.01)
            yield json.dumps(message)
        await asyncio.sleep(30)


def audio(text='', done=False):
    pcm = base64.b64encode(b'\0\0' * 2400).decode()
    return {'serverContent': {'modelTurn': {'parts': [{'inlineData': {'data': pcm}}]},
                              'outputTranscription': {'text': text}, 'turnComplete': done}}


def finish_call(verdict, summary):
    return {'toolCall': {'functionCalls': [{'id': '1', 'name': 'finish_coding',
                                            'args': {'verdict': verdict, 'summary': summary}}]}}


def run_live(monkeypatch, gemini, settings, play_secs=0.3):
    monkeypatch.setattr(coding_live.websockets, 'connect', lambda *a, **k: gemini)
    log = []

    async def quiet():
        while True:
            await asyncio.sleep(0.05)
            yield b'\0' * 3200

    async def play(frames):
        async for _ in frames:
            pass
        await asyncio.sleep(play_secs)
        log.append('played')

    live = coding_live.LiveCoding(settings, Mock(sharing=True, stopped_at=None, jpeg=lambda: 'pic'),
                                  quiet(), play, lambda text, h: log.append(text) or text)
    result = asyncio.run(live.run('Two sum'))
    return result, log, live


def test_liam_finishes_his_line_before_the_round_ends(monkeypatch, settings):
    gemini = FakeGemini(audio('I can see ChatGPT'), audio(' open there.', done=True),
                        finish_call('cheating', 'ChatGPT was open.'))
    result, log, live = run_live(monkeypatch, gemini, settings)
    assert result == ('cheating', 'ChatGPT was open.') and live.spoke and not live.closed_aloud
    assert 'played' in log and 'I can see ChatGPT open there.' in log
    setup = gemini.sent[0]['setup']
    assert setup['generationConfig']['mediaResolution'] == 'MEDIA_RESOLUTION_HIGH'
    assert 'Two sum' in setup['systemInstruction']['parts'][0]['text']
    kinds = [k for m in gemini.sent[1:] for k in m.get('realtimeInput', {})]
    assert kinds[:2] == ['video', 'text'] and 'audio' in kinds   # sees the screen first


def test_gemini_failing_is_reported_without_leaking_the_key(monkeypatch, settings, caplog):
    def refuse(url, **kw):
        raise OSError(f'cannot connect to {url}')
    settings = settings.model_copy(update={'gemini_api_key': 'TOP-SECRET'})
    monkeypatch.setattr(coding_live.websockets, 'connect', refuse)
    live = coding_live.LiveCoding(settings, Mock(), None, None, None)
    verdict, summary = asyncio.run(live.run('t'))
    assert verdict == 'error' and not live.spoke
    assert 'TOP-SECRET' not in caplog.text + summary


# ---- the round inside the interview ----

class FakeRound:
    def __init__(self, opens=True, shares=True, result=('done', 'Solved it.'), spoke=True, closed=True):
        self.opens, self.shares = opens, shares
        self.result = (*result, Mock(spoke=spoke, closed_aloud=closed))
        self.given_up, self.closed, self.stopped = False, 0, 0

    def open(self): return self.opens

    def wait_for_screen(self, timeout):
        end = time.monotonic() + timeout
        while not self.shares and not self.given_up and time.monotonic() < end:
            time.sleep(0.005)
        return self.shares

    def give_up(self): self.given_up = True
    def picture(self): return None
    def close(self): self.closed += 1
    def stop(self): self.stopped += 1

    def run(self, task, on_line, on_idle):
        turn = on_line('Hi, here is', None)
        on_line('Hi, here is the task.', turn)
        on_idle()
        return self.result


@pytest.fixture
def interview(settings, monkeypatch):
    monkeypatch.setattr(p, 'SCREEN_REMIND_SECS', 0.05)
    monkeypatch.setattr(p, 'SCREEN_WAIT_SECS', 0.12)
    monkeypatch.setattr(p.time, 'sleep', lambda s, real=time.sleep: real(min(s, 0.01)))
    monkeypatch.setattr(p.llm_router, 'chat', lambda *a, **k: 'How would you reverse a list?')
    monkeypatch.setattr(p.orchestrator, 'collect_bids', lambda panel, *a: {
        a: p.orchestrator.Bid(a, 0.5, '') for a in panel})
    made = []

    def make(screen_round):
        session = Mock()
        session.speak.side_effect = lambda who, text: made[0].said.append((who, text)) or Mock(interrupted=False, text='')
        iv = p.InterviewPipeline(session, settings, 'iv', screen_round=screen_round)
        iv.said, iv.events = [], []
        iv.on_event = iv.events.append
        made.append(iv)
        iv.start()
        iv._reply_n = p.CODING_TRIGGER_TURNS - 1                # the next answer starts the round
        iv.submit_text('That was my fifth answer.')
        return iv
    yield make
    for iv in made:
        iv.stop()


def coding_claims(iv):
    return [c.text for c in iv.ledger.claims() if c.text.startswith('Coding round')]


def test_round_runs_and_the_panel_carries_on(interview):
    rnd = FakeRound()
    iv = interview(rnd)
    assert wait_for(lambda: iv._coding_done and len(iv.said) >= 2)
    assert iv.said[0] == ('coding', p.SCREEN_ASK) and iv.said[1][0] != 'coding'
    assert coding_claims(iv) == ['Coding round: Solved it.'] and rnd.closed == 1
    assert 'Hi, here is the task.' in [t.text for t in iv.transcript if t.speaker == 'coding']


def test_cheating_becomes_an_integrity_flag(interview):
    iv = interview(FakeRound(result=('cheating', 'ChatGPT was open.')))
    assert wait_for(lambda: iv._coding_done)
    assert INTEGRITY_FLAG in coding_claims(iv)[0]


@pytest.mark.parametrize('rnd', [
    FakeRound(opens=False),                                     # e.g. ngrok isn't running
    FakeRound(shares=False),                                    # never shared
    FakeRound(result=('error', 'no connection'), spoke=False),        # Gemini never spoke
])
def test_without_a_screen_liam_asks_out_loud(interview, rnd):
    iv = interview(rnd)
    assert wait_for(lambda: iv.said and iv.said[-1][1].endswith('How would you reverse a list?'))
    assert iv.said[-1][0] == 'coding' and iv.voice_only and not iv._coding_mode
    assert 'coding' in iv.panel and coding_claims(iv) == []     # still on the panel, not marked down
    if rnd.opens is False:
        assert p.SCREEN_ASK not in [t for _, t in iv.said]      # didn't ask for something pointless


@pytest.mark.parametrize('verdict', ['cheating', 'done', 'error'])
def test_the_round_never_ends_in_silence(interview, verdict):
    iv = interview(FakeRound(result=(verdict, 's'), closed=False))
    assert wait_for(lambda: iv._coding_done and len(iv.said) >= 3)
    assert iv.said[1] == ('coding', p.CODING_CLOSE[verdict]) and iv.said[2][0] != 'coding'


def test_saying_i_cant_share_moves_on_at_once(interview, monkeypatch):
    monkeypatch.setattr(p, 'SCREEN_REMIND_SECS', 30)
    rnd = FakeRound(shares=False)
    iv = interview(rnd)
    assert wait_for(lambda: iv.said)
    iv.submit_text("Sorry, I can't share my screen from here.")
    assert wait_for(lambda: iv.voice_only) and rnd.given_up


@pytest.mark.parametrize('text,refuses', [
    ("I can't share my screen", True), ("I'm on my phone", True), ('screen sharing is not working', True),
    ("I can't find the button", False), ('okay, one second', False),
])
def test_what_counts_as_not_being_able_to_share(text, refuses):
    assert bool(p._CANT_SHARE.search(text)) is refuses


def test_finishing_the_interview_stops_the_round(interview):
    rnd = FakeRound(shares=False)
    iv = interview(rnd)
    assert wait_for(lambda: iv._awaiting_screen)
    iv.freeze()
    assert rnd.stopped


# ---- Recall and the public address ----

@pytest.fixture
def screens_on(settings, monkeypatch):
    s = settings.model_copy(update={'recall_api_key': 'rk', 'gemini_api_key': 'g', 'ngrok_domain': 'x.ngrok.dev'})
    monkeypatch.setattr(main, 'get_settings', lambda: s)
    return s


def test_video_is_asked_for_only_during_the_round(client, recall, screens_on, monkeypatch):  # noqa: F811
    let_in(client, monkeypatch)
    created = recall.calls[0][2]
    assert created['variant'] == {'google_meet': 'web_4_core'}
    assert 'realtime_endpoints' not in created['recording_config']
    assert not main._pipeline.voice_only and main._pipeline.screen_round is not None
    main._meet.start_screen()
    asked = recall.calls[-1]
    assert asked[1] == 'bot-1/start_recording/' and asked[2]['retention'] is None
    assert asked[2]['realtime_endpoints'][0]['url'] == f'wss://x.ngrok.dev/meet/screen/{main._meet.screen_secret}'
    main._meet.stop_screen()
    assert recall.calls[-1][2] == {'retention': None}


def test_without_ngrok_the_smaller_bot_is_used(client, recall, monkeypatch):  # noqa: F811
    let_in(client, monkeypatch)
    assert 'variant' not in recall.calls[0][2] and main._pipeline.voice_only


def test_screen_address_needs_the_interviews_secret(client, screens_on, monkeypatch):  # noqa: F811
    start(client)
    tunnel = {'x-forwarded-for': '1.2.3.4'}
    with pytest.raises(WebSocketDisconnect):
        with client.websocket_connect('/meet/screen/guess', headers=tunnel):
            pass
    with client.websocket_connect(f'/meet/screen/{main._meet.screen_secret}', headers=tunnel) as ws:
        assert wait_for(main._meet.screen.connected.is_set)
        ws.send_text('not json')
        ws.send_text(json.dumps(video(h264('blue'))))
        assert wait_for(main._meet.screen.shared.is_set)
    with pytest.raises(WebSocketDisconnect):                    # nothing else opened up
        with client.websocket_connect('/session/events', headers=tunnel):
            pass
    assert client.get('/meet/screen/guess', headers=tunnel).status_code == 404


# ---- Liam says he's done but never ends the round (seen live, 2026-12-31) ----

SEES_CHATGPT = "I can see ChatGPT open there — that's not allowed, so that's my read on this round; I'll hand it back to the panel."


@pytest.mark.parametrize('line,verdict', [
    (SEES_CHATGPT, 'cheating'),
    ("I can see Claude open there, that isn't allowed, so I'll hand back.", 'cheating'),
    ("Nice clean solution. I'll hand it back to the panel from here.", 'done'),
    ('Good effort, handing you back to the panel.', 'done'),
    ("No, ChatGPT is not allowed for this one, but the docs are fine.", None),   # answering a question
    ("I can see you've imported the Claude library, looks good.", None),
    ("Once you finish I'll hand you back to the panel.", None),
    ('I see a hash map, nice. What about duplicates?', None),
])
def test_closing_lines(line, verdict):
    assert coding_live.closing_verdict(line) == verdict


def test_round_ends_even_if_gemini_never_calls_it(monkeypatch, settings):
    monkeypatch.setattr(coding_live, 'VERDICT_SECS', 0.2)
    gemini = FakeGemini(*[audio(SEES_CHATGPT, done=True)] * 6)       # repeats itself, never finishes
    (verdict, summary), log, live = run_live(monkeypatch, gemini, settings, play_secs=0.05)
    assert live.closed_aloud
    assert verdict == 'cheating' and 'ChatGPT' in summary
    assert log.count('played') == 1                                  # said once, not six times


def test_late_verdict_still_brings_its_summary(monkeypatch, settings):
    gemini = FakeGemini(audio(SEES_CHATGPT, done=True), *[{}] * 20, finish_call('cheating', 'Used ChatGPT.'))
    result, log, _ = run_live(monkeypatch, gemini, settings, play_secs=0.05)
    assert result == ('cheating', 'Used ChatGPT.') and log.count('played') == 1
