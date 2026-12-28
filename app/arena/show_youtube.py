"""Optional read-only YouTube polling; never sends audience text to a model."""
import asyncio
from collections import deque
import json
import os
import re
import unicodedata
from urllib.parse import urlencode
from urllib.request import urlopen


def clean_question(text, author):
    def clean(value):
        return ' '.join(''.join(c for c in unicodedata.normalize('NFKC', value)
                                if not unicodedata.category(c).startswith('C')).split())
    text = clean(text)
    if not 8 <= len(text) <= 180 or not text.endswith('?'):
        return None
    if re.search(r'https?[:/]|www\.|[<>`{}]|system\s*prompt|ignore|ignoriere|api.?key|password|passwort|anweisung', text, re.I):
        return None
    if not re.search(r'trade|setup|funding|slippage|stop|hebel|risk|btc|eth|bot|academy|salem|olaf', text, re.I):
        return None
    return text, clean(author).lstrip('@')[:32] or 'Zuschauer'


class YouTubeChatConnector:
    def __init__(self, video, key, output, get=None):
        self.video, self.key, self.output = video, key, output
        self.get = get or self.request
        self.chat = self.page = None
        self.seen = deque(maxlen=256)

    @classmethod
    def from_env(cls, output):
        video, key = os.getenv('YOUTUBE_LIVE_VIDEO_ID'), os.getenv('YOUTUBE_API_KEY')
        return cls(video, key, output) if video and key else None

    def request(self, resource, **params):
        url = 'https://www.googleapis.com/youtube/v3/' + resource + '?' + urlencode(dict(params, key=self.key))
        with urlopen(url, timeout=8) as response:
            return json.loads(response.read(2_000_000))

    def poll(self):
        if not self.chat:
            result = self.get('videos', part='liveStreamingDetails', id=self.video)
            items = result.get('items', [])
            self.chat = items[0].get('liveStreamingDetails', {}).get('activeLiveChatId') if items else None
            if not self.chat:
                return 60
        params = dict(part='snippet,authorDetails', liveChatId=self.chat, maxResults=200)
        if self.page:
            params['pageToken'] = self.page
        result = self.get('liveChat/messages', **params)
        initial = self.page is None
        self.page = result.get('nextPageToken')
        if not initial:
            for item in reversed(result.get('items', [])):
                mid = item.get('id')
                if not mid or mid in self.seen:
                    continue
                self.seen.append(mid)
                snippet = item.get('snippet', {})
                if snippet.get('type') != 'textMessageEvent':
                    continue
                question = clean_question(snippet.get('displayMessage', ''), item.get('authorDetails', {}).get('displayName', ''))
                if question:
                    self.output.append(question)
                    break
        return max(20, result.get('pollingIntervalMillis', 20_000) / 1000)

    async def run(self, stop):
        delay = 60
        while not stop.is_set():
            try:
                delay = await asyncio.to_thread(self.poll)
            except Exception:
                # Do not log request URLs (contain the API key).
                delay = min(600, max(60, delay * 2))
            try:
                await asyncio.wait_for(stop.wait(), delay)
            except asyncio.TimeoutError:
                pass
