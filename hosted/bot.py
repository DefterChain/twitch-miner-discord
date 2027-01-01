import asyncio
import logging

import aiohttp
import discord
from discord import app_commands
from discord.ext import tasks

from hosted.manager import Manager, NotReady
from hosted.stats import stats_path, summary
from hosted.store import UserStore
from hosted.twitch_auth import LoginError, TwitchAuth

logger = logging.getLogger(__name__)

# The reply to a command can be edited for 15 minutes
LOGIN_TIMEOUT = 13 * 60
NOTIFICATIONS = {"STREAMER_ONLINE", "STREAMER_OFFLINE", "CHAT_MENTION", "DROP_CLAIM"}

CONSENT = """**Connect your Twitch account**
This bot watches streams with your account to collect channel points. It never asks for your password: you'll approve a code on twitch.tv.

**Read before you continue**
- **It's against Twitch's rules.** They don't allow automated viewing, and your account could be suspended.
- **You're giving access to your account.** Twitch will show the login as its TV app, but the access goes to this bot, run by {operator}. Continue only if you trust them.
- The access is stored encrypted on their server. They manage that server, so they could technically use it, and they can see which streamers you add.
- `/logout` stops everything, removes the access and deletes your data. You can also remove it in your Twitch settings, under Connections.
"""


# The bot can give in a channel only the permissions that it has
CHANNEL_PERMISSIONS = {
    "view_channel": True,
    "send_messages": True,
    "read_message_history": True,
    "use_application_commands": True,
}
START_MESSAGE = """**Collect Twitch channel points automatically**
Press the button to get your own channel, with the instructions and all the commands."""
WELCOME = """**Welcome! This is your channel.**
Your notifications will be posted here, without pings, and you can use all the commands here.

**Get started**
1. `/login` to connect your Twitch account with a code, no password
2. `/streamer add` to add your first streamer
3. `/watching` after a couple of minutes, to see what is being watched

**Commands**
`/streamer add` - Add a streamer, or move one to the top
`/streamer remove` - Stop watching a streamer
`/streamer list` - Your streamers, who is live and your points
`/watching` - The streams being watched right now
`/focus set` - Watch only one streamer while they're live, for example for a drop. `/focus off` to stop
`/mode` - Get drops from your streamers, or from any stream of your games
`/games add`, `remove`, `list` - The games for the games mode
`/drops` - Your drops in progress, and which ones are going up
`/stats` - Points earned today, in 7 days and in total
`/notifications` - Turn the messages in this channel on or off
`/pause` and `/resume` - Stop for a while, then start again
`/logout` - Disconnect, delete your data and this channel

**Twitch drops** are claimed for you. Link your game account in your Twitch settings, under Connections, and add streamers who have drops enabled."""
CHANNEL_NOT_DELETED = (
    "I couldn't delete <#{}>: an admin has to delete it. "
    "To fix it, turn on Manage Channels for my role in Server Settings > Roles."
)
CHANNEL_CONSENT = "- I'll make a channel for you in this server, for your notifications.\n"

REASONS = {
    "WATCH": "watching",
    "CLAIM": "bonus chests",
    "WATCH_STREAK": "watch streaks",
    "RAID": "raids",
}


def not_connected():
    return "You haven't connected a Twitch account. Use `/login` first."


def bot_games_lines(games) -> str:
    if not games:
        return "\nNo games yet, use `/games add`."
    return "".join(
        f"\n{index + 1}. **{discord.utils.escape_markdown(name[:60])}**: {discord.utils.escape_markdown(status[:90])}"
        for index, (name, status) in enumerate(games)
    )


class ConsentView(discord.ui.View):
    def __init__(self, bot):
        super().__init__(timeout=300)
        self.bot = bot

    @discord.ui.button(label="I understand, continue", style=discord.ButtonStyle.primary)
    async def agree(self, interaction, _button):
        self.stop()
        await interaction.response.edit_message(content="Asking Twitch for a code...", view=None)
        await self.bot.login_user(interaction)

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction, _button):
        self.stop()
        await interaction.response.edit_message(content="Cancelled, nothing was saved.", view=None)


class StartView(discord.ui.View):
    """The button of the start message. It has a fixed id to work after a restart.

    A real reaction would show to everybody who used it.
    """

    def __init__(self, bot):
        super().__init__(timeout=None)
        self.bot = bot

    @discord.ui.button(
        label="Get started", emoji="\N{VIDEO GAME}", style=discord.ButtonStyle.primary, custom_id="twitch-miner:start"
    )
    async def start(self, interaction, _button):
        await interaction.response.defer(ephemeral=True, thinking=True)
        if interaction.guild_id != self.bot.home.id:
            return
        message = await self.bot.open_channel(interaction.user.id)
        await interaction.followup.send(message, ephemeral=True)

    async def on_error(self, interaction, error, _item):
        logger.error("The start button failed", exc_info=error)
        await interaction.followup.send("Something went wrong. Try again later.", ephemeral=True)


class RemoveView(discord.ui.View):
    def __init__(self, bot, discord_id):
        super().__init__(timeout=120)
        self.bot = bot
        self.discord_id = discord_id

    @discord.ui.button(label="Remove", style=discord.ButtonStyle.danger)
    async def confirm(self, interaction, _button):
        self.stop()
        await interaction.response.edit_message(content="Removing...", view=None)
        user = self.bot.store.get(self.discord_id)
        if user is None:
            message = "They are not connected anymore."
        else:
            revoked = await self.bot.forget(user)
            message = f"Removed <@{self.discord_id}> and deleted their data."
            if not revoked:
                message += " I couldn't confirm that Twitch removed the access: they can check Connections in their Twitch settings."
            await self.bot.send_dm(
                self.discord_id,
                "The host of the Twitch bot removed your account. Your miner is stopped and your data is deleted."
                + ("" if revoked else " To be sure that the bot has no access, check Connections in your Twitch settings."),
            )
        await interaction.edit_original_response(content=message)
        if user is not None and not await self.bot.close_channel(user.channel, interaction.channel_id):
            await interaction.followup.send(CHANNEL_NOT_DELETED.format(user.channel), ephemeral=True)

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction, _button):
        self.stop()
        await interaction.response.edit_message(content="Cancelled, nothing changed.", view=None)


class Tree(app_commands.CommandTree):
    async def interaction_check(self, interaction):
        channel_id = self.client.wrong_channel(interaction)
        if channel_id is None:
            return True
        if interaction.type is discord.InteractionType.application_command:
            await interaction.response.send_message(
                f"Use the commands in <#{channel_id}>.", ephemeral=True
            )
        return False

    async def on_error(self, interaction, error):
        logger.error("Command failed", exc_info=error)
        message = "Something went wrong. Try again later."
        if interaction.response.is_done():
            await interaction.followup.send(message, ephemeral=True)
        else:
            await interaction.response.send_message(message, ephemeral=True)


class HostedBot(discord.Client):
    def __init__(self, config):
        super().__init__(
            intents=discord.Intents(guilds=True),
            allowed_mentions=discord.AllowedMentions.none(),
        )
        self.config = config
        self.store = UserStore(config.data, config.secret)
        self.auth = TwitchAuth()
        self.manager = Manager(self.store, self.on_miner_event)
        self.logging_in = set()
        self.channel_lock = asyncio.Lock()
        self.background = set()
        self.operator = "the owner of this bot"
        self.owners = set()
        self.home = discord.Object(id=config.guild_id)
        self.tree = Tree(self)
        self.add_commands()

    # === LIFECYCLE === #
    async def setup_hook(self):
        app = await self.application_info()
        self.operator = f"**{discord.utils.escape_markdown(app.owner.name)}**"
        self.owners = {app.owner.id}
        if app.team is not None:
            self.owners = {member.id for member in app.team.members}
        self.add_view(StartView(self))
        await self.sync_commands()
        for user in self.store.all():
            if user.token is None:
                logger.error(
                    f"Can't decrypt the token of {user.discord_id}: was ENCRYPTION_SECRET changed?"
                )
            elif not user.paused:
                self.manager.start(user)
        self.watch_processes.start()
        self.check_accounts.start()

    async def close(self):
        self.manager.stop_all()
        await self.auth.close()
        await super().close()

    async def on_guild_join(self, guild):
        if guild.id == self.home.id:
            await self.sync_commands()

    async def sync_commands(self):
        try:
            await self.tree.sync(guild=self.home)
            logger.info("Discord bot: commands are ready")
        except discord.Forbidden:
            logger.warning(
                f"Discord bot: not in the server {self.home.id} yet. Invite it with this link: {self.invite_url()}"
            )

    def needed_permissions(self):
        # Without the private channels it only replies to the commands
        if not self.config.category_id:
            return discord.Permissions.none()
        return discord.Permissions(manage_channels=True, **CHANNEL_PERMISSIONS)

    def invite_url(self):
        return discord.utils.oauth_url(
            self.application_id,
            guild=self.home,
            permissions=self.needed_permissions(),
            scopes=("bot", "applications.commands"),
        )

    @tasks.loop(seconds=30)
    async def watch_processes(self):
        self.manager.restart_crashed()

    @tasks.loop(hours=1)
    async def check_accounts(self):
        await self.create_missing_channels()
        await self.close_abandoned_channels()
        for user in self.store.all():
            try:
                await self.check_account(user)
            except (LoginError, aiohttp.ClientError, asyncio.TimeoutError, discord.HTTPException) as e:
                logger.warning(f"Can't check the account of {user.discord_id}: {e}")

    @check_accounts.before_loop
    async def before_check(self):
        await self.wait_until_ready()

    async def check_account(self, user):
        guild = self.get_guild(self.home.id)
        if guild is not None:
            try:
                await guild.fetch_member(user.discord_id)
            except discord.NotFound as e:
                if e.code == 10007:  # Unknown member: they can't use /logout anymore
                    logger.info(f"{user.discord_id} left the server, deleting the account")
                    await self.forget(user)
                    await self.close_channel(user.channel)
                    return
        if user.token is None or user.discord_id not in self.manager.miners:
            return
        if await self.auth.validate(user.token) is None:
            current = self.store.get(user.discord_id)
            if current is None or current.token != user.token:
                return  # Changed in the meantime
            self.manager.stop(user.discord_id)
            await self.send_dm(
                user.discord_id,
                "Your Twitch login is no longer valid, so I stopped. Use `/login` to connect again, your list is saved.",
            )

    # === NOTIFICATIONS === #
    def on_miner_event(self, discord_id, event, message):
        user = self.store.get(discord_id) if event in NOTIFICATIONS else None
        if user is not None and user.notifications:
            # The miner puts the account before the message
            message = message.removeprefix(f"[{user.login}] ")
            self.run_task(self.notify(user, message[:2000]))

    async def notify(self, user, message):
        channel = self.find_channel(user.channel)
        if channel is not None:
            try:
                await channel.send(message)
                return
            except discord.HTTPException as e:
                logger.warning(f"Can't write in the channel of {user.discord_id}: {e}")
        await self.send_dm(user.discord_id, message)

    def run_task(self, coroutine):
        task = asyncio.create_task(coroutine)
        self.background.add(task)
        task.add_done_callback(self.background.discard)

    async def send_dm(self, discord_id, message):
        try:
            user = self.get_user(discord_id) or await self.fetch_user(discord_id)
            await user.send(message)
            return True
        except discord.HTTPException:
            return False

    # === PRIVATE CHANNELS === #
    def find_channel(self, channel_id):
        guild = self.get_guild(self.home.id)
        return guild.get_channel(channel_id) if guild and channel_id else None

    def get_category(self):
        """The category of the private channels, None (and a log) if it can't be used"""
        guild = self.get_guild(self.home.id)
        if not self.config.category_id or guild is None:
            return None
        category = guild.get_channel(self.config.category_id)
        if not isinstance(category, discord.CategoryChannel):
            logger.error(
                f"Private channels: {self.config.category_id} is not a category of the server, check DISCORD_CATEGORY_ID"
            )
            return None
        missing = [
            name
            for name, needed in self.needed_permissions()
            if needed and not getattr(category.permissions_for(guild.me), name)
        ]
        if missing:
            logger.error(
                f"Private channels: the bot has no permission in the category for {', '.join(missing)}. "
                f"Check the permissions of the category, or open this link to update the bot: {self.invite_url()}"
            )
            return None
        return category

    def wrong_channel(self, interaction):
        """Where the user has to go, None if the commands are allowed here"""
        commands_id = self.config.commands_channel_id
        if not commands_id or (interaction.data or {}).get("name") == "admin":
            return None
        own_channel = self.find_channel(self.store.channel_of(interaction.user.id))
        own_id = own_channel.id if own_channel is not None else None
        if interaction.channel_id in (commands_id, own_id):
            return None
        guild = self.get_guild(self.home.id)
        if guild is None or guild.get_channel(commands_id) is None:
            # Don't lock everybody out for a wrong setting
            logger.error(
                f"{commands_id} is not a channel of the server, check DISCORD_COMMANDS_CHANNEL_ID"
            )
            return None
        return own_id or commands_id

    async def ensure_channel(self, discord_id):
        """The private channel of the user, created if needed. None if it's not possible"""
        async with self.channel_lock:
            channel = self.find_channel(self.store.channel_of(discord_id))
            if channel is not None:
                return channel
            category = self.get_category()
            if category is None:
                return None
            guild = category.guild
            allowed = discord.PermissionOverwrite(**CHANNEL_PERMISSIONS)
            try:
                member = await guild.fetch_member(discord_id)
                user = self.store.get(discord_id)
                name = user.login if user is not None else member.name

                async def create(bot_permissions):
                    return await guild.create_text_channel(
                        f"twitch-{name}",
                        category=category,
                        # Not the permissions of the category: only the user and the bot
                        overwrites={
                            guild.default_role: discord.PermissionOverwrite(view_channel=False),
                            guild.me: bot_permissions,
                            member: allowed,
                        },
                        reason="Private channel of the Twitch bot",
                    )

                try:
                    # Manage Channels is needed to delete it later: the category may be
                    # the only place where the bot has it, and it's not inherited
                    channel = await create(
                        discord.PermissionOverwrite(**CHANNEL_PERMISSIONS, manage_channels=True)
                    )
                except discord.Forbidden:
                    channel = await create(allowed)
            except discord.HTTPException as e:
                logger.error(f"Can't create the channel of {discord_id}: {e}")
                return None
            self.store.set_channel(discord_id, channel.id)
        try:
            await channel.send(WELCOME)
        except discord.HTTPException as e:
            logger.warning(f"Can't write in the channel of {discord_id}: {e}")
        return channel

    async def create_missing_channels(self):
        # Not the ones deleted by hand: /notifications creates them again
        users = [user for user in self.store.all() if not user.channel]
        if users and self.get_category() is not None:
            for user in users:
                await self.ensure_channel(user.discord_id)

    async def close_abandoned_channels(self):
        """The channels of who left the server without ever using /login"""
        guild = self.get_guild(self.home.id)
        if guild is None:
            return
        for discord_id, channel_id in self.store.channels().items():
            if self.store.get(discord_id) is not None:
                continue  # Deleted with the account
            try:
                await guild.fetch_member(discord_id)
            except discord.NotFound as e:
                if e.code == 10007:  # Unknown member
                    self.store.delete(discord_id)
                    await self.close_channel(channel_id)
            except discord.HTTPException as e:
                logger.warning(f"Can't check the member {discord_id}: {e}")

    async def open_channel(self, discord_id) -> str:
        """The button of the start message, returns the reply"""
        channel = self.find_channel(self.store.channel_of(discord_id))
        if channel is not None:
            return f"You already have a channel: <#{channel.id}>"
        if self.is_full(discord_id):
            return "There are no free places right now."
        channel = await self.ensure_channel(discord_id)
        if channel is None:
            return "I couldn't create your channel. Tell the host of this bot to check the logs."
        return f"Your channel is ready: <#{channel.id}>"

    async def close_channel(self, channel_id, used_in=None) -> bool:
        """Delete the private channel, with the time to read the reply if it was used there"""
        channel = self.find_channel(channel_id)
        if channel is None:
            return True
        if channel.id == used_in:
            await asyncio.sleep(10)
        try:
            await channel.delete(reason="The user disconnected from the Twitch bot")
        except discord.NotFound:
            pass
        except discord.HTTPException as e:
            logger.error(
                f"Can't delete the channel {channel.id}: {e}. Delete it by hand, and turn on "
                "'Manage Channels' for the role of the bot in Server Settings > Roles"
            )
            return False
        return True

    # === ACCOUNTS === #
    async def forget(self, user) -> bool:
        self.manager.stop(user.discord_id)
        self.store.delete(user.discord_id)
        return user.token is not None and await self.auth.revoke(user.token)

    def is_full(self, discord_id):
        users = {user.discord_id for user in self.store.all()} | self.logging_in
        return len(users - {discord_id}) >= self.config.max_users

    async def login_user(self, interaction):
        discord_id = interaction.user.id
        if discord_id in self.logging_in:
            await interaction.edit_original_response(content="You already have a login in progress.")
            return
        if self.is_full(discord_id):
            await interaction.edit_original_response(content="There are no free places right now.")
            return

        self.logging_in.add(discord_id)
        try:
            code = await self.auth.request_code()
            await interaction.edit_original_response(
                content=(
                    "Open <https://www.twitch.tv/activate> and enter this code:\n"
                    f"# `{code['user_code']}`\n"
                    "It works for 13 minutes. Don't share it: whoever enters it connects their account to your Discord."
                )
            )
            token = await self.auth.wait_token(code, LOGIN_TIMEOUT)
            message = await self.connect_account(discord_id, token)
        except LoginError as e:
            message = str(e)
        except (aiohttp.ClientError, asyncio.TimeoutError):
            message = "Can't reach Twitch. Try again later."
        finally:
            self.logging_in.discard(discord_id)
        await interaction.edit_original_response(content=message)

    async def connect_account(self, discord_id, token) -> str:
        account = await self.auth.validate(token)
        if account is None:
            raise LoginError("Twitch refused the login. Use `/login` to try again.")

        login, twitch_id = account["login"].lower(), str(account["user_id"])
        if self.store.owner_of(twitch_id) not in (None, discord_id):
            await self.auth.revoke(token)
            raise LoginError("This Twitch account is already connected to another Discord user.")

        previous = self.store.get(discord_id)
        self.store.save(discord_id, twitch_id, login, token)
        self.store.set_flag(discord_id, "paused", False)
        self.manager.start(self.store.get(discord_id))
        if previous is not None and previous.token not in (None, token):
            await self.auth.revoke(previous.token)
        message = (
            f"Connected as `{login}`. Your miner is starting: "
            "add your streamers with `/streamer add` in a few seconds."
        )
        if self.config.category_id:
            is_new = previous is None or self.find_channel(previous.channel) is None
            channel = await self.ensure_channel(discord_id)
            if channel is None:
                message += "\nI couldn't create your channel, so `/notifications` will use DMs."
            elif is_new:
                self.store.set_flag(discord_id, "notifications", True)
                message += f"\nYour notifications are on, in <#{channel.id}>."
        return message

    # === COMMANDS === #
    async def call(self, interaction, name, *args):
        """Sends a command to the miner of the user, None if there was an error"""
        await interaction.response.defer(ephemeral=True, thinking=True)
        user = self.store.get(interaction.user.id)
        if user is None:
            await interaction.followup.send(not_connected(), ephemeral=True)
            return None
        if user.paused:
            await interaction.followup.send("Your miner is paused. Use `/resume` first.", ephemeral=True)
            return None
        if interaction.user.id not in self.manager.miners:
            await interaction.followup.send(
                "Your Twitch login is no longer valid. Use `/login` to connect again.", ephemeral=True
            )
            return None
        try:
            # A focus on a new streamer also adds it to the list
            if name == "add" or (name == "focus" and args[0] is not None):
                streamers = await self.manager.call(interaction.user.id, "list")
                # With 'top' it may be only a move
                if streamers is not None and len(streamers) >= self.config.max_streamers and not (
                    (name == "focus" or args[1])
                    and args[0].strip().lower().rstrip("/").split("/")[-1] in [s[0] for s in streamers]
                ):
                    await interaction.followup.send(
                        f"Your list is full ({self.config.max_streamers} streamers). Remove one first.",
                        ephemeral=True,
                    )
                    return None
            result = await self.manager.call(interaction.user.id, name, *args)
        except NotReady:
            await interaction.followup.send(
                "Your miner is still starting. Try again in a minute.", ephemeral=True
            )
            return None
        if result is None:
            await interaction.followup.send("Something went wrong. Try again later.", ephemeral=True)
        return result

    @staticmethod
    def format_list(login, streamers) -> str:
        if not streamers:
            return f"Connected as `{login}`. Your list is empty, use `/streamer add`."
        message = f"**Connected as `{login}`, streamers by priority**"
        for index, (name, online, points) in enumerate(streamers):
            status = ":green_circle:" if online else ":black_circle:"
            line = f"\n{index + 1}. {status} `{name}` - {points:,} points"
            more = f"\n...and {len(streamers) - index} more"
            if len(message) + len(line) + len(more) > 2000:
                return message + more
            message += line
        return message

    @staticmethod
    def format_watching(data) -> str:
        focus = data["focus"]
        waiting_focus = f"\n:dart: Focus on `{focus}`: waiting for them to go live." if focus else ""
        games = ""
        if data["games"]["mode"] == "games":
            games = "\n\n:video_game: **Games mode**" + bot_games_lines(data["games"]["games"][:5])
        if not data["live"]:
            return "I'm not watching anyone right now." + waiting_focus + games
        if not data["streams"]:
            return (
                "Your streamers are live, but Twitch isn't counting any stream yet. "
                "If the miner just started, try again in a couple of minutes." + games
            )
        message = "**Watching now**"
        for stream in data["streams"]:
            name = stream["name"]
            message += f"\n\n:green_circle: [{discord.utils.escape_markdown(name)}](<https://www.twitch.tv/{name}>)"
            if stream["game"]:
                message += f" - {discord.utils.escape_markdown(stream['game'][:100])}"
            if stream["title"]:
                message += f"\n{discord.utils.escape_markdown(stream['title'][:150])}"
            message += f"\n{stream['points']:,} points, watched for {stream['minutes']} min"
            if stream["found"]:
                message += "\n:mag: Found for your games"
            if name == data["drop_stream"]:
                message += "\n:gift: Chosen for the drops"
            if stream["drop"]:
                drop, current, required = stream["drop"]
                message += f"\nNext drop: {discord.utils.escape_markdown(drop[:100])} ({current}/{required} min)"
        if data["counting"]["drops"]:
            message += "\n\n:gift: **Drops going up**"
            for game, name, minutes, required in data["counting"]["drops"][:4]:
                message += f"\n{discord.utils.escape_markdown(f'{game[:60]}: {name[:80]}')} ({minutes}/{required} min)"
        elif data["counting"]["works"]:
            message += "\n\n:gift: Twitch is counting your time for drops. Use `/drops` in a few minutes to see which ones."
        else:
            message += "\n\n:gift: Twitch isn't counting any drop right now."
        waiting = data["live"] - len(data["streams"])
        if waiting > 0:
            message += f"\n\n{waiting} more live on your list. Twitch only counts 2 streams at a time."
        if focus in [stream["name"] for stream in data["streams"]]:
            message += f"\n\n:dart: Focus on `{focus}`: the others wait until they go offline."
        else:
            message += waiting_focus
        return message + games

    @staticmethod
    def format_drops(drops) -> str:
        if drops is None:
            return "Twitch didn't answer. Try again in a minute."
        if not drops:
            return (
                "You have no drops in progress. They show up here after the first minutes "
                "on a stream that has drops."
            )

        campaigns = {}
        for drop in drops:
            campaigns.setdefault((drop["game"], drop["campaign"]), []).append(drop)
        # The ones going up first, the completed ones last
        groups = sorted(
            campaigns.items(),
            key=lambda item: (
                not any(d["going_up"] and not d["claimed"] for d in item[1]),
                all(d["claimed"] for d in item[1]),
                item[0],
            ),
        )
        message = "**Your drops in progress**"
        hidden = 0
        for (game, campaign), items in groups:
            title = discord.utils.escape_markdown(f"{game[:60]} - {campaign[:80]}")
            block = f"\n\n**{title}**"
            claimed = sum(d["claimed"] for d in items)
            to_do = sorted((d for d in items if not d["claimed"]), key=lambda d: d["required"])
            for drop in to_do[:6]:
                name = discord.utils.escape_markdown(drop["name"][:80])
                if drop["required"] and drop["minutes"] >= drop["required"]:
                    line = f":gift: {name}: done, waiting to be claimed"
                else:
                    icon = ":arrow_up:" if drop["going_up"] else ":pause_button:"
                    line = f"{icon} {name}: {drop['minutes']}/{drop['required']} min"
                block += f"\n{line}"
            if len(to_do) > 6:
                block += f"\n...and {len(to_do) - 6} more"
            if claimed:
                block += f"\n:white_check_mark: {claimed} claimed"
            if to_do and not items[0]["linked"]:
                block += "\n:warning: Your game account isn't linked on Twitch: link it to get these."
            if hidden or len(message) + len(block) > 1750:
                hidden += 1
            else:
                message += block
        if hidden:
            message += f"\n\n...and {hidden} more campaigns."
        return message + "\n\n:arrow_up: went up in the last 5 minutes. After a restart it takes a few minutes to tell."

    # === PAUSE === #
    def pause_user(self, discord_id) -> str:
        user = self.store.get(discord_id)
        if user is None:
            return not_connected()
        if user.paused:
            return "Your miner is already paused. Use `/resume` to start it."
        self.store.set_flag(discord_id, "paused", True)
        self.manager.stop(discord_id)
        return "Paused. I'm not watching anything until you use `/resume`. Your login, list and stats are kept."

    async def resume_user(self, discord_id) -> str:
        user = self.store.get(discord_id)
        if user is None:
            return not_connected()
        if not user.paused:
            return "Your miner isn't paused."
        try:
            valid = user.token is not None and await self.auth.validate(user.token)
        except (LoginError, aiohttp.ClientError, asyncio.TimeoutError):
            return "Can't reach Twitch. Try again later."
        if not valid:
            return "Your Twitch login is no longer valid. Use `/login` to connect again, your list is saved."
        user = self.store.get(discord_id)
        if user is None or not user.paused:
            return "Your account changed in the meantime. Try again."
        self.store.set_flag(discord_id, "paused", False)
        self.manager.start(self.store.get(discord_id))
        return "Resumed. Your miner is starting, it takes about a minute."

    # === STATS === #
    @staticmethod
    def format_stats(data) -> str:
        if not data["streamers"]:
            return "No points yet. They are counted from when your miner starts earning."

        rows = [
            (name, f"{today:,}", f"{week:,}", f"{total:,}")
            for name, today, week, total in data["streamers"]
        ]
        shown, hidden = rows[:15], len(rows) - 15
        total = ["All"] + [
            f"{sum(row[i] for row in data['streamers']):,}" for i in (1, 2, 3)
        ]
        table = [("Streamer", "Today", "7 days", "Total"), *shown, total]
        widths = [max(len(row[i]) for row in table) for i in range(4)]
        lines = [
            "  ".join([row[0].ljust(widths[0])] + [row[i].rjust(widths[i]) for i in (1, 2, 3)])
            for row in table
        ]
        message = f"**Points earned since {data['since']}**\n```\n" + "\n".join(lines) + "\n```"
        if hidden > 0:
            message += f"\n{hidden} more streamers are only in the total."

        reasons = {}
        for reason, points in data["reasons"].items():
            name = REASONS.get(reason, "other")
            reasons[name] = reasons.get(name, 0) + points
        message += "\nFrom " + ", ".join(
            f"{name}: {points:,}"
            for name, points in sorted(reasons.items(), key=lambda item: -item[1])
        )
        return message

    # === ADMIN === #
    async def user_status(self, user) -> str:
        if user.paused:
            return ":pause_button: paused"
        miner = self.manager.miners.get(user.discord_id)
        if user.token is None or miner is None:
            return ":warning: has to use `/login` again"
        if not miner.process.is_alive():
            return ":red_circle: stopped, it restarts by itself within 5 minutes"
        try:
            data = await asyncio.wait_for(miner.call("watching"), 10)
        except (NotReady, asyncio.TimeoutError):
            return ":hourglass: starting or not answering"
        if data is None:
            return ":warning: error, check the logs"
        return f":green_circle: running, watching {len(data['streams'])} of {data['live']} live"

    async def format_users(self) -> str:
        users = self.store.all()
        message = f"**{len(users)} of {self.config.max_users} places used**"
        statuses = await asyncio.gather(*(self.user_status(user) for user in users))
        for index, (user, status) in enumerate(zip(users, statuses)):
            line = f"\n<@{user.discord_id}> (`{user.login}`) {status}"
            more = f"\n...and {len(users) - index} more"
            if len(message) + len(line) + len(more) > 2000:
                return message + more
            message += line
        return message

    async def is_host(self, interaction) -> bool:
        if interaction.user.id in self.owners:
            return True
        await interaction.response.send_message(
            "Only the host of this bot can use this command.", ephemeral=True
        )
        return False

    def add_commands(self):
        bot = self

        @self.tree.command(name="login", description="Connect your Twitch account", guild=self.home)
        async def login(interaction: discord.Interaction):
            await interaction.response.send_message(
                CONSENT.format(operator=bot.operator)
                + (
                    CHANNEL_CONSENT
                    if bot.config.category_id
                    and bot.find_channel(bot.store.channel_of(interaction.user.id)) is None
                    else ""
                ),
                view=ConsentView(bot), ephemeral=True
            )

        @self.tree.command(
            name="logout", description="Stop the miner and delete your data", guild=self.home
        )
        async def logout(interaction: discord.Interaction):
            await interaction.response.defer(ephemeral=True, thinking=True)
            user = bot.store.get(interaction.user.id)
            channel_id = bot.store.channel_of(interaction.user.id)
            has_channel = bot.find_channel(channel_id) is not None
            if user is None:
                message = not_connected()
                if has_channel:
                    # They pressed the button, but never used /login
                    bot.store.delete(interaction.user.id)
                    message = "You had no Twitch account connected. I'm deleting your channel."
            elif await bot.forget(user):
                message = "Done. I stopped, removed my access to your Twitch account and deleted your data."
            else:
                message = "I stopped and deleted your data, but couldn't confirm that Twitch removed my access. Check Connections in your Twitch settings."
            if has_channel and channel_id == interaction.channel_id:
                message += "\nThis channel will be deleted in 10 seconds."
            await interaction.followup.send(message, ephemeral=True)
            if has_channel and not await bot.close_channel(channel_id, interaction.channel_id):
                await interaction.followup.send(CHANNEL_NOT_DELETED.format(channel_id), ephemeral=True)

        @self.tree.command(
            name="notifications", description="Know when your streamers go online or offline", guild=self.home
        )
        async def notifications(interaction: discord.Interaction, enabled: bool):
            await interaction.response.defer(ephemeral=True, thinking=True)
            if bot.store.get(interaction.user.id) is None:
                message = not_connected()
            elif enabled and (channel := await bot.ensure_channel(interaction.user.id)) is not None:
                bot.store.set_flag(interaction.user.id, "notifications", True)
                message = f"Notifications are on, in <#{channel.id}>."
            elif enabled and not await bot.send_dm(interaction.user.id, "Notifications are on."):
                message = "I can't send you DMs. Allow them in the privacy settings of this server, then try again."
            else:
                bot.store.set_flag(interaction.user.id, "notifications", enabled)
                message = f"Notifications are {'on' if enabled else 'off'}."
            await interaction.followup.send(message, ephemeral=True)

        @self.tree.command(
            name="watching", description="Show the streams you are watching right now", guild=self.home
        )
        async def watching(interaction: discord.Interaction):
            data = await bot.call(interaction, "watching")
            if data is not None:
                await interaction.followup.send(bot.format_watching(data), ephemeral=True)

        @self.tree.command(
            name="drops", description="Show your drops in progress and which ones are going up", guild=self.home
        )
        async def drops(interaction: discord.Interaction):
            data = await bot.call(interaction, "drops")
            if data is not None:
                await interaction.followup.send(bot.format_drops(data["drops"]), ephemeral=True)

        @self.tree.command(
            name="stats", description="Show the points you earned today, in 7 days and in total", guild=self.home
        )
        async def stats(interaction: discord.Interaction):
            await interaction.response.defer(ephemeral=True, thinking=True)
            user = bot.store.get(interaction.user.id)
            if user is None:
                message = not_connected()
            else:
                path = stats_path(bot.store.folder(user.discord_id), user.twitch_id)
                message = bot.format_stats(await asyncio.to_thread(summary, path))
            await interaction.followup.send(message, ephemeral=True)

        @self.tree.command(
            name="pause", description="Stop watching for a while, without logging out", guild=self.home
        )
        async def pause(interaction: discord.Interaction):
            await interaction.response.defer(ephemeral=True, thinking=True)
            await interaction.followup.send(bot.pause_user(interaction.user.id), ephemeral=True)

        @self.tree.command(name="resume", description="Start watching again after a pause", guild=self.home)
        async def resume(interaction: discord.Interaction):
            await interaction.response.defer(ephemeral=True, thinking=True)
            await interaction.followup.send(await bot.resume_user(interaction.user.id), ephemeral=True)

        # Hidden from the members without 'Manage Server', and only the host can use it
        admin = app_commands.Group(
            name="admin",
            description="Manage the bot (host only)",
            default_permissions=discord.Permissions(manage_guild=True),
        )

        @admin.command(name="users", description="Show who is connected and if their miner is running")
        async def admin_users(interaction: discord.Interaction):
            if await bot.is_host(interaction):
                await interaction.response.defer(ephemeral=True, thinking=True)
                await interaction.followup.send(await bot.format_users(), ephemeral=True)

        @admin.command(name="panel", description="Post the message with the start button in this channel")
        async def admin_panel(interaction: discord.Interaction):
            if not await bot.is_host(interaction):
                return
            await interaction.response.defer(ephemeral=True, thinking=True)
            if bot.get_category() is None:
                message = "I can't create the channels yet: set `DISCORD_CATEGORY_ID` and check the logs for the missing permissions."
            else:
                try:
                    await interaction.channel.send(START_MESSAGE, view=StartView(bot))
                    message = "Posted. You can pin it, and delete the old one if there is one."
                except discord.HTTPException as e:
                    logger.error(f"Can't post the start message: {e}")
                    message = "I can't write here. Allow **View Channel** and **Send Messages** for my role in this channel, then try again."
            await interaction.followup.send(message, ephemeral=True)

        @admin.command(name="remove", description="Disconnect someone and delete their data")
        async def admin_remove(interaction: discord.Interaction, user: discord.User):
            if not await bot.is_host(interaction):
                return
            account = bot.store.get(user.id)
            if account is None:
                await interaction.response.send_message(f"<@{user.id}> is not connected.", ephemeral=True)
                return
            await interaction.response.send_message(
                f"Remove <@{user.id}> (`{account.login}`)? This stops their miner, removes the access to their "
                "Twitch account and deletes their list and stats. It can't be undone.",
                view=RemoveView(bot, user.id),
                ephemeral=True,
            )

        self.tree.add_command(admin, guild=self.home)

        group = app_commands.Group(name="streamer", description="Manage your streamers")

        @group.command(name="add", description="Add a streamer, or move it to the top")
        @app_commands.describe(
            name="Twitch username or channel link",
            position="Twitch only counts 2 streams at a time: the top ones come first (default: bottom)",
        )
        @app_commands.choices(
            position=[
                app_commands.Choice(name="top", value="top"),
                app_commands.Choice(name="bottom", value="bottom"),
            ]
        )
        async def add(interaction: discord.Interaction, name: str, position: str = "bottom"):
            message = await bot.call(interaction, "add", name, position == "top")
            if message is not None:
                await interaction.followup.send(message, ephemeral=True)

        @group.command(name="remove", description="Stop watching a streamer")
        @app_commands.describe(name="Twitch username or channel link")
        async def remove(interaction: discord.Interaction, name: str):
            message = await bot.call(interaction, "remove", name)
            if message is not None:
                await interaction.followup.send(message, ephemeral=True)

        @remove.autocomplete("name")
        async def list_autocomplete(interaction: discord.Interaction, current: str):
            try:
                streamers = await bot.manager.call(interaction.user.id, "list")
            except NotReady:
                return []
            return [
                app_commands.Choice(name=name, value=name)
                for name, _, _ in streamers or []
                if current.lower() in name
            ][:25]

        @group.command(name="list", description="Show your streamers and points")
        async def list_streamers(interaction: discord.Interaction):
            streamers = await bot.call(interaction, "list")
            if streamers is not None:
                user = bot.store.get(interaction.user.id)
                if user is not None:
                    await interaction.followup.send(
                        bot.format_list(user.login, streamers), ephemeral=True
                    )

        self.tree.add_command(group, guild=self.home)

        @self.tree.command(
            name="mode", description="Get the drops from your streamers, or from any stream of your games", guild=self.home
        )
        @app_commands.choices(
            watch=[
                app_commands.Choice(name="streamers - only the ones on your list", value="streamers"),
                app_commands.Choice(name="games - find streams with drops for your games", value="games"),
            ]
        )
        async def mode(interaction: discord.Interaction, watch: str):
            message = await bot.call(interaction, "mode", watch)
            if message is not None:
                await interaction.followup.send(message, ephemeral=True)

        games = app_commands.Group(name="games", description="The games for the games mode")

        @games.command(name="add", description="Add a game, or move it to the top")
        @app_commands.describe(
            name="Name of the game on Twitch", position="The top ones come first (default: bottom)"
        )
        @app_commands.choices(
            position=[
                app_commands.Choice(name="top", value="top"),
                app_commands.Choice(name="bottom", value="bottom"),
            ]
        )
        async def games_add(interaction: discord.Interaction, name: str, position: str = "bottom"):
            message = await bot.call(interaction, "game_add", name, position == "top")
            if message is not None:
                await interaction.followup.send(message, ephemeral=True)

        @games_add.autocomplete("name")
        async def games_add_autocomplete(interaction: discord.Interaction, current: str):
            try:
                names = await bot.manager.call(interaction.user.id, "game_suggestions")
            except NotReady:
                return []
            return [
                app_commands.Choice(name=name[:100], value=name[:100])
                for name in names or []
                if current.lower() in name.lower()
            ][:25]

        @games.command(name="remove", description="Remove a game")
        async def games_remove(interaction: discord.Interaction, name: str):
            message = await bot.call(interaction, "game_remove", name)
            if message is not None:
                await interaction.followup.send(message, ephemeral=True)

        @games_remove.autocomplete("name")
        async def games_remove_autocomplete(interaction: discord.Interaction, current: str):
            try:
                data = await bot.manager.call(interaction.user.id, "game_list")
            except NotReady:
                return []
            return [
                app_commands.Choice(name=name[:100], value=name[:100])
                for name, _ in (data or {"games": []})["games"]
                if current.lower() in name.lower()
            ][:25]

        @games.command(name="list", description="Show your games and what the bot is doing for each one")
        async def games_list(interaction: discord.Interaction):
            data = await bot.call(interaction, "game_list")
            if data is not None:
                message = f"**Your games** (mode: {data['mode']})" + bot_games_lines(data["games"])
                if data["mode"] != "games" and data["games"]:
                    message = f"**Your games**\nThey are not used now: you're in {data['mode']} mode, change it with `/mode`." + "".join(
                        f"\n{i + 1}. {discord.utils.escape_markdown(name[:60])}" for i, (name, _) in enumerate(data["games"])
                    )
                await interaction.followup.send(message, ephemeral=True)

        self.tree.add_command(games, guild=self.home)

        focus = app_commands.Group(
            name="focus", description="Watch only one streamer while they're live, for example for a drop"
        )

        @focus.command(name="set", description="Watch only this streamer while they're live")
        @app_commands.describe(name="Twitch username or channel link")
        @app_commands.autocomplete(name=list_autocomplete)
        async def focus_set(interaction: discord.Interaction, name: str):
            message = await bot.call(interaction, "focus", name)
            if message is not None:
                await interaction.followup.send(message, ephemeral=True)

        @focus.command(name="off", description="Go back to your normal list")
        async def focus_off(interaction: discord.Interaction):
            message = await bot.call(interaction, "focus", None)
            if message is not None:
                await interaction.followup.send(message, ephemeral=True)

        self.tree.add_command(focus, guild=self.home)
