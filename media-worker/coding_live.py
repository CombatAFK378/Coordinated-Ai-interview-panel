"""Liam's live coding round inside Google Meet.

In the browser the page runs this round itself (web/src/geminiCoding.js). In a Meet there
is no page, so the server does it: the candidate shares their screen in the call, Recall
streams it here (main.py, /meet/screen), and Gemini Live gets the screen plus the meeting's
sound and talks back in Liam's place. Its voice goes out through the panel's normal voice
session, so the meeting hears it like any other interviewer.

The video runs only while the round does: Recall is asked for it when Liam starts, and
told to stop when he hands back.
"""
import asyncio
import base64
import concurrent.futures
import io
import json
import logging
import re
import threading
import time

import av
import websockets
from livekit import rtc

from shared import prompts

logger = logging.getLogger(__name__)

_GEMINI_URL = ("wss://generativelanguage.googleapis.com/ws/google.ai.generativelanguage."
               "v1beta.GenerativeService.BidiGenerateContent")
GEMINI_RATE = 24000          # what Gemini Live speaks
FRAME_SECS = 2.0             # how often it's shown the screen
FRAME_MAX_WIDTH = 1440
WATCH_SECS = 12.0            # look at the screen unprompted, for progress and AI chats
ROUND_SECS = 240.0           # hard cap, same as the browser round
SHARE_GONE_SECS = 30.0       # stopped sharing for this long: the round is over
CONNECT_SECS = 12.0          # for Recall to connect its video to us
DRAIN_SECS = 15.0            # let Liam's last line finish
VERDICT_SECS = 5.0           # after his closing line, for the formal verdict to arrive

_SEES_AI = re.compile(r"\b(see|spot|notice)\b.*\b(chat ?gpt|claude|copilot|gemini|perplexity|"
                      r"ai (assistant|chat|tool))\b", re.I | re.S)
_NOT_ALLOWED = re.compile(r"\b(not|isn'?t|aren'?t) (allowed|permitted)\b", re.I)
_HANDS_BACK = re.compile(r"\bhand(ing)?\b.{0,25}\bback\b|\bback to the panel\b", re.I)
_NOT_YET = re.compile(r"\b(once|when|after|if|until|before)\b", re.I)


def closing_verdict(line: str) -> str | None:
    """The verdict in Liam's closing line, or None if it isn't one. He's told to call
    finish_coding after it but sometimes only talks, and would then repeat it forever."""
    if _SEES_AI.search(line) and _NOT_ALLOWED.search(line):
        return "cheating"
    if _HANDS_BACK.search(line) and not _NOT_YET.search(line):
        return "done"
    return None


class ScreenFeed:
    """The candidate's shared screen, as Recall sends it: H.264 over a websocket."""

    def __init__(self):
        self.connected = threading.Event()
        self.shared = threading.Event()      # a picture of the screen has arrived
        self.sharing = False
        self.stopped_at: float | None = None
        self._decoders: dict = {}
        self._frame: av.VideoFrame | None = None
        self._lock = threading.Lock()

    def handle(self, message: dict):
        event, data = message.get("event") or "", (message.get("data") or {}).get("data") or {}
        if event == "participant_events.screenshare_off":
            self._share_over()
        elif event == "video_separate_h264.data" and data.get("type") == "screenshare":
            who = (data.get("participant") or {}).get("id")
            decoder = self._decoders.setdefault(who, av.CodecContext.create("h264", "r"))
            try:
                frames = [f for packet in decoder.parse(base64.b64decode(data["buffer"]))
                          for f in decoder.decode(packet)]
            except av.FFmpegError:
                return                       # mid-stream: decodable from the next key frame
            if frames:
                with self._lock:
                    self._frame = frames[-1]
                if not self.sharing:
                    logger.info("coding: the candidate's screen is coming in (%dx%d)",
                                frames[-1].width, frames[-1].height)
                self.sharing, self.stopped_at = True, None
                self.shared.set()

    def disconnected(self):
        self.connected.clear()
        self._share_over()

    def _share_over(self):
        if self.sharing:
            logger.info("coding: the candidate stopped sharing")
            self.sharing, self.stopped_at = False, time.monotonic()
        self._decoders.clear()

    def jpeg(self) -> str | None:
        """The latest picture of the screen, base64 JPEG."""
        with self._lock:
            frame = self._frame
        if frame is None:
            return None
        image = frame.to_image()
        if image.width > FRAME_MAX_WIDTH:
            image = image.resize((FRAME_MAX_WIDTH, image.height * FRAME_MAX_WIDTH // image.width))
        out = io.BytesIO()
        image.save(out, "JPEG", quality=80)
        return base64.b64encode(out.getvalue()).decode()


class _Line:
    """One thing Liam says: its audio as it streams in, and the words."""

    def __init__(self):
        self.audio: asyncio.Queue = asyncio.Queue()
        self.text = ""
        self.complete = asyncio.Event()

    async def frames(self):
        while (pcm := await self.audio.get()) is not None:
            yield rtc.AudioFrame(pcm, GEMINI_RATE, 1, len(pcm) // 2)


class LiveCoding:
    """One Gemini Live session, from Liam's greeting to his verdict."""

    def __init__(self, settings, feed: ScreenFeed, audio_in, play, on_line, on_idle=lambda: None):
        self.settings = settings
        self.feed = feed
        self.audio_in = audio_in     # async iterator of 16 kHz mono PCM bytes
        self.play = play             # async play(async iterator of AudioFrame)
        self.on_line = on_line       # on_line(text, handle) -> handle; called as Liam speaks
        self.on_idle = on_idle       # he has stopped talking
        self.spoke = False
        self.closed_aloud = False    # he told the candidate the round is over
        self._lines: asyncio.Queue = asyncio.Queue()
        self._ended: asyncio.Future | None = None
        self._playing = False
        self._last_audio = 0.0
        self._stop_requested = False
        self._closing = False        # he has said his closing line: nothing more is spoken

    async def run(self, task: str) -> tuple[str, str]:
        """Runs the round. Returns (verdict, summary): done | cheating | error."""
        self._ended = asyncio.get_running_loop().create_future()
        if self._stop_requested:
            return "done", "(coding round ended)"
        try:
            async with websockets.connect(f"{_GEMINI_URL}?key={self.settings.gemini_api_key}",
                                          max_size=None, open_timeout=15) as ws:
                await self._send(ws, setup=self._setup(task))
                await asyncio.wait_for(ws.recv(), 15)        # setupComplete
                await self._show_screen(ws)
                await self._say_to_liam(ws, prompts.LIVE_CODING_START)
                jobs = [asyncio.create_task(j) for j in (
                    self._receive(ws), self._hear(ws), self._watch_screen(ws),
                    self._nudge(ws), self._speak(ws), self._limits(ws))]
                for job in jobs:
                    job.add_done_callback(self._on_job_done)
                try:
                    verdict, summary = await self._ended
                    await self._drain()
                finally:
                    for job in jobs:
                        job.cancel()
                    await asyncio.gather(*jobs, return_exceptions=True)
                return verdict, summary
        except Exception as e:
            # Never log the exception's text blindly: the URL carries the API key.
            logger.warning("coding: Gemini Live failed (%s)", type(e).__name__)
            return "error", f"the live session failed ({type(e).__name__})"

    def stop(self):
        """End now, without a verdict (the interview is being finished). Loop thread only."""
        self._stop_requested = True
        self._finish("done", "(coding round ended)")

    def _finish(self, verdict: str, summary: str):
        if self._ended is not None and not self._ended.done():
            self._ended.set_result((verdict, summary))

    def _on_job_done(self, job: asyncio.Task):
        if not job.cancelled() and job.exception() is not None:
            logger.warning("coding: live session broke (%s)", type(job.exception()).__name__)
            self._finish("error", "the live session was cut off")

    # --- to Gemini --------------------------------------------------------

    def _setup(self, task: str) -> dict:
        return {
            "model": f"models/{self.settings.gemini_live_model}",
            "generationConfig": {
                "responseModalities": ["AUDIO"],
                # At the default detail it can't read code on a shared screen, and makes
                # it up instead (measured: 21 of 33 words, against 33 of 33 on high).
                "mediaResolution": "MEDIA_RESOLUTION_HIGH",
                "speechConfig": {"voiceConfig": {"prebuiltVoiceConfig": {"voiceName": "Charon"}}},
            },
            "systemInstruction": {"parts": [{"text": prompts.live_coding_instruction(task)}]},
            "tools": [{"functionDeclarations": [prompts.FINISH_CODING_TOOL]}],
            # Room noise must not cut Liam off, or count as the candidate talking.
            "realtimeInputConfig": {
                "activityHandling": "NO_INTERRUPTION",
                "automaticActivityDetection": {
                    "startOfSpeechSensitivity": "START_SENSITIVITY_LOW",
                    "endOfSpeechSensitivity": "END_SENSITIVITY_LOW",
                    "prefixPaddingMs": 300, "silenceDurationMs": 1000,
                },
            },
            "outputAudioTranscription": {},
            # High-detail pictures fill its memory within the round; let old ones go.
            "contextWindowCompression": {"slidingWindow": {}},
        }

    @staticmethod
    async def _send(ws, **message):
        await ws.send(json.dumps(message))

    async def _say_to_liam(self, ws, text: str):
        await self._send(ws, realtimeInput={"text": text})

    async def _show_screen(self, ws):
        picture = await asyncio.to_thread(self.feed.jpeg)
        if picture:
            await self._send(ws, realtimeInput={"video": {"data": picture, "mimeType": "image/jpeg"}})

    async def _hear(self, ws):
        async for pcm in self.audio_in:
            await self._send(ws, realtimeInput={"audio": {
                "data": base64.b64encode(pcm).decode(), "mimeType": "audio/pcm;rate=16000"}})

    async def _watch_screen(self, ws):
        while True:
            await asyncio.sleep(FRAME_SECS)
            if self.feed.sharing:
                await self._show_screen(ws)

    async def _nudge(self, ws):
        """While the candidate codes in silence nothing prompts Liam to look, so ask him to."""
        while True:
            await asyncio.sleep(WATCH_SECS)
            if self.feed.sharing and not self._busy() and not self._closing:
                await self._show_screen(ws)
                await self._say_to_liam(ws, prompts.LIVE_CODING_WATCH)

    async def _limits(self, ws):
        """The time cap, and the candidate no longer sharing."""
        began, told = time.monotonic(), False
        while True:
            await asyncio.sleep(1)
            if time.monotonic() - began > ROUND_SECS:
                self._finish("done", "The round ran out of time before Liam wrapped it up.")
            gone = self.feed.stopped_at
            if gone is None:
                told = False
            elif not told:
                told = True
                await self._say_to_liam(ws, prompts.LIVE_CODING_SHARE_STOPPED)
            elif time.monotonic() - gone > SHARE_GONE_SECS:
                self._finish("done", "The candidate stopped sharing their screen before the "
                                     "exercise was finished.")

    # --- from Gemini ------------------------------------------------------

    async def _receive(self, ws):
        line = latest = None
        async for raw in ws:
            message = json.loads(raw)
            content = message.get("serverContent") or {}
            for part in (content.get("modelTurn") or {}).get("parts") or []:
                data = (part.get("inlineData") or {}).get("data")
                if data:
                    if line is None:
                        line = latest = _Line()
                        self._lines.put_nowait(line)
                    line.audio.put_nowait(base64.b64decode(data))
                    self._last_audio = time.monotonic()
            words = (content.get("outputTranscription") or {}).get("text")
            if words and latest is not None:     # the last words can trail the audio
                latest.text += words
            if line is not None and (content.get("turnComplete") or content.get("generationComplete")):
                line.audio.put_nowait(None)
                line.complete.set()
                line = None
            for call in (message.get("toolCall") or {}).get("functionCalls") or []:
                if call.get("name") != "finish_coding":
                    continue
                args = call.get("args") or {}
                logger.info("coding: Liam ended the round (%s)", args.get("verdict"))
                await self._send(ws, toolResponse={"functionResponses": [
                    {"id": call.get("id"), "name": "finish_coding", "response": {"ok": True}}]})
                if line is not None:
                    line.audio.put_nowait(None)
                    line.complete.set()
                    line = None
                self._finish(args.get("verdict") or "done", args.get("summary") or "")
        self._finish("error", "the live session was closed")

    def _busy(self) -> bool:
        return self._playing or not self._lines.empty()

    async def _speak(self, ws):
        while True:
            line = await self._lines.get()
            if self._closing:
                continue
            self._playing = self.spoke = True
            announce = asyncio.create_task(self._announce(line))
            try:
                await self.play(line.frames())
            except Exception as e:
                logger.warning("coding: Liam's line didn't play (%s)", e)
            finally:
                self._playing = False
                await announce
                self.on_idle()
            logger.info("coding: Liam said %r", line.text.strip()[:160])
            verdict = closing_verdict(line.text)
            self.closed_aloud = self.closed_aloud or bool(verdict)
            if verdict and not self._ended.done():
                self._closing = True
                asyncio.create_task(self._close(ws, verdict, line.text.strip()))

    async def _close(self, ws, verdict: str, said: str):
        """He has closed the round out loud. Ask once for the formal verdict, which comes
        with a proper summary, and end the round either way."""
        try:
            await self._say_to_liam(ws, prompts.LIVE_CODING_VERDICT)
            await asyncio.wait_for(asyncio.shield(self._ended), VERDICT_SECS)
        except Exception:
            logger.info("coding: ending the round on Liam's word (%s)", verdict)
            self._finish(verdict, f'Liam closed the round: "{said}"')

    async def _announce(self, line: _Line):
        """Tells the pipeline what's being said: as soon as the words are in, or after a
        second with what there is, completed later."""
        handle = None
        try:
            await asyncio.wait_for(line.complete.wait(), 1.0)
        except asyncio.TimeoutError:
            handle = self.on_line(line.text.strip(), None)
            await line.complete.wait()
        self.on_line(line.text.strip(), handle)

    async def _drain(self):
        """The verdict often lands before the line that explains it has been heard."""
        deadline = time.monotonic() + DRAIN_SECS
        await asyncio.sleep(0.3)
        while self._busy() and time.monotonic() < deadline and not self._stop_requested:
            await asyncio.sleep(0.1)


class ScreenRound:
    """The pipeline's handle on the round (its methods block; call them off the voice loop)."""

    def __init__(self, settings, session, meet):
        self.settings = settings
        self.session = session
        self.meet = meet
        self._live: LiveCoding | None = None
        self._given_up = threading.Event()

    def open(self) -> bool:
        """Ask Recall for the video. False if it can't reach us (is ngrok running?)."""
        if not self.meet.start_screen():
            return False
        if self.meet.screen.connected.wait(CONNECT_SECS):
            return True
        logger.warning("coding: Recall's video never connected; is the ngrok tunnel running?")
        return False

    def wait_for_screen(self, timeout: float) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline and not self._given_up.is_set():
            if self.meet.screen.shared.wait(0.25):
                return True
        return False

    @property
    def given_up(self) -> bool:
        return self._given_up.is_set()

    def give_up(self):
        """Stop waiting: the candidate can't share, or the interview is ending."""
        self._given_up.set()

    def picture(self) -> str | None:
        data = self.meet.screen.jpeg()
        return f"data:image/jpeg;base64,{data}" if data else None

    def run(self, task: str, on_line, on_idle=lambda: None) -> tuple[str, str, LiveCoding]:
        """Returns (verdict, summary, live); `live` says what Liam managed to say."""
        self._live = LiveCoding(self.settings, self.meet.screen, self.session.hear(),
                                self.session.play, on_line, on_idle)
        future = asyncio.run_coroutine_threadsafe(self._live.run(task), self.session.loop)
        try:
            verdict, summary = future.result(ROUND_SECS + 60)
        except (concurrent.futures.TimeoutError, concurrent.futures.CancelledError):
            future.cancel()
            verdict, summary = "error", "the live session hung"
        return verdict, summary, self._live

    def stop(self):
        """The interview is ending: end the round if it's running."""
        self.give_up()
        live, loop = self._live, self.session.loop
        if live is not None and loop is not None and loop.is_running():
            loop.call_soon_threadsafe(live.stop)

    def close(self):
        self.meet.stop_screen()
