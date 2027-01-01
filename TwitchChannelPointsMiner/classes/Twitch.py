# For documentation on Twitch GraphQL API see:
# https://www.apollographql.com/docs/
# https://github.com/mauricew/twitch-graphql-api
# Full list of available methods: https://azr.ivr.fi/schema/query.doc.html (a bit outdated)


import copy
import logging
import os
import random
import re
import string
import time
import requests
import validators
# import json

from pathlib import Path
from secrets import choice, token_hex
from typing import Dict, Any
# from urllib.parse import quote
# from base64 import urlsafe_b64decode
from datetime import datetime

from TwitchChannelPointsMiner.classes.entities.Campaign import Campaign
from TwitchChannelPointsMiner.classes.entities.CommunityGoal import CommunityGoal
from TwitchChannelPointsMiner.classes.entities.Drop import Drop
from TwitchChannelPointsMiner.classes.Exceptions import (
    StreamerDoesNotExistException,
    StreamerIsOfflineException,
)
from TwitchChannelPointsMiner.classes.Settings import (
    Events,
    FollowersOrder,
    Priority,
    Settings,
)
from TwitchChannelPointsMiner.classes.StreamSegments import StreamSegments
from TwitchChannelPointsMiner.classes.TwitchLogin import TwitchLogin
from TwitchChannelPointsMiner.constants import (
    CLIENT_ID,
    CLIENT_VERSION,
    URL,
    GQLOperations,
)
from TwitchChannelPointsMiner.utils import (
    _millify,
    create_chunks,
    internet_connection_available,
)

logger = logging.getLogger(__name__)

# See __choose_drop_stream
DROP_STALL_SECONDS = 15 * 60
DROP_SKIP_SECONDS = 3 * 60 * 60
# Some drops can be earned again and again: notify each one once a day
CLAIM_NOTICE_SECONDS = 24 * 60 * 60
JsonType = Dict[str, Any]


class Twitch(object):
    __slots__ = [
        "cookies_file",
        "user_agent",
        "twitch_login",
        "running",
        "segments",
        "claim_failures",
        "claimed_drops",
        "claim_notices",
        "drop_session",
        "drop_report_at",
        "focus",
        "drop_progress",
        "drop_stream",
        "drop_stream_since",
        "drop_skips",
        "game_ids",
        "dashboard",
        "campaigns",
        "awarded",
        "device_id",
        # "integrity",
        # "integrity_expire",
        "client_session",
        "client_version",
        "twilight_build_id_pattern",
    ]

    def __init__(self, username, user_agent, password=None):
        cookies_path = os.path.join(Path().absolute(), "cookies")
        Path(cookies_path).mkdir(parents=True, exist_ok=True)
        self.cookies_file = os.path.join(cookies_path, f"{username}.pkl")
        self.user_agent = user_agent
        self.device_id = "".join(
            choice(string.ascii_letters + string.digits) for _ in range(32)
        )
        self.twitch_login = TwitchLogin(
            CLIENT_ID, self.device_id, username, self.user_agent, password=password
        )
        self.running = True
        self.segments = {}  # A StreamSegments for each watched stream
        self.claim_failures = set()
        # Twitch may list a claimed drop as not claimed: don't claim it again
        self.claimed_drops = set()
        self.claim_notices = {}  # The last notification for each drop
        # What Twitch is counting now: drop_id, minutes, required, channel_id
        self.drop_session = None
        self.drop_report_at = 0
        # While this streamer is live, it's the only one to watch
        self.focus = None
        # The drops of the inventory by id, see __track_progress
        self.drop_progress = {}
        # The stream chosen for the drops: (username, broadcast_id), and since when
        # it's watched without any progress
        self.drop_stream = None
        self.drop_stream_since = 0
        self.drop_skips = {}  # Streams without progress, and when it was noticed
        # Games mode: the drops of only these games, by priority. None if it's off
        self.game_ids = None
        self.dashboard = None  # The active campaigns, None until Twitch lists them
        self.campaigns = []  # The ones with drops still to claim
        self.awarded = {}  # Benefit id: when it was received
        # self.integrity = None
        # self.integrity_expire = 0
        self.client_session = token_hex(16)
        self.client_version = CLIENT_VERSION
        self.twilight_build_id_pattern = re.compile(
            r'window\.__twilightBuildID\s*=\s*"([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})"'
        )

    def login(self):
        if self.twitch_login.cookies:
            # The token was provided by the hosted bot, never write it on disk
            self.twitch_login.set_token(self.twitch_login.get_auth_token())
            return

        if not os.path.isfile(self.cookies_file):
            if self.twitch_login.login_flow():
                self.twitch_login.save_cookies(self.cookies_file)
        else:
            self.twitch_login.load_cookies(self.cookies_file)
            self.twitch_login.set_token(self.twitch_login.get_auth_token())

    # === STREAMER / STREAM / INFO === #
    def update_stream(self, streamer):
        if streamer.stream.update_required() is True:
            stream_info = self.get_stream_info(streamer)
            if stream_info is not None:
                streamer.stream.update(
                    broadcast_id=stream_info["stream"]["id"],
                    title=stream_info["broadcastSettings"]["title"],
                    game=stream_info["broadcastSettings"]["game"],
                    tags=stream_info["stream"]["tags"],
                    viewers_count=stream_info["stream"]["viewersCount"],
                )

                event_properties = {
                    "channel_id": streamer.channel_id,
                    "broadcast_id": streamer.stream.broadcast_id,
                    "player": "site",
                    "user_id": self.twitch_login.get_user_id(),
                    "live": True,
                    "channel": streamer.username,
                }

                if (
                    streamer.stream.game_name() is not None
                    and streamer.stream.game_id() is not None
                    and streamer.settings.claim_drops is True
                ):
                    event_properties["game"] = streamer.stream.game_name()
                    event_properties["game_id"] = streamer.stream.game_id()
                    # Update also the campaigns_ids so we are sure to tracking the correct campaign
                    streamer.stream.campaigns_ids = (
                        self.__get_campaign_ids_from_streamer(streamer)
                    )

                streamer.stream.payload = [
                    {"event": "minute-watched", "properties": event_properties}
                ]

    def get_spade_url(self, streamer):
        try:
            # fixes AttributeError: 'NoneType' object has no attribute 'group'
            # headers = {"User-Agent": self.user_agent}
            from TwitchChannelPointsMiner.constants import USER_AGENTS

            headers = {"User-Agent": USER_AGENTS["Linux"]["FIREFOX"]}

            main_page_request = requests.get(
                streamer.streamer_url, headers=headers)
            response = main_page_request.text
            # logger.info(response)
            regex_settings = "(https://static.twitchcdn.net/config/settings.*?js|https://assets.twitch.tv/config/settings.*?.js)"
            settings_url = re.search(regex_settings, response).group(1)

            settings_request = requests.get(settings_url, headers=headers)
            response = settings_request.text
            regex_spade = '"spade_url":"(.*?)"'
            streamer.stream.spade_url = re.search(
                regex_spade, response).group(1)
        except requests.exceptions.RequestException as e:
            logger.error(
                f"Something went wrong during extraction of 'spade_url': {e}")

    def get_broadcast_id(self, streamer):
        json_data = copy.deepcopy(GQLOperations.WithIsStreamLiveQuery)
        json_data["variables"] = {"id": streamer.channel_id}
        response = self.post_gql_request(json_data)
        if response != {}:
            stream = response["data"]["user"]["stream"]
            if stream is not None:
                return stream["id"]
            else:
                raise StreamerIsOfflineException

    def get_stream_info(self, streamer):
        json_data = copy.deepcopy(
            GQLOperations.VideoPlayerStreamInfoOverlayChannel)
        json_data["variables"] = {"channel": streamer.username}
        response = self.post_gql_request(json_data)
        if response != {}:
            if response["data"]["user"]["stream"] is None:
                raise StreamerIsOfflineException
            else:
                return response["data"]["user"]

    def check_streamer_online(self, streamer):
        if time.time() < streamer.offline_at + 60:
            return

        if streamer.is_online is False:
            try:
                self.get_spade_url(streamer)
                self.update_stream(streamer)
            except StreamerIsOfflineException:
                streamer.set_offline()
            else:
                streamer.set_online()
        else:
            try:
                self.update_stream(streamer)
            except StreamerIsOfflineException:
                streamer.set_offline()

    def get_channel_id(self, streamer_username):
        json_data = copy.deepcopy(GQLOperations.GetIDFromLogin)
        json_data["variables"]["login"] = streamer_username
        json_response = self.post_gql_request(json_data)
        if (
            "data" not in json_response
            or "user" not in json_response["data"]
            or json_response["data"]["user"] is None
        ):
            raise StreamerDoesNotExistException
        else:
            return json_response["data"]["user"]["id"]

    def get_followers(
        self, limit: int = 100, order: FollowersOrder = FollowersOrder.ASC
    ):
        json_data = copy.deepcopy(GQLOperations.ChannelFollows)
        json_data["variables"] = {"limit": limit, "order": str(order)}
        has_next = True
        last_cursor = ""
        follows = []
        while has_next is True:
            json_data["variables"]["cursor"] = last_cursor
            json_response = self.post_gql_request(json_data)
            try:
                follows_response = json_response["data"]["user"]["follows"]
                last_cursor = None
                for f in follows_response["edges"]:
                    follows.append(f["node"]["login"].lower())
                    last_cursor = f["cursor"]

                has_next = follows_response["pageInfo"]["hasNextPage"]
            except KeyError:
                return []
        return follows

    def update_raid(self, streamer, raid):
        if streamer.raid != raid:
            streamer.raid = raid
            json_data = copy.deepcopy(GQLOperations.JoinRaid)
            json_data["variables"] = {"input": {"raidID": raid.raid_id}}
            self.post_gql_request(json_data)

            logger.info(
                f"Joining raid from {streamer} to {raid.target_login}!",
                extra={"emoji": ":performing_arts:",
                       "event": Events.JOIN_RAID},
            )

    def viewer_is_mod(self, streamer):
        json_data = copy.deepcopy(GQLOperations.ModViewChannelQuery)
        json_data["variables"] = {"channelLogin": streamer.username}
        response = self.post_gql_request(json_data)
        try:
            streamer.viewer_is_mod = response["data"]["user"]["self"]["isModerator"]
        except (ValueError, KeyError):
            streamer.viewer_is_mod = False

    # === 'GLOBALS' METHODS === #
    # Create chunk of sleep of speed-up the break loop after CTRL+C
    def __chuncked_sleep(self, seconds, chunk_size=3):
        sleep_time = max(seconds, 0) / chunk_size
        for i in range(0, chunk_size):
            time.sleep(sleep_time)
            if self.running is False:
                break

    def __check_connection_handler(self, chunk_size):
        # The success rate It's very hight usually. Why we have failed?
        # Check internet connection ...
        while internet_connection_available() is False:
            random_sleep = random.randint(1, 3)
            logger.warning(
                f"No internet connection available! Retry after {random_sleep}m"
            )
            self.__chuncked_sleep(random_sleep * 60, chunk_size=chunk_size)

    def post_gql_request(self, json_data):
        try:
            response = requests.post(
                GQLOperations.url,
                json=json_data,
                headers={
                    "Authorization": f"OAuth {self.twitch_login.get_auth_token()}",
                    "Client-Id": CLIENT_ID,
                    # "Client-Integrity": self.post_integrity(),
                    "Client-Session-Id": self.client_session,
                    "Client-Version": self.update_client_version(),
                    "User-Agent": self.user_agent,
                    "X-Device-Id": self.device_id,
                },
            )
            logger.debug(
                f"Data: {json_data}, Status code: {response.status_code}, Content: {response.text}"
            )
            return response.json()
        except requests.exceptions.RequestException as e:
            logger.error(
                f"Error with GQLOperations ({json_data['operationName']}): {e}"
            )
            return {}

    # Request for Integrity Token
    # Twitch needs Authorization, Client-Id, X-Device-Id to generate JWT which is used for authorize gql requests
    # Regenerate Integrity Token 5 minutes before expire
    """def post_integrity(self):
        if (
            self.integrity_expire - datetime.now().timestamp() * 1000 > 5 * 60 * 1000
            and self.integrity is not None
        ):
            return self.integrity
        try:
            response = requests.post(
                GQLOperations.integrity_url,
                json={},
                headers={
                    "Authorization": f"OAuth {self.twitch_login.get_auth_token()}",
                    "Client-Id": CLIENT_ID,
                    "Client-Session-Id": self.client_session,
                    "Client-Version": self.update_client_version(),
                    "User-Agent": self.user_agent,
                    "X-Device-Id": self.device_id,
                },
            )
            logger.debug(
                f"Data: [], Status code: {response.status_code}, Content: {response.text}"
            )
            self.integrity = response.json().get("token", None)
            # logger.info(f"integrity: {self.integrity}")

            if self.isBadBot(self.integrity) is True:
                logger.info(
                    "Uh-oh, Twitch has detected this miner as a \"Bad Bot\". Don't worry.")

            self.integrity_expire = response.json().get("expiration", 0)
            # logger.info(f"integrity_expire: {self.integrity_expire}")
            return self.integrity
        except requests.exceptions.RequestException as e:
            logger.error(f"Error with post_integrity: {e}")
            return self.integrity

    # verify the integrity token's contents for the "is_bad_bot" flag
    def isBadBot(self, integrity):
        stripped_token: str = self.integrity.split('.')[2] + "=="
        messy_json: str = urlsafe_b64decode(
            stripped_token.encode()).decode(errors="ignore")
        match = re.search(r'(.+)(?<="}).+$', messy_json)
        if match is None:
            # raise MinerException("Unable to parse the integrity token")
            logger.info("Unable to parse the integrity token. Don't worry.")
            return
        decoded_header = json.loads(match.group(1))
        # logger.info(f"decoded_header: {decoded_header}")
        if decoded_header.get("is_bad_bot", "false") != "false":
            return True
        else:
            return False"""

    def update_client_version(self):
        try:
            response = requests.get(URL)
            if response.status_code != 200:
                logger.debug(
                    f"Error with update_client_version: {response.status_code}"
                )
                return self.client_version
            matcher = re.search(self.twilight_build_id_pattern, response.text)
            if not matcher:
                logger.debug("Error with update_client_version: no match")
                return self.client_version
            self.client_version = matcher.group(1)
            logger.debug(f"Client version: {self.client_version}")
            return self.client_version
        except requests.exceptions.RequestException as e:
            logger.error(f"Error with update_client_version: {e}")
            return self.client_version

    def __get_playback_token(self, login):
        """The signature and the value to read the playlist of a stream, or None"""
        json_data = copy.deepcopy(GQLOperations.PlaybackAccessToken)
        json_data["variables"] = {
            "login": login,
            "isLive": True,
            "isVod": False,
            "vodID": "",
            "playerType": "site",
            "platform": "web",
        }
        try:
            response = self.post_gql_request(json_data)
            token = response["data"]["streamPlaybackAccessToken"]
            if token["signature"] and token["value"]:
                return token["signature"], token["value"]
            logger.error(f"Missing playback token for {login}")
        except (KeyError, TypeError, ValueError) as e:
            logger.error(f"Can't get the playback token of {login}: {type(e).__name__}")
        return None

    def __watch_last_segment(self, streamer):
        """Request the newest segment of a stream, enough for the channel points"""
        token = self.__get_playback_token(streamer.username)
        if token is None:
            return False
        signature, value = token

        # Construct the URL for the broadcast qualities
        RequestBroadcastQualitiesURL = f"https://usher.ttvnw.net/api/channel/hls/{streamer.username}.m3u8?sig={signature}&token={value}"

        # Get list of video qualities
        responseBroadcastQualities = requests.get(
            RequestBroadcastQualitiesURL,
            headers={"User-Agent": self.user_agent},
            timeout=20,
        )  # timeout=60
        logger.debug(
            f"Send RequestBroadcastQualitiesURL request for {streamer} - Status code: {responseBroadcastQualities.status_code}"
        )
        if responseBroadcastQualities.status_code != 200:
            return False
        BroadcastQualities = responseBroadcastQualities.text

        # Just takes the last line, which should be the URL for the lowest quality
        BroadcastLowestQualityURL = BroadcastQualities.split(
            "\n")[-1]
        if not validators.url(BroadcastLowestQualityURL):
            return False

        # Get list of video URLs
        responseStreamURLList = requests.get(
            BroadcastLowestQualityURL,
            headers={"User-Agent": self.user_agent},
            timeout=20,
        )  # timeout=60
        logger.debug(
            f"Send BroadcastLowestQualityURL request for {streamer} - Status code: {responseStreamURLList.status_code}"
        )
        if responseStreamURLList.status_code != 200:
            return False
        StreamURLList = responseStreamURLList.text

        # Just takes the last line, which should be the URL for the lowest quality
        StreamLowestQualityURL = StreamURLList.split("\n")[-2]
        if not validators.url(StreamLowestQualityURL):
            return False

        # Perform a HEAD request to simulate watching the stream
        responseStreamLowestQualityURL = requests.head(
            StreamLowestQualityURL,
            headers={"User-Agent": self.user_agent},
            timeout=20,
        )  # timeout=60
        logger.debug(
            f"Send StreamLowestQualityURL request for {streamer} - Status code: {responseStreamLowestQualityURL.status_code}"
        )
        if responseStreamLowestQualityURL.status_code != 200:
            return False
        return True

    def __drops_left(self, streamer):
        """0: there are drops to earn, 1: maybe, None: no"""
        stream = streamer.stream
        if any(
            drop.minutes_required > drop.current_minutes_watched
            for campaign in stream.campaigns
            for drop in campaign.drops
        ):
            return 0
        # Twitch doesn't always list the drops of a channel: use also the inventory
        if any(
            drop["game_id"] is not None
            and drop["game_id"] == str(stream.game_id())
            and (drop["channels"] is None or str(streamer.channel_id) in drop["channels"])
            and not (drop["claimed"] or drop["ended"])
            and drop["minutes"] < drop["required"]
            for drop in self.drop_progress.values()
        ):
            return 0
        # Not started yet, or already claimed: it's tried for some minutes
        if stream.campaigns_ids != [] or "drops" in (stream.title or "").lower():
            return 1
        return None

    def __choose_drop_stream(self, streamers, streamers_index):
        """The stream to watch for the drops: Twitch counts them on one at a time.

        First the ones with drops surely to earn, then the possible ones, by the order
        of the list. A stream without progress for 15 minutes leaves the place to the
        next one: its drops are claimed, or they can't be earned there.
        """
        now = time.time()
        self.drop_skips = {
            stream: skipped_at
            for stream, skipped_at in self.drop_skips.items()
            if now - skipped_at < DROP_SKIP_SECONDS
        }
        if self.drop_stream is not None:
            current = next(
                (
                    streamers[i]
                    for i in streamers_index
                    if (streamers[i].username, streamers[i].stream.broadcast_id)
                    == self.drop_stream
                ),
                None,
            )
            if current is not None:
                last_progress = max(
                    [
                        drop["increased_at"]
                        for drop in self.drop_progress.values()
                        if drop["game_id"] == str(current.stream.game_id())
                    ],
                    default=0,
                )
                self.drop_stream_since = max(self.drop_stream_since, last_progress)
                if now - self.drop_stream_since > DROP_STALL_SECONDS:
                    logger.info(
                        f"No drop is going up on {current.username}: trying the next stream",
                        extra={"emoji": ":package:"},
                    )
                    self.drop_skips[self.drop_stream] = now

        choices = []
        for index in streamers_index:
            streamer = streamers[index]
            if (
                streamer.settings.claim_drops is not True
                or (streamer.username, streamer.stream.broadcast_id) in self.drop_skips
            ):
                continue
            drops_left = self.__drops_left(streamer)
            if self.game_ids is not None:
                game_id = str(streamer.stream.game_id())
                if game_id not in self.game_ids or not self.channel_allowed(
                    game_id, streamer.channel_id
                ):
                    continue
                # Twitch said that the drops are enabled, or that the game has them
                rank = (
                    self.game_ids.index(game_id),
                    1 if drops_left is None else drops_left,
                    streamer.temporary,
                )
            elif drops_left is not None and streamer.temporary is False:
                rank = (drops_left,)
            else:
                continue
            choices.append((rank, streamer.order, index))
        return min(choices)[2] if choices else None

    # === GAMES MODE, see hosted/games.py === #
    def gql(self, operation, variables):
        return self.__drops_request(operation, variables)

    def active_games(self) -> list:
        """(id, name) of the games with an active campaign, if Twitch lists them"""
        games = {}
        for campaign in self.dashboard or []:
            game = campaign.get("game") or {}
            name = game.get("displayName") or game.get("name")
            if game.get("id") and name:
                games[str(game["id"])] = name
        return list(games.items())

    def __campaigns_to_earn(self, game_id) -> list:
        return [
            campaign
            for campaign in self.campaigns
            if str((campaign.game or {}).get("id")) == game_id
            and any(
                drop.minutes_required > drop.current_minutes_watched
                for drop in campaign.drops
            )
        ]

    def game_has_drops(self, game_id):
        """True, False, or None if Twitch doesn't tell"""
        if self.__campaigns_to_earn(game_id):
            return True
        progress = [
            drop
            for drop in self.drop_progress.values()
            if drop["game_id"] == game_id and not drop["ended"]
        ]
        if any(
            not drop["claimed"] and drop["minutes"] < drop["required"]
            for drop in progress
        ):
            return True
        # With the list of the campaigns the answer is sure
        return False if self.dashboard else None

    def channel_allowed(self, game_id, channel_id) -> bool:
        """Some campaigns count only on the channels chosen by the game"""
        campaigns = self.__campaigns_to_earn(game_id)
        return not campaigns or any(
            not campaign.channels
            or str(channel_id) in [str(channel) for channel in campaign.channels]
            for campaign in campaigns
        )

    def last_drop_progress(self, game_id):
        return max(
            [
                drop["increased_at"]
                for drop in self.drop_progress.values()
                if drop["game_id"] == game_id
            ],
            default=0,
        )

    def __set_drop_stream(self, streamer):
        stream = (streamer.username, streamer.stream.broadcast_id) if streamer else None
        if stream != self.drop_stream:
            self.drop_stream = stream
            self.drop_stream_since = time.time()

    def __watch_all_segments(self, streamer):
        if streamer.username not in self.segments:
            self.segments[streamer.username] = StreamSegments(
                self.__get_playback_token, self.user_agent
            )
        return self.segments[streamer.username].watch(
            streamer.username, streamer.stream.broadcast_id
        )

    def __check_drop_session(self, streamers):
        """Ask Twitch which drop is counting: the only proof that it works"""
        session = None
        for streamer in streamers:
            response = self.__drops_request(
                GQLOperations.DropCurrentSessionContext,
                {"channelID": str(streamer.channel_id), "channelLogin": ""},
            )
            try:
                data = response["data"]["currentUser"]["dropCurrentSession"]
                if data is not None:
                    session = {
                        "drop_id": data.get("dropID"),
                        "minutes": data.get("currentMinutesWatched") or 0,
                        "required": data.get("requiredMinutesWatched") or 0,
                        "channel_id": str((data.get("channel") or {}).get("id") or ""),
                    }
                    break
            except (KeyError, TypeError, AttributeError):
                self.__report_errors("the current drop", response)
        self.drop_session = session

        if time.time() - self.drop_report_at >= 600:
            self.drop_report_at = time.time()
            watched = ", ".join(
                f"{s.username} ({self.segments[s.username].accepted if s.username in self.segments else 0} segments, "
                f"{len(s.stream.campaigns_ids)} campaigns, {len(s.stream.campaigns)} to claim)"
                for s in streamers
            )
            counted = (
                f"{session['minutes']}/{session['required']} min"
                if session is not None
                else "nothing"
            )
            logger.info(f"Drops check: watching {watched}. Twitch is counting: {counted}")

    def send_minute_watched_events(self, streamers, priority, chunk_size=3):
        last_drop_check = time.time()
        while self.running:
            try:
                streamers_index = [
                    i
                    for i in range(0, len(streamers))
                    if streamers[i].is_online is True
                    and (
                        streamers[i].online_at == 0
                        or (time.time() - streamers[i].online_at) > 30
                    )
                ]
                # Stable sort: the position in the list is kept for the same order
                streamers_index.sort(key=lambda i: streamers[i].order)

                for index in streamers_index:
                    # The temporary ones have no other notice when they go offline
                    max_minutes = 2 if streamers[index].temporary is True else 10
                    if (streamers[index].stream.update_elapsed() / 60) > max_minutes:
                        # Why this user It's currently online but the last updated was more than 10minutes ago?
                        # Please perform a manually update and check if the user it's online
                        self.check_streamer_online(streamers[index])

                """
                Twitch has a limit - you can't watch more than 2 channels at one time.
                We'll take the first two streamers from the final list as they have the highest priority.
                """
                max_watch_amount = 2
                streamers_watching = set()
                drop_choice = self.__choose_drop_stream(streamers, streamers_index)
                # The other place is only for the list of the user
                streamers_index = [
                    i for i in streamers_index if streamers[i].temporary is False
                ]

                def remaining_watch_amount():
                    return max_watch_amount - len(streamers_watching)

                for prior in priority:
                    if remaining_watch_amount() <= 0:
                        break

                    if prior == Priority.ORDER:
                        # Get the first 2 items, they are already in order
                        streamers_watching.update(streamers_index[:remaining_watch_amount()])

                    elif prior in [Priority.POINTS_ASCENDING, Priority.POINTS_DESCENDING]:
                        items = [
                            {
                                "points": streamers[index].channel_points,
                                "index": index
                            }
                            for index in streamers_index
                        ]
                        items = sorted(
                            items,
                            key=lambda x: x["points"],
                            reverse=(
                                True if prior == Priority.POINTS_DESCENDING else False
                            ),
                        )
                        streamers_watching.update([item["index"] for item in items][:remaining_watch_amount()])

                    elif prior == Priority.STREAK:
                        """
                        Check if we need need to change priority based on watch streak
                        Viewers receive points for returning for x consecutive streams.
                        Each stream must be at least 10 minutes long and it must have been at least 30 minutes since the last stream ended.
                        Watch at least 6m for get the +10
                        """
                        for index in streamers_index:
                            if (
                                streamers[index].settings.watch_streak is True
                                and streamers[index].stream.watch_streak_missing is True
                                and (
                                    streamers[index].offline_at == 0
                                    or (
                                        (time.time() -
                                         streamers[index].offline_at)
                                        // 60
                                    )
                                    > 30
                                )
                                # fix #425
                                and streamers[index].stream.minute_watched < 7
                            ):
                                streamers_watching.add(index)
                                if remaining_watch_amount() <= 0:
                                    break

                    elif prior == Priority.DROPS:
                        # Only one, the other place is for the points
                        if drop_choice is not None:
                            streamers_watching.add(drop_choice)

                    elif prior == Priority.SUBSCRIBED:
                        streamers_with_multiplier = [
                            index
                            for index in streamers_index
                            if streamers[index].viewer_has_points_multiplier()
                        ]
                        streamers_with_multiplier = sorted(
                            streamers_with_multiplier,
                            key=lambda x: streamers[x].total_points_multiplier(
                            ),
                            reverse=True,
                        )
                        streamers_watching.update(streamers_with_multiplier[:remaining_watch_amount()])

                streamers_watching = list(streamers_watching)[:max_watch_amount]
                focused = [
                    index
                    for index in streamers_index
                    if streamers[index].username == self.focus
                ]
                if focused:
                    streamers_watching = focused
                    drop_choice = focused[0]

                if drop_choice in streamers_watching:
                    self.__set_drop_stream(None if focused else streamers[drop_choice])
                    drop_streams = {drop_choice}
                else:
                    # Unknown: watch all in full, Twitch may count one of them
                    self.__set_drop_stream(None)
                    drop_streams = {
                        i
                        for i in streamers_watching
                        if streamers[i].settings.claim_drops is True
                        and self.game_ids is None
                    }
                watched_names = {streamers[i].username for i in drop_streams}
                for name in [n for n in self.segments if n not in watched_names]:
                    del self.segments[name]
                for index in streamers_watching:
                    # next_iteration = time.time() + 60 / len(streamers_watching)
                    next_iteration = time.time() + 20 / len(streamers_watching)

                    try:
                        streamer = streamers[index]
                        if not (
                            index in drop_streams
                            and self.__watch_all_segments(streamer)
                        ) and not self.__watch_last_segment(streamer):
                            continue

                        response = requests.post(
                            streamers[index].stream.spade_url,
                            data=streamers[index].stream.encode_payload(),
                            headers={"User-Agent": self.user_agent},
                            # timeout=60,
                            timeout=20,
                        )
                        logger.debug(
                            f"Send minute watched request for {streamers[index]} - Status code: {response.status_code}"
                        )
                        if response.status_code == 204:
                            streamers[index].stream.update_minute_watched()

                            """
                            Remember, you can only earn progress towards a time-based Drop on one participating channel at a time.  [ ! ! ! ]
                            You can also check your progress towards Drops within a campaign anytime by viewing the Drops Inventory.
                            For time-based Drops, if you are unable to claim the Drop in time, you will be able to claim it from the inventory page until the Drops campaign ends.
                            """

                            for campaign in streamers[index].stream.campaigns:
                                for drop in campaign.drops:
                                    # We could add .has_preconditions_met condition inside is_printable
                                    if (
                                        drop.has_preconditions_met is not False
                                        and drop.is_printable is True
                                    ):
                                        drop_messages = [
                                            f"{streamers[index]} is streaming {streamers[index].stream}",
                                            f"Campaign: {campaign}",
                                            f"Drop: {drop}",
                                            f"{drop.progress_bar()}",
                                        ]
                                        for single_line in drop_messages:
                                            logger.info(
                                                single_line,
                                                extra={
                                                    "event": Events.DROP_STATUS,
                                                    "skip_telegram": True,
                                                    "skip_discord": True,
                                                    "skip_webhook": True,
                                                    "skip_matrix": True,
                                                    "skip_gotify": True
                                                },
                                            )

                                        if Settings.logger.telegram is not None:
                                            Settings.logger.telegram.send(
                                                "\n".join(drop_messages),
                                                Events.DROP_STATUS,
                                            )

                                        if Settings.logger.discord is not None:
                                            Settings.logger.discord.send(
                                                "\n".join(drop_messages),
                                                Events.DROP_STATUS,
                                            )
                                        if Settings.logger.webhook is not None:
                                            Settings.logger.webhook.send(
                                                "\n".join(drop_messages),
                                                Events.DROP_STATUS,
                                            )
                                        if Settings.logger.gotify is not None:
                                            Settings.logger.gotify.send(
                                                "\n".join(drop_messages),
                                                Events.DROP_STATUS,
                                            )

                    except requests.exceptions.ConnectionError as e:
                        logger.error(
                            f"Error while trying to send minute watched: {e}")
                        self.__check_connection_handler(chunk_size)
                    except requests.exceptions.Timeout as e:
                        logger.error(
                            f"Error while trying to send minute watched: {e}")
                    finally:
                        # Also after an error, don't flood Twitch with requests
                        self.__chuncked_sleep(
                            next_iteration - time.time(), chunk_size=chunk_size
                        )

                if drop_streams and time.time() - last_drop_check >= 60:
                    last_drop_check = time.time()
                    self.__check_drop_session(
                        [streamers[index] for index in sorted(drop_streams)]
                    )
                elif not drop_streams:
                    self.drop_session = None

                if streamers_watching == []:
                    # self.__chuncked_sleep(60, chunk_size=chunk_size)
                    self.__chuncked_sleep(20, chunk_size=chunk_size)
            except Exception:
                logger.error(
                    "Exception raised in send minute watched", exc_info=True)

    # === CHANNEL POINTS / PREDICTION === #
    # Load the amount of current points for a channel, check if a bonus is available
    def load_channel_points_context(self, streamer):
        json_data = copy.deepcopy(GQLOperations.ChannelPointsContext)
        json_data["variables"] = {"channelLogin": streamer.username}

        response = self.post_gql_request(json_data)
        if response != {}:
            if "data" not in response or response["data"] is None:
                logger.warning(f"Invalid response from load_channel_points_context for {streamer.username}: {response}")
                return
            if response["data"]["community"] is None:
                raise StreamerDoesNotExistException
            channel = response["data"]["community"]["channel"]
            community_points = channel["self"]["communityPoints"]
            streamer.channel_points = community_points["balance"]
            streamer.activeMultipliers = community_points["activeMultipliers"]

            if streamer.settings.community_goals is True:
                streamer.community_goals = {
                    goal["id"]: CommunityGoal.from_gql(goal)
                    for goal in channel["communityPointsSettings"]["goals"]
                }

            if community_points["availableClaim"] is not None:
                self.claim_bonus(
                    streamer, community_points["availableClaim"]["id"])

            if streamer.settings.community_goals is True:
                self.contribute_to_community_goals(streamer)

            if streamer.settings.community_goals is True:
                self.contribute_to_community_goals(streamer)

    def make_predictions(self, event):
        # Removed while waiting to place the bet
        if event.streamer.removed is True:
            return

        decision = event.bet.calculate(event.streamer.channel_points)
        # selector_index = 0 if decision["choice"] == "A" else 1

        logger.info(
            f"Going to complete bet for {event}",
            extra={
                "emoji": ":four_leaf_clover:",
                "event": Events.BET_GENERAL,
            },
        )
        if event.status == "ACTIVE":
            skip, compared_value = event.bet.skip()
            if skip is True:
                logger.info(
                    f"Skip betting for the event {event}",
                    extra={
                        "emoji": ":pushpin:",
                        "event": Events.BET_FILTERS,
                    },
                )
                logger.info(
                    f"Skip settings {event.bet.settings.filter_condition}, current value is: {compared_value}",
                    extra={
                        "emoji": ":pushpin:",
                        "event": Events.BET_FILTERS,
                    },
                )
            else:
                if decision["amount"] >= 10:
                    logger.info(
                        # f"Place {_millify(decision['amount'])} channel points on: {event.bet.get_outcome(selector_index)}",
                        f"Place {_millify(decision['amount'])} channel points on: {event.bet.get_outcome(decision['choice'])}",
                        extra={
                            "emoji": ":four_leaf_clover:",
                            "event": Events.BET_GENERAL,
                        },
                    )

                    json_data = copy.deepcopy(GQLOperations.MakePrediction)
                    json_data["variables"] = {
                        "input": {
                            "eventID": event.event_id,
                            "outcomeID": decision["id"],
                            "points": decision["amount"],
                            "transactionID": token_hex(16),
                        }
                    }
                    response = self.post_gql_request(json_data)
                    if (
                        "data" in response
                        and "makePrediction" in response["data"]
                        and "error" in response["data"]["makePrediction"]
                        and response["data"]["makePrediction"]["error"] is not None
                    ):
                        error_code = response["data"]["makePrediction"]["error"]["code"]
                        logger.error(
                            f"Failed to place bet, error: {error_code}",
                            extra={
                                "emoji": ":four_leaf_clover:",
                                "event": Events.BET_FAILED,
                            },
                        )
                else:
                    logger.info(
                        f"Bet won't be placed as the amount {_millify(decision['amount'])} is less than the minimum required 10",
                        extra={
                            "emoji": ":four_leaf_clover:",
                            "event": Events.BET_GENERAL,
                        },
                    )
        else:
            logger.info(
                f"Oh no! The event is not active anymore! Current status: {event.status}",
                extra={
                    "emoji": ":disappointed_relieved:",
                    "event": Events.BET_FAILED,
                },
            )

    def claim_bonus(self, streamer, claim_id):
        if Settings.logger.less is False:
            logger.info(
                f"Claiming the bonus for {streamer}!",
                extra={"emoji": ":gift:", "event": Events.BONUS_CLAIM},
            )

        json_data = copy.deepcopy(GQLOperations.ClaimCommunityPoints)
        json_data["variables"] = {
            "input": {"channelID": streamer.channel_id, "claimID": claim_id}
        }
        self.post_gql_request(json_data)

    # === MOMENTS === #
    def claim_moment(self, streamer, moment_id):
        if Settings.logger.less is False:
            logger.info(
                f"Claiming the moment for {streamer}!",
                extra={"emoji": ":video_camera:",
                       "event": Events.MOMENT_CLAIM},
            )

        json_data = copy.deepcopy(GQLOperations.CommunityMomentCallout_Claim)
        json_data["variables"] = {"input": {"momentID": moment_id}}
        self.post_gql_request(json_data)

    # === CAMPAIGNS / DROPS / INVENTORY === #
    def __drops_request(self, operation, variables=None):
        """A request with its hash or, if Twitch retired the hash, with its text"""
        json_data = copy.deepcopy(operation)
        if variables is not None:
            json_data["variables"] = variables
        response = self.post_gql_request(json_data)
        errors = response.get("errors") if isinstance(response, dict) else None
        text = GQLOperations.query_texts.get(operation["operationName"])
        if text is not None and "PersistedQueryNotFound" in str(errors):
            response = self.post_gql_request(
                {
                    "operationName": operation["operationName"],
                    "variables": json_data.get("variables", {}),
                    "query": text,
                }
            )
        return response

    def __get_campaign_ids_from_streamer(self, streamer):
        variables = {"channelID": str(streamer.channel_id)}
        response = self.__drops_request(
            GQLOperations.DropChannelCampaignsProgress, variables
        )
        try:
            campaigns = response["data"]["channelDropCampaignsProgress"]
            if campaigns is not None:
                return [campaign["id"] for campaign in campaigns]
        except (KeyError, TypeError):
            pass  # Use the other list

        response = self.__drops_request(
            GQLOperations.DropsHighlightService_AvailableDrops, variables
        )
        try:
            campaigns = response["data"]["channel"]["viewerDropCampaigns"] or []
            return [campaign["id"] for campaign in campaigns]
        except (KeyError, TypeError):
            self.__report_errors("the drops of a channel", response)
            return []

    @staticmethod
    def __report_errors(what, response):
        errors = response.get("errors") if isinstance(response, dict) else None
        if errors:
            logger.warning(
                f"Twitch refused to list {what}: {[e.get('message') for e in errors if isinstance(e, dict)]}"
            )

    def __get_inventory(self):
        response = self.__drops_request(GQLOperations.Inventory)
        try:
            inventory = response["data"]["currentUser"]["inventory"] or {}
        except (ValueError, KeyError, TypeError):
            return {}
        self.__track_progress(inventory)
        return inventory

    def __track_progress(self, inventory):
        """Remember the minutes of each drop, and when they went up"""
        for award in inventory.get("gameEventDrops") or []:
            if award.get("id") and award.get("lastAwardedAt"):
                self.awarded[award["id"]] = award["lastAwardedAt"]
        now = time.time()
        utc_now = datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%S")
        result = {}
        for campaign in inventory.get("dropCampaignsInProgress") or []:
            for drop in campaign.get("timeBasedDrops") or []:
                try:
                    progress = drop["self"]
                    minutes = progress["currentMinutesWatched"] or 0
                    # The minutes of the next reward of the same campaign go up
                    # together: each drop is compared with itself
                    previous = self.drop_progress.get(drop["id"])
                    increased_at = previous["increased_at"] if previous else 0
                    if previous and minutes > previous["minutes"]:
                        increased_at = now
                    claimed = (
                        progress["isClaimed"] is True
                        or progress.get("dropInstanceID") in self.claimed_drops
                    )
                    result[drop["id"]] = {
                        "game": (campaign.get("game") or {}).get("name")
                        or (campaign.get("game") or {}).get("displayName")
                        or "Any stream",
                        "game_id": str(campaign["game"]["id"])
                        if (campaign.get("game") or {}).get("id")
                        else None,
                        "channels": [
                            str(channel["id"])
                            for channel in (campaign.get("allow") or {}).get("channels")
                            or []
                        ]
                        or None,
                        "campaign": campaign.get("name") or "",
                        "name": drop["name"],
                        "minutes": minutes,
                        "required": drop["requiredMinutesWatched"] or 0,
                        "claimed": claimed,
                        "to_claim": None if claimed else progress.get("dropInstanceID"),
                        "linked": (campaign.get("self") or {}).get("isAccountConnected")
                        is not False,
                        "ended": (drop.get("endAt") or "9") < utc_now,
                        "increased_at": increased_at,
                    }
                except (KeyError, TypeError, AttributeError) as e:
                    logger.debug(f"Unknown drop progress {drop}: {e}")
        self.drop_progress = result

    def get_drops(self) -> list:
        """The drops in progress with updated minutes, None if Twitch doesn't answer"""
        if self.__get_inventory() == {}:
            return None
        return self.list_drops()

    def list_drops(self) -> list:
        """The minutes are read every minute: going up means in the last 5"""
        return [
            {**drop, "going_up": time.time() - drop["increased_at"] < 300}
            for drop in self.drop_progress.values()
            if not drop["ended"]
        ]

    def __get_drops_dashboard(self, status=None):
        response = self.__drops_request(GQLOperations.ViewerDropsDashboard)
        user = (response.get("data") or {}).get("currentUser") or {}
        campaigns = user.get("dropCampaigns") or []
        if campaigns == []:
            self.__report_errors("the drop campaigns", response)

        if status is not None:
            campaigns = (
                list(filter(lambda x: x["status"] == status.upper(), campaigns)) or []
            )

        return campaigns

    def __get_campaigns_details(self, campaigns):
        result = []
        chunks = create_chunks(campaigns, 20)
        for chunk in chunks:
            json_data = []
            for campaign in chunk:
                json_data.append(copy.deepcopy(
                    GQLOperations.DropCampaignDetails))
                json_data[-1]["variables"] = {
                    "dropID": campaign["id"],
                    "channelLogin": f"{self.twitch_login.get_user_id()}",
                }

            response = self.post_gql_request(json_data)
            if not isinstance(response, list):
                logger.debug("Unexpected campaigns response format, skipping chunk")
                continue
            for r in response:
                user = (r.get("data") or {}).get("user") or {}
                drop_campaign = user.get("dropCampaign")
                if drop_campaign is not None:
                    result.append(drop_campaign)
        return result

    def __received_drops(self, details) -> set:
        """A completed campaign leaves the inventory: recognize its drops by the rewards"""
        received = set()
        for drop in details["timeBasedDrops"]:
            benefits = [edge["benefit"].get("id") for edge in drop["benefitEdges"]]
            if benefits and all(
                self.awarded.get(benefit, "") >= drop["startAt"] for benefit in benefits
            ):
                received.add(drop["id"])
        return received

    def __load_campaigns(self, campaigns):
        """The details of the active campaigns with drops still to claim"""
        result = []
        for details in self.__get_campaigns_details(campaigns):
            try:
                campaign = Campaign(details)
                received = self.__received_drops(details)
                campaign.drops = [d for d in campaign.drops if d.id not in received]
            except (KeyError, TypeError, ValueError) as e:
                logger.debug(f"Unknown campaign: {type(e).__name__} {e}")
                continue
            campaign.clear_drops()
            if campaign.dt_match is True and campaign.drops != []:
                result.append(campaign)
        return result

    def __sync_campaigns(self, campaigns):
        # We need the inventory only for get the real updated value/progress
        # Get data from inventory and sync current status with streamers.campaigns
        inventory = self.__get_inventory()
        if inventory not in [None, {}] and inventory["dropCampaignsInProgress"] not in [
            None,
            {},
        ]:
            # Iterate all campaigns from dashboard (only active, with working drops)
            # In this array we have also the campaigns never started from us (not in nventory)
            for i in range(len(campaigns)):
                campaigns[i].clear_drops()  # Remove all the claimed drops
                # Iterate all campaigns currently in progress from out inventory
                for progress in inventory["dropCampaignsInProgress"]:
                    if progress["id"] == campaigns[i].id:
                        campaigns[i].in_inventory = True
                        campaigns[i].sync_drops(
                            progress["timeBasedDrops"], self.claim_drop
                        )
                        # Remove all the claimed drops
                        campaigns[i].clear_drops()
                        break
        return campaigns

    def claim_drop(self, drop):
        if drop.drop_instance_id in self.claimed_drops:
            return True

        status = self.__send_claim(drop)
        claimed = status is not None
        if claimed:
            self.claimed_drops.add(drop.drop_instance_id)
            extra = {"emoji": ":package:"}
            now = time.time()
            if (
                status != "DROP_INSTANCE_ALREADY_CLAIMED"
                and now - self.claim_notices.get(drop.id, 0) > CLAIM_NOTICE_SECONDS
            ):
                self.claim_notices[drop.id] = now
                extra["event"] = Events.DROP_CLAIM
            logger.info(f"Claimed {drop} - {status}", extra=extra)
        elif drop.drop_instance_id not in self.claim_failures:
            # It's retried, tell it only once
            self.claim_failures.add(drop.drop_instance_id)
            logger.info(
                f"I couldn't claim {drop}. Check that your game account is linked on Twitch, "
                "or claim it on https://www.twitch.tv/drops/inventory",
                extra={"emoji": ":warning:", "event": Events.DROP_CLAIM},
            )
        return claimed

    def __send_claim(self, drop):
        """The status given by Twitch if the drop is claimed, None if it can't be"""
        json_data = copy.deepcopy(GQLOperations.DropsPage_ClaimDropRewards)
        json_data["variables"] = {
            "input": {"dropInstanceID": drop.drop_instance_id}}
        response = self.post_gql_request(json_data)
        try:
            # response["data"]["claimDropRewards"] can be null and respose["data"]["errors"] != []
            # or response["data"]["claimDropRewards"]["status"] === DROP_INSTANCE_ALREADY_CLAIMED
            if ("claimDropRewards" in response["data"]) and (
                response["data"]["claimDropRewards"] is None
            ):
                return None
            elif ("errors" in response["data"]) and (response["data"]["errors"] != []):
                return None
            elif ("claimDropRewards" in response["data"]) and (
                response["data"]["claimDropRewards"]["status"]
                in ["ELIGIBLE_FOR_ALL", "DROP_INSTANCE_ALREADY_CLAIMED"]
            ):
                return response["data"]["claimDropRewards"]["status"]
            else:
                return None
        except (ValueError, KeyError, TypeError):
            return None

    def claim_all_drops_from_inventory(self):
        inventory = self.__get_inventory()
        if inventory not in [None, {}]:
            if inventory["dropCampaignsInProgress"] not in [None, {}]:
                for campaign in inventory["dropCampaignsInProgress"]:
                    for drop_dict in campaign.get("timeBasedDrops") or []:
                        try:
                            drop = Drop(drop_dict)
                            drop.update(drop_dict["self"])
                        except (KeyError, TypeError, ValueError) as e:
                            # A drop of an unknown type can't block the others
                            logger.debug(f"Unknown drop {drop_dict}: {e}")
                            continue
                        if drop.is_claimable is True:
                            drop.is_claimed = self.claim_drop(drop)
                            time.sleep(random.uniform(5, 10))

    def sync_campaigns(self, streamers, chunk_size=3):
        campaigns_update = 0
        campaigns = []
        known_ids = set()
        active_campaigns = []
        while self.running:
            try:
                # Get update from dashboard each 60minutes
                if (
                    campaigns_update == 0
                    # or ((time.time() - campaigns_update) / 60) > 60
                    # TEMPORARY AUTO DROP CLAIMING FIX
                    # 30 minutes instead of 60 minutes
                    or ((time.time() - campaigns_update) / 30) > 30
                    #####################################
                ):
                    campaigns_update = time.time()

                    # TEMPORARY AUTO DROP CLAIMING FIX
                    self.claim_all_drops_from_inventory()
                    #####################################

                    # Get full details from current ACTIVE campaigns
                    # Use dashboard so we can explore new drops not currently active in our Inventory
                    active_campaigns = self.__get_drops_dashboard(status="ACTIVE")
                    if active_campaigns == []:
                        # Twitch doesn't always give the list, try again in 5
                        # minutes instead of 15
                        campaigns_update -= 600
                    known_ids = {campaign["id"] for campaign in active_campaigns}
                    campaigns = self.__load_campaigns(active_campaigns)

                # The campaigns of the live streamers that are not in the list
                missing_ids = {
                    campaign_id
                    for streamer in streamers
                    if streamer.drops_condition() is True
                    for campaign_id in streamer.stream.campaigns_ids
                } - known_ids
                if missing_ids:
                    known_ids |= missing_ids
                    campaigns += self.__load_campaigns(
                        [{"id": campaign_id} for campaign_id in missing_ids]
                    )

                # Divide et impera :)
                campaigns = self.__sync_campaigns(campaigns)

                self.campaigns = campaigns
                self.dashboard = active_campaigns or None

                # Claim now: the next drop may start only after this one
                if any(
                    drop["to_claim"] and drop["to_claim"] not in self.claim_failures
                    for drop in self.drop_progress.values()
                ):
                    self.claim_all_drops_from_inventory()

                # Check if user It's currently streaming the same game present in campaigns_details
                for i in range(0, len(streamers)):
                    if streamers[i].drops_condition() is True:
                        # yes! The streamer[i] have the drops_tags enabled and we It's currently stream a game with campaign active!
                        # With 'campaigns_ids' we are also sure that this streamer have the campaign active.
                        # yes! The streamer[index] have the drops_tags enabled and we It's currently stream a game with campaign active!
                        streamers[i].stream.campaigns = list(
                            filter(
                                lambda x: x.drops != []
                                and x.id in streamers[i].stream.campaigns_ids,
                                campaigns,
                            )
                        )

            except Exception as e:  # Any other error would stop the drops until the next restart
                logger.error(f"Error while syncing inventory: {type(e).__name__} {e}")
                campaigns = []
                self.__check_connection_handler(chunk_size)

            self.__chuncked_sleep(60, chunk_size=chunk_size)

    def contribute_to_community_goals(self, streamer):
        # Don't bother doing the request if no goal is currently started or in stock
        if any(
            goal.status == "STARTED" and goal.is_in_stock
            for goal in streamer.community_goals.values()
        ):
            json_data = copy.deepcopy(GQLOperations.UserPointsContribution)
            json_data["variables"] = {"channelLogin": streamer.username}
            response = self.post_gql_request(json_data)
            user_goal_contributions = response["data"]["user"]["channel"]["self"][
                "communityPoints"
            ]["goalContributions"]

            logger.debug(
                f"Found {len(user_goal_contributions)} community goals for the current stream"
            )

            for goal_contribution in user_goal_contributions:
                goal_id = goal_contribution["goal"]["id"]
                goal = streamer.community_goals[goal_id]
                if goal is None:
                    # TODO should this trigger a new load context request
                    logger.error(
                        f"Unable to find context data for community goal {goal_id}"
                    )
                else:
                    user_stream_contribution = goal_contribution[
                        "userPointsContributedThisStream"
                    ]
                    user_left_to_contribute = (
                        goal.per_stream_user_maximum_contribution
                        - user_stream_contribution
                    )
                    amount = min(
                        goal.amount_left(),
                        user_left_to_contribute,
                        streamer.channel_points,
                    )
                    if amount > 0:
                        self.contribute_to_community_goal(
                            streamer, goal_id, goal.title, amount
                        )
                    else:
                        logger.debug(
                            f"Not contributing to community goal {goal.title}, user channel points {streamer.channel_points}, user stream contribution {user_stream_contribution}, all users total contribution {goal.points_contributed}"
                        )

    def contribute_to_community_goal(self, streamer, goal_id, title, amount):
        json_data = copy.deepcopy(
            GQLOperations.ContributeCommunityPointsCommunityGoal)
        json_data["variables"] = {
            "input": {
                "amount": amount,
                "channelID": streamer.channel_id,
                "goalID": goal_id,
                "transactionID": token_hex(16),
            }
        }

        response = self.post_gql_request(json_data)

        error = response["data"]["contributeCommunityPointsCommunityGoal"]["error"]
        if error:
            logger.error(
                f"Unable to contribute channel points to community goal '{title}', reason '{error}'"
            )
        else:
            logger.info(
                f"Contributed {amount} channel points to community goal '{title}'"
            )
            streamer.channel_points -= amount
