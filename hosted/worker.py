"""The miner of a single user.

The miner keeps its settings in global variables, so every user has a process.
"""
import logging
import os
import threading
import time

from hosted.stats import record, stats_path

logger = logging.getLogger(__name__)


# The watched streams are reported to Twitch every 20 seconds
WATCHING_SECONDS = 120


def watching(miner):
    """The live streamers, and the streams that Twitch is counting right now"""
    live = [s for s in miner.active_streamers() if s.is_online]
    # The ones found for the games, only if they are used
    live += [
        s
        for s in miner.streamers
        if s.temporary
        and s.is_online
        and time.time() - s.stream.last_watched <= WATCHING_SECONDS
    ]
    result = []
    for streamer in live:
        stream = streamer.stream
        if time.time() - stream.last_watched > WATCHING_SECONDS:
            continue
        drops = sorted(
            (drop for campaign in stream.campaigns for drop in campaign.drops),
            key=lambda drop: drop.minutes_required - drop.current_minutes_watched,
        )
        result.append(
            {
                "name": streamer.username,
                "title": stream.title or "",
                "game": (stream.game or {}).get("displayName") or "",
                "points": streamer.channel_points,
                "found": streamer.temporary,
                "minutes": int(stream.minute_watched),
                "drop": (
                    drops[0].name,
                    drops[0].current_minutes_watched,
                    drops[0].minutes_required,
                )
                if drops
                else None,
            }
        )
    # Twitch tells only one drop, sometimes of a reward for any stream: it proves
    # that the time is counting, the inventory tells for which drops
    counting = {
        "works": miner.twitch.drop_session is not None,
        "drops": [
            (drop["game"], drop["name"], drop["minutes"], drop["required"])
            for drop in miner.twitch.list_drops()
            if drop["going_up"] and not drop["claimed"]
        ],
    }
    return {
        "live": len(live),
        "streams": result,
        "counting": counting,
        "focus": miner.twitch.focus,
        "drop_stream": miner.twitch.drop_stream[0] if miner.twitch.drop_stream else None,
    }


class Bridge:
    """Receives the commands and sends the notifications through a pipe"""

    # Checked by the logger before sending the notifications
    webhook_api = "pipe"

    def __init__(self, conn):
        self.conn = conn
        self.lock = threading.Lock()

    def post(self, message):
        with self.lock:
            self.conn.send(message)

    # Called by the logger, like the Discord webhook
    def send(self, message, event):
        try:
            self.post(("event", str(event), message))
        except OSError:
            pass

    # Called by the miner when it's ready
    def start(self, miner):
        from hosted.games import GameFinder

        games = GameFinder(miner)
        games.start()
        threading.Thread(
            target=self.__listen, args=(miner, games), daemon=True, name="Commands"
        ).start()

    def __listen(self, miner, games):
        commands = {
            "add": miner.add_streamer,
            "remove": miner.remove_streamer,
            "focus": miner.set_focus,
            "watching": lambda: {**watching(miner), "games": games.list()},
            "mode": games.set_mode,
            "game_add": games.add,
            "game_remove": games.remove,
            "game_list": games.list,
            "game_suggestions": games.suggestions,
            "drops": lambda: {"drops": miner.twitch.get_drops()},
            "list": lambda: [
                (s.username, s.is_online, s.channel_points)
                for s in miner.active_streamers()
            ],
        }
        try:
            self.post(("ready",))
            while True:
                request_id, name, args = self.conn.recv()
                try:
                    result = commands[name](*args)
                except Exception:
                    logger.error("Command failed", exc_info=True)
                    result = None
                self.post(("reply", request_id, result))
        except (EOFError, OSError):
            # The bot is gone
            os._exit(0)


def record_points(streamer_class, path):
    """Save the points when the miner updates its history"""
    update_history = streamer_class.update_history

    def update_and_record(self, reason_code, earned, counter=1):
        update_history(self, reason_code, earned, counter)
        try:
            record(path, self.username, reason_code, earned)
        except Exception:
            logger.error("Can't save the stats", exc_info=True)

    streamer_class.update_history = update_and_record


def main(conn, folder, login, twitch_id, token):
    os.makedirs(folder, exist_ok=True)
    os.chdir(folder)

    from TwitchChannelPointsMiner import TwitchChannelPointsMiner
    from TwitchChannelPointsMiner.classes.Chat import ChatPresence
    from TwitchChannelPointsMiner.classes.entities.Streamer import (
        Streamer,
        StreamerSettings,
    )
    from TwitchChannelPointsMiner.classes.Settings import Priority
    from TwitchChannelPointsMiner.logger import LoggerSettings

    record_points(Streamer, stats_path(folder, twitch_id))
    bridge = Bridge(conn)
    miner = TwitchChannelPointsMiner(
        username=login,
        priority=[Priority.DROPS, Priority.STREAK, Priority.ORDER],
        enable_analytics=False,
        logger_settings=LoggerSettings(
            save=False, less=True, console_username=True, emoji=True, discord=bridge
        ),
        streamer_settings=StreamerSettings(
            make_predictions=False,  # Never bet the points of the users
            follow_raid=True,
            claim_drops=True,
            claim_moments=True,
            watch_streak=True,
            community_goals=False,
            chat=ChatPresence.ONLINE,
        ),
        discord_bot=bridge,
    )
    miner.twitch.twitch_login.cookies = [
        {"name": "auth-token", "value": token},
        {"name": "persistent", "value": str(twitch_id)},
    ]
    miner.mine([])
