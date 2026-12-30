"""An interview inside Google Meet, carried by a Recall.ai bot.

The recruiter pastes a Meet link and Recall sends a bot to it. Once someone lets the
bot in, Recall publishes the meeting's sound into a LiveKit room and dispatches our
worker to it (phone_line.py) — from there it is the same voice session and panel as a
browser interview. Recall plays the panel's voice into the call, and the bot's camera
tile shows the panel, with whoever is speaking lit up.

The meeting arrives as one mixed track, so the panel can't tell speakers apart: only
the candidate should be talking.
"""
import asyncio
import base64
import io
import logging
import os
import re
import secrets
import threading
import time
from functools import lru_cache

import requests
from livekit import api
from PIL import Image, ImageDraw, ImageFont

from shared import prompts

from coding_live import ScreenFeed

logger = logging.getLogger(__name__)

POLL_SECS = 2.0
# Recall refuses to stop a bot that hasn't started yet; keep asking for this many polls.
LEAVE_TRIES = 10
# Google Meet's own limit on how long a bot may wait to be let in.
WAITING_ROOM_SECS = 600
# The bot leaves once everyone else has gone; long enough for a dropped connection.
EVERYONE_LEFT_SECS = 120
# In the call but no LiveKit room yet: the LiveKit keys aren't saved in Recall.
CONNECT_SECS = 45

_MEET_LINK = re.compile(r"(?:https?://)?meet\.google\.com/([a-z]{3}-[a-z]{4}-[a-z]{3})\b", re.I)


# What the bot captures outside Liam's coding round. Recall stores none of it.
_NO_VIDEO = {"retention": None}


class MeetError(Exception):
    """Something the recruiter should be told, in words they can act on."""


def normalize_link(text: str) -> str | None:
    """The meeting's plain link, or None if `text` isn't a Google Meet link."""
    m = _MEET_LINK.search(text or "")
    return f"https://meet.google.com/{m.group(1).lower()}" if m else None


# ---- the panel's tile ----------------------------------------------------

# Same identity colours as the web app (web/src/lib/agents.js).
_HUES = {
    "hiring_manager": "#8B9DC3", "technical": "#5FA8B8", "product": "#B08FC7",
    "customer": "#D89A7A", "coding": "#9AAE7B", "orchestrator": "#7E8794",
}
_BG, _SEAT, _TEXT, _DIM = "#0C0E12", "#1A1E26", "#E9ECF1", "#98A1AF"


def _text(draw, xy, text, size, fill, bold=False):
    draw.text(xy, text, font=ImageFont.load_default(size=size), fill=fill, anchor="mm",
              stroke_width=1 if bold else 0, stroke_fill=fill)


@lru_cache(maxsize=32)
def render_tile(agents: tuple[str, ...], speaking: str | None, caption: str) -> bytes:
    """The bot's camera picture (JPEG): the whole panel, with `speaking` lit up.
    Meet crops tiles to odd shapes, so everything stays near the middle."""
    img = Image.new("RGB", (1280, 720), _BG)
    d = ImageDraw.Draw(img)
    rows = [agents] if len(agents) <= 4 else [agents[:3], agents[3:]]
    r = 82 if len(rows) == 1 else 58
    gap_x, top = (228, 310) if len(rows) == 1 else (250, 212)
    _text(d, (640, 92), "AI Interview Panel", 46, _DIM)
    for n, row in enumerate(rows):
        y = top + n * 232
        for i, agent_id in enumerate(row):
            x = 640 + (i - (len(row) - 1) / 2) * gap_x
            on, name, hue = agent_id == speaking, prompts.AGENTS[agent_id].name, _HUES[agent_id]
            if on:
                d.ellipse([x - r - 16, y - r - 16, x + r + 16, y + r + 16], outline=hue, width=8)
            d.ellipse([x - r, y - r, x + r, y + r], fill=hue if on else _SEAT, outline=hue, width=4)
            _text(d, (x, y), name[0], int(r * 1.05), _BG if on else hue, bold=True)
            _text(d, (x, y + r + 44), name, 44, _TEXT if on else _DIM, bold=on)
    _text(d, (640, 638), caption, 44, _TEXT if speaking else _DIM)
    out = io.BytesIO()
    img.save(out, "JPEG", quality=90)
    return out.getvalue()


def _jpeg(data: bytes) -> dict:
    return {"kind": "jpeg", "b64_data": base64.b64encode(data).decode()}


# ---- the meeting ---------------------------------------------------------

def meeting_identity(settings, room: str, timeout: float = 20) -> str:
    """Identity of the bot in the LiveKit room — the participant with the meeting's sound."""
    async def participants():
        url = settings.livekit_url.replace("wss://", "https://").replace("ws://", "http://")
        async with api.LiveKitAPI(url, settings.livekit_api_key, settings.livekit_api_secret) as lk:
            res = await lk.room.list_participants(api.ListParticipantsRequest(room=room))
            return list(res.participants)

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        for p in asyncio.run(participants()):
            if p.kind != api.ParticipantInfo.Kind.AGENT:
                return p.identity
        time.sleep(0.5)
    raise MeetError("The panel reached the meeting but got no sound from it.")


def _bot_file(settings) -> str:
    """Remembers the bot in a meeting, in case the app is killed before it can leave."""
    return os.path.join(settings.data_dir, "meet_bot.txt")


def remove_leftover_bot(settings):
    """At startup: take out a bot that a killed app left sitting in a meeting."""
    try:
        with open(_bot_file(settings), encoding="utf-8") as f:
            bot_id = f.read().strip()
    except FileNotFoundError:
        return
    if bot_id and settings.recall_api_key:
        logger.warning("meet: bot %s was left in a meeting; taking it out", bot_id)
        call = MeetCall(settings, "", "", [], lambda *a: None)
        call.bot_id = bot_id
        call.leave()


class MeetCall:
    """One bot in one meeting. Status, as shown to the recruiter:

    joining → waiting_room → connecting → ready → live → ended (or error)
    """

    def __init__(self, settings, link: str, interview_id: str, panel: list[str], on_status,
                 auto_start: bool = True, watch_screen: bool = False):
        self.settings = settings
        self.link = link
        self.interview_id = interview_id
        self.agents = ("orchestrator", *panel)
        self.on_status = on_status       # on_status(status, detail)
        self.auto_start = auto_start     # begin once let in, without the recruiter
        # Liam's coding round: the candidate's shared screen arrives at a secret address.
        self.watch_screen = watch_screen
        self.screen = ScreenFeed()
        self.screen_secret = secrets.token_urlsafe(24)
        self.status, self.detail = "joining", ""
        self.bot_id: str | None = None
        self.done = threading.Event()    # the bot is out of the meeting
        self._lock = threading.Lock()
        self._in_call_at: float | None = None
        self._picture: tuple[str | None, str] | None = None   # next tile to show
        self._repaint = threading.Event()

    @property
    def over(self) -> bool:
        return self.status in ("ended", "error")

    # --- Recall -----------------------------------------------------------

    def _recall(self, method: str, path: str = "", timeout: float = 20, **kw) -> dict:
        r = requests.request(
            method, f"https://{self.settings.recall_region}.recall.ai/api/v1/bot/{path}",
            headers={"Authorization": self.settings.recall_api_key, "accept": "application/json"},
            timeout=timeout, **kw)
        if r.status_code >= 400:
            logger.warning("recall %s %s → %s: %s", method, path or "/", r.status_code, r.text[:400])
            r.raise_for_status()
        return r.json() if r.content else {}

    def start(self):
        """Send the bot. Raises MeetError if Recall won't take it."""
        tile = _jpeg(render_tile(self.agents, None, "Starting soon"))
        try:
            bot = self._recall("POST", json={
                "meeting_url": self.link,
                "bot_name": "AI Interview Panel",
                # Recall dispatches this LiveKit agent, sends it the meeting's sound
                # and plays its voice. The LiveKit keys are saved in Recall's dashboard.
                "output_media": {"audio": {"kind": "livekit", "config": {
                    "agent_name": self.settings.phone_agent_name}}},
                "automatic_video_output": {"in_call_not_recording": tile, "in_call_recording": tile},
                "recording_config": _NO_VIDEO,
                # Only the bigger bot can pass on the shared screen.
                **({"variant": {"google_meet": "web_4_core"}} if self.watch_screen else {}),
                "automatic_leave": {
                    "waiting_room_timeout": WAITING_ROOM_SECS,
                    "everyone_left_timeout": {"timeout": EVERYONE_LEFT_SECS},
                },
            })
        except requests.HTTPError as e:
            code = e.response.status_code
            raise MeetError({
                401: "Recall rejected the API key. Check RECALL_API_KEY and RECALL_REGION.",
                402: "The Recall account is out of credit.",
                507: "Recall has no free bot right now. Try again in a minute.",
            }.get(code, f"Recall could not send the panel (error {code}). See the server log.")) from e
        except requests.RequestException as e:
            raise MeetError("Could not reach Recall. Check the internet connection.") from e
        self.bot_id = bot["id"]
        self._remember(True)
        logger.info("meet: bot %s sent to %s", self.bot_id, self.link)
        threading.Thread(target=self._watch, daemon=True, name="meet-watch").start()
        threading.Thread(target=self._paint, daemon=True, name="meet-tile").start()

    def _watch(self):
        """Follow the bot into the meeting, and notice when it's out again."""
        seen = 0
        while not self.done.wait(POLL_SECS):
            try:
                changes = self._recall("GET", f"{self.bot_id}/").get("status_changes") or []
            except requests.RequestException as e:
                logger.warning("meet: could not check on the bot (%s)", e)
                continue
            for change in changes[seen:]:
                self._on_change(change.get("code") or "", change.get("sub_code") or "")
            seen = len(changes)
            if (self.status == "connecting" and self._in_call_at
                    and time.monotonic() - self._in_call_at > CONNECT_SECS):
                self.fail("The panel is in the meeting but its voice never connected. Check that "
                          "the LiveKit keys are saved in Recall, under Agents → LiveKit.")

    def _on_change(self, code: str, sub: str):
        logger.info("meet: bot %s %s", code, sub)
        if code == "in_waiting_room":
            self.set_status("waiting_room")
        elif code.startswith("in_call"):
            self._in_call_at = self._in_call_at or time.monotonic()
            if self.status in ("joining", "waiting_room"):
                self.set_status("connecting")
        elif code in ("call_ended", "done", "fatal"):
            if self.status == "live":
                self.set_status("ended")
            elif self.status in ("connecting", "ready"):
                self.set_status("error", "The panel left the meeting before the interview started.")
            elif "waiting_room" in sub:
                self.set_status("error", "Nobody let the panel in, so it left the waiting room.")
            else:
                self.set_status("error", f"The panel could not join the meeting ({sub or code}).")
            self.done.set()
            self._remember(False)

    def set_status(self, status: str, detail: str = ""):
        with self._lock:
            if self.over:
                return
            self.status, self.detail = status, detail
        self.on_status(status, detail)

    def fail(self, detail: str):
        self.set_status("error", detail)
        self.leave()

    def leave(self):
        """Take the bot out of the meeting. Safe to call more than once."""
        if self.done.is_set() or self.bot_id is None:
            self.done.set()
            return
        self.done.set()
        self._repaint.set()
        if not self._ask_to_leave() and self.status == "joining":
            def keep_asking():
                for _ in range(LEAVE_TRIES):
                    time.sleep(POLL_SECS)
                    if self._ask_to_leave():
                        return
            threading.Thread(target=keep_asking, daemon=True, name="meet-leave").start()

    def _ask_to_leave(self) -> bool:
        """False if Recall refused. The bot stays remembered until Recall accepts, or
        refuses for a bot that had already got as far as the meeting."""
        try:
            self._recall("POST", f"{self.bot_id}/leave_call/", timeout=10)
        except requests.RequestException as e:
            logger.info("meet: bot %s didn't take the request to leave (%s)", self.bot_id, e)
            if self.status != "joining" and isinstance(e, requests.HTTPError):
                self._remember(False)        # it's already out
            return False
        logger.info("meet: bot %s asked to leave", self.bot_id)
        self._remember(False)
        return True

    def _remember(self, in_meeting: bool):
        path = _bot_file(self.settings)
        try:
            if in_meeting:
                with open(path, "w", encoding="utf-8") as f:
                    f.write(self.bot_id)
            elif os.path.exists(path):
                os.remove(path)
        except OSError as e:
            logger.warning("meet: could not update %s (%s)", path, e)

    def close(self, session, goodbye: str):
        """After the final bell: Julian says goodbye, then the panel leaves. Runs on its
        own thread, so scoring isn't held up."""
        def run():
            try:
                if self.status == "live" and not self.done.is_set():
                    self.show("orchestrator")
                    session.speak("orchestrator", goodbye)
                    time.sleep(1.5)      # let the last word reach the meeting
            except Exception as e:
                logger.warning("meet: goodbye was cut short (%s)", e)
            self.set_status("ended")
            self.leave()
            session.stop()
        threading.Thread(target=run, daemon=True, name="meet-goodbye").start()

    # --- the shared screen ------------------------------------------------

    def start_screen(self) -> bool:
        """Have Recall send the shared screen to /meet/screen."""
        if not self.watch_screen or self.done.is_set():
            return False
        return self._capture({
            **_NO_VIDEO, "video_mixed_layout": "gallery_view_v2", "video_separate_h264": {},
            "realtime_endpoints": [{
                "type": "websocket",
                "url": f"wss://{self.settings.ngrok_domain}/meet/screen/{self.screen_secret}",
                "events": ["video_separate_h264.data", "participant_events.screenshare_on",
                           "participant_events.screenshare_off"],
            }],
        })

    def stop_screen(self):
        """Back to sound only."""
        if self.watch_screen and not self.done.is_set():
            self._capture(_NO_VIDEO)

    def _capture(self, config: dict) -> bool:
        try:
            self._recall("POST", f"{self.bot_id}/start_recording/", json=config)
            return True
        except requests.RequestException as e:
            logger.warning("meet: could not change what the bot captures (%s)", e)
            return False

    # --- the tile ---------------------------------------------------------

    def on_event(self, event: dict):
        """Panel events: light up whoever has the floor."""
        if event.get("type") == "speaking":
            self.show(event.get("agent"))
        elif event.get("type") == "idle":
            self.show(None)

    def show(self, agent_id: str | None):
        name = prompts.AGENTS[agent_id].name if agent_id in self.agents else ""
        self._picture = (agent_id if name else None, f"{name} is speaking" if name else "Listening")
        self._repaint.set()

    def _paint(self):
        """Sends the newest picture; ones overtaken while sending are skipped."""
        shown = None
        while True:
            self._repaint.wait()
            self._repaint.clear()
            if self.done.is_set():
                return
            picture = self._picture
            if picture is None or picture == shown:
                continue
            started = time.monotonic()
            try:
                self._recall("POST", f"{self.bot_id}/output_video/", timeout=10,
                             json=_jpeg(render_tile(self.agents, *picture)))
                shown = picture
                logger.info("meet: tile → %s (%.2fs)", picture[1], time.monotonic() - started)
            except requests.RequestException as e:
                logger.warning("meet: tile update failed (%s)", e)
