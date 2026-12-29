import logging
import time
from collections import OrderedDict
from urllib.parse import quote, urljoin

import requests

logger = logging.getLogger(__name__)

PLAYLIST_URL = "https://usher.ttvnw.net/api/channel/hls/{login}.m3u8?sig={sig}&token={token}"
# The playlist has about 30 seconds of video and is read every 20 seconds.
# Don't let a slow connection delay the other stream.
MAX_SECONDS = 9
MAX_SEEN = 256


class StreamSegments(object):
    """Requests every piece of video of a stream, like a player.

    Since October 2026 Twitch counts the watch time for the drops only while all
    the segments are requested: the minute-watched event is not enough. Only the
    headers are requested, the video is not downloaded.
    """

    __slots__ = ["get_token", "session", "stream_id", "playlist", "seen", "accepted"]

    def __init__(self, get_token, user_agent):
        self.get_token = get_token  # login -> (signature, value) or None
        self.session = requests.Session()
        self.session.headers["User-Agent"] = user_agent
        self.stream_id = None
        self.playlist = None
        self.seen = OrderedDict()
        self.accepted = 0  # Since the stream is watched

    @staticmethod
    def parse(text, base_url) -> list:
        lines = [line.strip() for line in text.splitlines()]
        return [
            urljoin(base_url, line)
            for line in lines
            if line != "" and not line.startswith("#")
        ]

    def __find_playlist(self, login):
        token = self.get_token(login)
        if token is None:
            return None
        url = PLAYLIST_URL.format(
            login=quote(login, safe=""),
            sig=quote(token[0], safe=""),
            token=quote(token[1], safe=""),
        )
        response = self.session.get(url, timeout=(5, 10))
        qualities = self.parse(response.text, url) if response.status_code == 200 else []
        # The last one is the lowest quality
        return qualities[-1] if qualities else None

    def __read_playlist(self, login):
        """The segments of the playlist. Its address expires: try a new one"""
        for _ in range(2):
            is_new = self.playlist is None
            if is_new:
                self.playlist = self.__find_playlist(login)
                if self.playlist is None:
                    return []
            response = self.session.get(self.playlist, timeout=(5, 10))
            if response.status_code == 200:
                return self.parse(response.text, self.playlist)
            self.playlist = None
            if is_new:
                break
        return []

    def watch(self, login, broadcast_id) -> bool:
        """Request the new segments, True if Twitch accepted at least one"""
        if self.stream_id != (login, broadcast_id):
            self.stream_id = (login, broadcast_id)
            self.playlist = None
            self.seen.clear()

        started_at = time.monotonic()
        accepted = 0
        try:
            segments = self.__read_playlist(login)
            for segment in segments:
                if segment in self.seen:
                    continue
                if time.monotonic() - started_at > MAX_SECONDS:
                    break
                response = self.session.head(segment, timeout=(3, 5))
                if response.status_code == 200:
                    accepted += 1
                elif response.status_code != 404:  # 404: too old, skip it
                    self.playlist = None
                    break
                self.seen[segment] = True
                if len(self.seen) > MAX_SEEN:
                    self.seen.popitem(last=False)
        except requests.exceptions.RequestException as e:
            logger.debug(f"Error while requesting the segments of {login}: {e}")
            self.playlist = None
        self.accepted += accepted
        logger.debug(f"Requested {accepted} new segments of {login}")
        return accepted > 0
