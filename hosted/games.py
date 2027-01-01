"""Games mode: find live streams with drops for the games chosen by the user.

The streams found are temporary: they are not in the list of the user, they have no
chat and no notifications, and they are only used for the drops.
"""
import logging
import re
import threading
import time

from TwitchChannelPointsMiner.constants import DROP_ID, GQLOperations

logger = logging.getLogger(__name__)

MAX_GAMES = 15
CHECK_SECONDS = 30
# When no stream is found, search again after this time
SEARCH_SECONDS = 5 * 60
# After this number of streams without any progress, leave the game for a while
MAX_TRIES = 3
REST_SECONDS = 3 * 60 * 60


def slugify(name):
    name = re.sub(r"['’]", "", name.lower())
    return re.sub(r"[^a-z0-9]+", "-", name).strip("-")


class GameFinder:
    def __init__(self, miner):
        self.miner = miner
        self.twitch = miner.twitch
        self.lock = threading.Lock()
        self.tries = {}  # game id: streams tried without progress
        self.rests = {}  # game id: when it can be tried again
        self.searches = {}  # game id: last search without results
        self.added_at = {}  # game id: when the last stream was added
        self.status = {}  # game id: what it's doing, for the user

    @property
    def store(self):
        return self.miner.streamer_store

    # === LOOP === #
    def start(self):
        threading.Thread(target=self.__loop, daemon=True, name="Games").start()

    def __loop(self):
        while self.miner.running:
            try:
                self.tick()
            except Exception:
                logger.error("Error while looking for the games", exc_info=True)
            time.sleep(CHECK_SECONDS)

    def tick(self):
        with self.lock:
            self.__tick()

    def __tick(self):
        if self.store.mode != "games":
            self.twitch.game_ids = None
            self.__remove_streams([])
            return

        self.miner.start_drops()
        now = time.time()
        wanted = []
        for game in list(self.store.games):
            if self.twitch.game_has_drops(game["id"]) is False:
                self.status[game["id"]] = "no drops to earn right now"
                self.tries.pop(game["id"], None)
            elif self.rests.get(game["id"], 0) > now:
                self.status[game["id"]] = "no progress on the streams tried, I'll try again later"
            else:
                wanted.append(game)
        self.twitch.game_ids = [game["id"] for game in wanted]
        self.__remove_streams(self.twitch.game_ids)

        found = False
        for game in wanted:
            if found:
                self.status[game["id"]] = "waiting for its turn"
            else:
                found = self.__find(game, now)

    def __find(self, game, now) -> bool:
        """True if there is a stream to watch for this game"""
        game_id = game["id"]
        if self.twitch.last_drop_progress(game_id) > self.added_at.get(game_id, now):
            self.tries[game_id] = 0

        current = [s for s in self.miner.streamers if self.__is_usable(s, game_id)]
        if current:
            self.status[game_id] = f"watching {current[0].username}"
            return True

        if self.tries.get(game_id, 0) >= MAX_TRIES:
            logger.info(f"No drops progress for {game['name']}, leaving it for 3 hours")
            self.tries[game_id] = 0
            self.rests[game_id] = now + REST_SECONDS
            self.status[game_id] = "no progress on the streams tried, I'll try again later"
            return False

        if now - self.searches.get(game_id, 0) < SEARCH_SECONDS:
            return False
        self.status[game_id] = "no live stream with drops found, still looking"
        skipped = {username for username, _ in self.twitch.drop_skips}
        known = {s.username for s in self.miner.active_streamers()}
        for channel_id, login in self.search(game)[:10]:
            if (
                login in skipped
                or login in known
                or not self.twitch.channel_allowed(game_id, channel_id)
            ):
                continue
            streamer = self.miner.add_temporary(login, channel_id)
            if streamer is not None and self.__is_usable(streamer, game_id):
                self.tries[game_id] = self.tries.get(game_id, 0) + 1
                self.added_at[game_id] = now
                self.status[game_id] = f"watching {login}"
                logger.info(f"Found {login} for the drops of {game['name']}")
                return True
            if streamer is not None:
                streamer.remove()
        self.searches[game_id] = now
        return False

    def __is_usable(self, streamer, game_id):
        return (
            streamer.is_online is True
            and streamer.removed is False
            and str(streamer.stream.game_id()) == game_id
            and (streamer.username, streamer.stream.broadcast_id)
            not in self.twitch.drop_skips
            and self.twitch.channel_allowed(game_id, streamer.channel_id)
        )

    def __remove_streams(self, game_ids):
        for streamer in list(self.miner.streamers):
            if (
                streamer.temporary is True
                and streamer.removed is False
                and not any(self.__is_usable(streamer, game_id) for game_id in game_ids)
            ):
                streamer.remove()

    # === TWITCH === #
    def search(self, game) -> list:
        """The live channels with the drops enabled: (id, login), the most relevant first"""
        common = {"limit": 30, "slug": game["slug"], "sortTypeIsRecency": False}
        requests = [
            (
                GQLOperations.DirectoryPage_Game,
                {
                    **common,
                    "includeIsDJ": False,
                    "options": {
                        "sort": "RELEVANCE",
                        "recommendationsContext": {"platform": "web"},
                        "tags": [DROP_ID],
                    },
                },
            ),
            (
                GQLOperations.DirectoryPage_Game_Filters,
                {
                    **common,
                    "imageWidth": 50,
                    "includeCostreaming": False,
                    "options": {
                        "broadcasterLanguages": [],
                        "freeformTags": None,
                        "includeRestricted": ["SUB_ONLY_LIVE"],
                        "recommendationsContext": {"platform": "web"},
                        "sort": "RELEVANCE",
                        "systemFilters": ["DROPS_ENABLED"],
                        "tags": [],
                        "requestID": "JIRA-VXP-2397",
                    },
                },
            ),
        ]
        for operation, variables in requests:
            response = self.twitch.gql(operation, variables)
            try:
                edges = response["data"]["game"]["streams"]["edges"]
            except (KeyError, TypeError):
                errors = response.get("errors") if isinstance(response, dict) else None
                logger.warning(f"Can't search the streams of {game['name']}: {errors}")
                continue
            channels = []
            for edge in edges:
                broadcaster = (edge.get("node") or {}).get("broadcaster") or {}
                if broadcaster.get("id") and broadcaster.get("login"):
                    channels.append((str(broadcaster["id"]), broadcaster["login"].lower()))
            if channels:
                return channels
        return []

    def suggestions(self) -> list:
        """The names of the games with an active campaign"""
        return sorted(
            {
                name
                for _, name in self.twitch.active_games()
                if name.lower() not in [g["name"].lower() for g in self.store.games]
            }
        )

    def __find_game(self, name):
        game_id = None
        for known_id, known_name in self.twitch.active_games():
            if known_name.lower() == name.lower():
                game_id, name = known_id, known_name
        if game_id is not None:
            response = self.twitch.gql(GQLOperations.GameById, {"id": game_id})
        else:
            response = self.twitch.gql(GQLOperations.GameByName, {"name": name})
        try:
            game = response["data"]["game"] or {}
        except (KeyError, TypeError):
            game = {}
        game_id = game_id or game.get("id")
        if not game_id:
            return None
        name = game.get("displayName") or game.get("name") or name
        return {"id": str(game_id), "name": name, "slug": game.get("slug") or slugify(name)}

    # === COMMANDS, return the message for the user === #
    def __save(self, function, *args):
        try:
            function(*args)
            return ""
        except OSError as e:
            logger.error(f"Can't save the games: {e}")
            return " I couldn't save it, so it will be lost on restart."

    def __check_soon(self):
        threading.Thread(target=self.tick, daemon=True).start()

    def set_mode(self, mode) -> str:
        if mode == self.store.mode:
            return f"You're already in **{mode}** mode."
        with self.lock:
            warning = self.__save(self.store.set_mode, mode)
        self.__check_soon()
        if mode == "streamers":
            return "**Streamers mode:** I watch your list, and get the drops of your streamers." + warning
        message = (
            "**Games mode:** I look for live streams with drops for your games, and watch them "
            "until the drops are claimed. Your list is still used for channel points.\n"
            "You'll watch channels that you didn't choose: your account can appear among their "
            "viewers, but I don't join their chat."
        )
        if not self.store.games:
            message += "\nYou have no games yet: use `/games add`."
        return message + warning

    def add(self, name, top=False) -> str:
        game = self.__find_game(name.strip())
        if game is None:
            return f"Can't find the game `{name.strip()[:80]}` on Twitch. Use its full name, like in its Twitch category."
        with self.lock:
            games = [g for g in self.store.games if g["id"] != game["id"]]
            moved = len(games) != len(self.store.games)
            if moved and not top:
                return f"**{game['name']}** is already on the list."
            if not moved and len(games) >= MAX_GAMES:
                return f"Your list is full ({MAX_GAMES} games). Remove one first."
            games = [game] + games if top else games + [game]
            self.rests.pop(game["id"], None)
            self.searches.pop(game["id"], None)
            warning = self.__save(self.store.set_games, games)
        self.__check_soon()
        message = f"Moved **{game['name']}** to the top." if moved else f"Added **{game['name']}**."
        if self.store.mode != "games":
            message += " Use `/mode` to switch to games mode."
        return message + warning

    def remove(self, name) -> str:
        with self.lock:
            game = next(
                (g for g in self.store.games if g["name"].lower() == name.strip().lower()),
                None,
            )
            if game is None:
                return "That game is not on the list."
            warning = self.__save(
                self.store.set_games, [g for g in self.store.games if g is not game]
            )
        self.__check_soon()
        return f"Removed **{game['name']}**." + warning

    def list(self) -> dict:
        return {
            "mode": self.store.mode,
            "games": [
                (game["name"], self.status.get(game["id"], "checking"))
                for game in self.store.games
            ],
        }
