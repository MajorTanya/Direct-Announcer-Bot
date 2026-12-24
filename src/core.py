import logging
from datetime import UTC, datetime, timedelta
from typing import Literal, override

import discord
from apscheduler.job import Job
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.date import DateTrigger
from discord import app_commands
from discord.ext import commands, tasks
from discord.utils import format_dt

from config.config_data import DEV_GUILD, DEV_ID
from src.bot import DirectAnnouncerBot
from src.database import EventDB, GuildDB, LogDB
from src.events import Event, EventType
from src.scraping.nintendo_direct import get_upcoming_nintendo_directs
from src.util import NO_MENTIONS_AT_ALL

_POKEMON_YT_CHANNEL = "https://www.youtube.com/@pokemon/videos"
_NINTENDO_YT_CHANNEL = "https://www.youtube.com/@NintendoAmerica/videos"
_INTERNAL_NOTIFICATION_OFFSET = timedelta(minutes=5)
_LOGGER = logging.getLogger(f"dabot.{__name__}")


class EditConfirmationView(discord.ui.View):

    def __init__(self) -> None:
        super().__init__()
        self.confirmed: bool | None = None

    @discord.ui.button(label="Confirm", style=discord.ButtonStyle.green)
    async def confirm(
        self,
        interaction: discord.Interaction[discord.Client],
        _: discord.ui.Button[EditConfirmationView],
    ) -> None:
        await interaction.response.send_message("Confirmed", ephemeral=True)
        self.confirmed = True
        self.stop()

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.red)
    async def cancel(
        self,
        interaction: discord.Interaction[discord.Client],
        _: discord.ui.Button[EditConfirmationView],
    ) -> None:
        await interaction.response.send_message("Cancelled", ephemeral=True)
        self.confirmed = False
        self.stop()


def _notify_for_event(
    *,
    bot: DirectAnnouncerBot,
    event: Event,
) -> None:
    guild_configs = GuildDB.get_all_guilds_for_event(event.type)
    for guild_id, settings in guild_configs.items():
        guild = bot.get_guild(guild_id)
        if guild is None:
            _LOGGER.info("Had config for guild %d but guild is unknown", guild_id)
            continue

        channel = guild.get_channel(settings.channel_id)
        if channel is None:
            _LOGGER.info(
                "Unknown channel %d in guild %d",
                settings.channel_id,
                guild_id,
            )
            continue

        if not isinstance(channel, discord.TextChannel):
            _LOGGER.info(
                "Non-TextChannel %d in event config in guild %d",
                channel.id,
                guild_id,
            )
            continue

        role = guild.get_role(settings.ping_role_id)
        if role is None:
            _LOGGER.info("Unknown role %d in guild %d", settings.ping_role_id, guild_id)
            continue

        channel_link = (
            _NINTENDO_YT_CHANNEL
            if event.type is EventType.DIRECT
            else _POKEMON_YT_CHANNEL
        )
        _LOGGER.debug("Notifying guild %d about %r", guild_id, event)
        try:
            topic = (
                f"**{event.topic}**"
                if event.topic is not None
                else "No specific topic known"
            )
            duration = (
                f"Duration: {event.duration} Minutes\n"
                if event.duration is not None
                else ""
            )
            coro = channel.send(
                (
                    f"{role.mention}\n"
                    f"{event.type.to_display_str()} is starting soon!\n"
                    f"Scheduled for {format_dt(event.start_dt, style="s")} "
                    f"({format_dt(event.start_dt, style="R")}).\n"
                    f"{duration}"  # brings its own newline if needed
                    f"Topic: {topic}\n\n"
                    f"Channel link: {channel_link}"
                ),
                allowed_mentions=discord.AllowedMentions(roles=[role]),
            )
            bot.loop.create_task(coro)
        except discord.HTTPException as e:
            _LOGGER.error(
                "Failed to notify guild %d about %r",
                guild_id,
                event,
                exc_info=e,
            )
            continue

    _LOGGER.info("Notified all guilds about %r", event)
    LogDB.log_run(event)
    return None


def _format_dt(dt: datetime) -> str:
    return f"{format_dt(dt, style="F")} ({format_dt(dt, style="R")})"


def _make_upcoming_text(event: Event) -> str:
    duration = (
        f"  Duration: {event.duration} Minutes\n" if event.duration is not None else ""
    )
    topic = (
        f"**{event.topic}**" if event.topic is not None else "No specific topic known"
    )
    return (
        f"**{event.type.to_display_str()}** on {_format_dt(event.start_dt)}\n"
        f"{duration}"  # brings its own newlines if needed
        f"  Topic: {topic}"
    )


class CoreCog(commands.Cog, name="Core"):

    def __init__(self, bot: DirectAnnouncerBot):
        self.bot = bot
        self.scheduler = AsyncIOScheduler(timezone=UTC)

    @override
    async def cog_load(self) -> None:
        self.scraper_task.start()
        self.scheduler.start()

    @override
    async def cog_unload(self) -> None:
        self.scraper_task.stop()
        if self.scheduler.running:
            self.scheduler.shutdown()

    def _schedule_notification(self, event: Event) -> None:
        current_job = self.scheduler.get_job(event.to_job_id())
        assert isinstance(current_job, Job) or current_job is None
        if (current_job is None) or (current_job.next_run_time != event.start_dt):
            _LOGGER.debug(
                "Scheduling job: %r for %r",
                event,
                event.start_dt.isoformat(),
            )
            self.scheduler.add_job(
                _notify_for_event,
                trigger=DateTrigger(
                    event.start_dt - _INTERNAL_NOTIFICATION_OFFSET,
                    timezone=UTC,
                ),
                kwargs={
                    "bot": self.bot,
                    "event": event,
                },
                id=event.to_job_id(),
                name=f"{event.type.to_display_str()} Notification Job",
                misfire_grace_time=60,
                replace_existing=True,
            )
        return None

    def _purge_stale_jobs(self, event_type: EventType, events: list[Event]) -> None:
        keep = {e.to_job_id() for e in events}
        for job in self.scheduler.get_jobs():
            if (
                job.id.startswith(f"{event_type.to_str()}_notify_")
                and job.id not in keep
            ):
                job.remove()

    @tasks.loop(hours=6)
    async def scraper_task(self) -> None:
        try:
            upcoming_directs = await get_upcoming_nintendo_directs()
            for direct in upcoming_directs:
                self._schedule_notification(direct)
        except Exception as e:
            _LOGGER.error("Failed to fetch Directs", exc_info=e)
        else:
            self._purge_stale_jobs(EventType.DIRECT, upcoming_directs)

        upcoming_presents = EventDB.get_events(EventType.POKEMON)
        if upcoming_presents is not None:
            for presents in upcoming_presents:
                self._schedule_notification(presents)
            self._purge_stale_jobs(EventType.POKEMON, upcoming_presents)

    @scraper_task.before_loop
    async def before_scraper_task(self) -> None:
        await self.bot.wait_until_ready()

    @commands.hybrid_group()
    @app_commands.guild_only()
    async def configure(self, _: commands.Context[DirectAnnouncerBot]) -> None:
        pass

    @configure.command(name="channel")
    @app_commands.guild_only()
    async def configure_channel(
        self,
        ctx: commands.Context[DirectAnnouncerBot],
        channel: discord.TextChannel | None = None,
    ) -> None:
        """Show or change the channel in which the bot will ping.

        **Required User Permissions**:

        - Manage Server

        Parameters
        ----------
        ctx : commands.Context[DirectAnnouncerBot]
        channel : discord.TextChannel | None
            (Optional) The new channel to ping in
        """
        if ctx.guild is None:
            return None
        elif isinstance(ctx.author, discord.User):
            return None
        elif not ctx.channel.permissions_for(ctx.author).manage_guild:
            return None

        if channel is None:
            current_channel_id = GuildDB.get_channel(guild_id=ctx.guild.id)
            if current_channel_id is None:
                msg = "No channel currently configured."
            else:
                ch = ctx.guild.get_channel(current_channel_id)
                if ch is None:
                    msg = (
                        "The currently configured channel does not exist. Please "
                        "update the channel."
                    )
                else:
                    msg = f"The bot will notify users in the {ch.mention} channel."

            await ctx.reply(msg)
            return None

        if not channel.permissions_for(ctx.guild.me).send_messages:
            await ctx.reply(
                (
                    f"The bot cannot send messages in {channel.mention}. Please adjust "
                    f"permissions or choose a different text channel."
                ),
            )
            return None

        GuildDB.set_channel(guild_id=ctx.guild.id, channel_id=channel.id)

        await ctx.reply(
            f"The bot will now use the {channel.mention} channel to notify users.",
        )
        return None

    @configure.command(name="directs-role")
    @app_commands.guild_only()
    async def configure_directs_ping_role(
        self,
        ctx: commands.Context[DirectAnnouncerBot],
        role: discord.Role | None = None,
    ) -> None:
        """Show or change the role to ping for Nintendo Directs

        **Required Bot Permissions**:

        - Manage Roles

        **Required User Permissions**:

        - Manage Server

        Parameters
        ----------
        ctx : commands.Context[DirectAnnouncerBot]
        role : discord.Role | None
            (Optional) The new role to ping for Nintendo Directs
        """
        if ctx.guild is None:
            return None
        elif isinstance(ctx.author, discord.User):
            return None
        elif not ctx.channel.permissions_for(ctx.author).manage_guild:
            return None
        elif not ctx.guild.me.guild_permissions.manage_roles:
            await ctx.reply(
                (
                    "The bot cannot currently assign/remove roles, which is required "
                    "for users to be able to subscribe/unsubscribe from pings. Please "
                    "provide the bot with the `Manage Roles` permission."
                ),
            )
            return None

        if role is None:
            current_role_id = GuildDB.get_ping_role(
                guild_id=ctx.guild.id,
                event=EventType.DIRECT,
            )
            if current_role_id is None:
                msg = "No notification role for Nintendo Directs configured."
            else:
                r = ctx.guild.get_role(current_role_id)
                if r is None:
                    msg = (
                        "The currently configured notification role for Nintendo "
                        "Directs does not exist. Please choose a new role."
                    )
                else:
                    msg = (
                        f"The bot will ping the {r.mention} role for Nintendo Directs."
                    )

            await ctx.reply(msg, allowed_mentions=NO_MENTIONS_AT_ALL)
            return None

        if not role.mentionable:
            await ctx.reply(
                (
                    "The bot cannot mention this role. Please adjust the mentioning "
                    "permissions on this role or choose a different one."
                ),
            )
            return None

        GuildDB.set_ping_role(
            guild_id=ctx.guild.id,
            event=EventType.DIRECT,
            role_id=role.id,
        )

        await ctx.reply(
            (
                f"The bot will now use the {role.mention} role to notify users about "
                f"Nintendo Directs."
            ),
            allowed_mentions=NO_MENTIONS_AT_ALL,
        )
        return None

    @configure.command(name="pokemon-role")
    @app_commands.guild_only()
    async def configure_pokemon_ping_role(
        self,
        ctx: commands.Context[DirectAnnouncerBot],
        role: discord.Role | None = None,
    ) -> None:
        """Show or change the role to ping for Pokémon Presents

        **Required Bot Permissions**:

        - Manage Roles

        **Required User Permissions**:

        - Manage Server

        Parameters
        ----------
        ctx : commands.Context[DirectAnnouncerBot]
        role : discord.Role | None
            (Optional) The new role to ping for Pokémon Presents
        """
        if ctx.guild is None:
            return None
        elif isinstance(ctx.author, discord.User):
            return None
        elif not ctx.channel.permissions_for(ctx.author).manage_guild:
            return None
        elif not ctx.guild.me.guild_permissions.manage_roles:
            await ctx.reply(
                (
                    "The bot cannot currently assign/remove roles, which is required "
                    "for users to be able to subscribe/unsubscribe from pings. Please "
                    "provide the bot with the `Manage Roles` permission."
                ),
            )
            return None

        if role is None:
            current_role_id = GuildDB.get_ping_role(
                guild_id=ctx.guild.id,
                event=EventType.POKEMON,
            )
            if current_role_id is None:
                msg = "No notification role for Pokémon Presents configured."
            else:
                r = ctx.guild.get_role(current_role_id)
                if r is None:
                    msg = (
                        "The currently configured notification role for Pokémon "
                        "Presents does not exist. Please choose a new role."
                    )
                else:
                    msg = (
                        f"The bot will ping the {r.mention} role for Pokémon Presents."
                    )

            await ctx.reply(msg, allowed_mentions=NO_MENTIONS_AT_ALL)
            return None

        if not role.mentionable:
            await ctx.reply(
                (
                    "The bot cannot mention this role. Please adjust the mentioning "
                    "permissions on this role or choose a different one."
                ),
            )
            return None

        GuildDB.set_ping_role(
            guild_id=ctx.guild.id,
            event=EventType.POKEMON,
            role_id=role.id,
        )

        await ctx.reply(
            (
                f"The bot will now use the {role.mention} role to notify users about "
                f"Pokémon Presents."
            ),
            allowed_mentions=NO_MENTIONS_AT_ALL,
        )
        return None

    @configure.command(name="directs")
    @app_commands.guild_only()
    async def configure_directs(
        self,
        ctx: commands.Context[DirectAnnouncerBot],
        enabled: bool | None = None,
    ) -> None:
        """Show or toggle notifications for Nintendo Directs for this server

        **Required User Permissions**:

        - Manage Server

        Parameters
        ----------
        ctx : commands.Context[DirectAnnouncerBot]
        enabled : bool | None
            (Optional) Allow/disallow Nintendo Directs
        """
        if ctx.guild is None:
            return None
        elif isinstance(ctx.author, discord.User):
            return None
        elif not ctx.channel.permissions_for(ctx.author).manage_guild:
            return None

        if enabled is None:
            directs_enabled = GuildDB.get_pings_enabled(
                guild_id=ctx.guild.id,
                event=EventType.DIRECT,
            )
            state_str = "enabled" if directs_enabled else "disabled"
            msg = f"Nintendo Direct notifications are currently **{state_str}**."

            await ctx.reply(msg)
            return None

        GuildDB.set_pings_enabled(
            guild_id=ctx.guild.id,
            event=EventType.DIRECT,
            pings_enabled=enabled,
        )

        action = "Enabled" if enabled else "Disabled"
        await ctx.reply(f"{action} notifications for Nintendo Directs.")
        return None

    @configure.command(name="pokemon")
    @app_commands.guild_only()
    async def configure_pokemon(
        self,
        ctx: commands.Context[DirectAnnouncerBot],
        enabled: bool | None = None,
    ) -> None:
        """Show or toggle notifications for Pokémon Presents for this server

        **Required User Permissions**:

        - Manage Server

        Parameters
        ----------
        ctx : commands.Context[DirectAnnouncerBot]
        enabled : bool | None
            (Optional) Allow/disallow Pokémon Presents
        """
        if ctx.guild is None:
            return None
        elif isinstance(ctx.author, discord.User):
            return None
        elif not ctx.channel.permissions_for(ctx.author).manage_guild:
            return None

        if enabled is None:
            pokemon_enabled = GuildDB.get_pings_enabled(
                guild_id=ctx.guild.id,
                event=EventType.POKEMON,
            )
            state_str = "enabled" if pokemon_enabled else "disabled"
            msg = f"Pokémon Presents notifications are currently **{state_str}**."

            await ctx.reply(msg)
            return None

        GuildDB.set_pings_enabled(
            guild_id=ctx.guild.id,
            event=EventType.POKEMON,
            pings_enabled=enabled,
        )

        action = "Enabled" if enabled else "Disabled"
        await ctx.reply(f"{action} notifications for Pokémon Presents.")
        return None

    @commands.hybrid_group()
    @app_commands.guild_only()
    async def subscribe(self, _: commands.Context[DirectAnnouncerBot]) -> None:
        pass

    @subscribe.command(name="directs", aliases=["direct"])
    @app_commands.guild_only()
    async def subscribe_directs(
        self,
        ctx: commands.Context[DirectAnnouncerBot],
    ) -> None:
        """Subscribe to Nintendo Directs notifications

        **Required Bot Permissions**:

        - Manage Roles

        Parameters
        ----------
        ctx : commands.Context[DirectAnnouncerBot]
        """
        if ctx.guild is None:
            return None
        elif isinstance(ctx.author, discord.User):
            return None
        elif not ctx.guild.me.guild_permissions.manage_roles:
            await ctx.reply(
                (
                    "The bot cannot currently assign/remove roles, which is required "
                    "for users to be able to subscribe/unsubscribe from pings. Please "
                    "provide the bot with the `Manage Roles` permission."
                ),
            )
            return None

        directs_enabled = GuildDB.get_pings_enabled(
            guild_id=ctx.guild.id,
            event=EventType.DIRECT,
        )
        if not directs_enabled:
            await ctx.reply(
                (
                    "This server has not enabled notifications for Nintendo Directs so "
                    "you cannot subscribe to them."
                ),
            )
            return None

        role_id = GuildDB.get_ping_role(
            guild_id=ctx.guild.id,
            event=EventType.DIRECT,
        )
        if role_id is None:
            await ctx.reply(
                (
                    "This server has not configured a notification role for Nintendo "
                    "Directs so you cannot subscribe to them."
                ),
            )
            return None
        elif role_id in [r.id for r in ctx.author.roles]:
            await ctx.reply(
                (
                    "You are currently subscribed to Nintendo Directs. Use "
                    "`/unsubscribe directs` to unsubscribe."
                ),
            )
            return None

        try:
            await ctx.author.add_roles(
                discord.Object(id=role_id),
                reason="Subscribed to Nintendo Direct notifications",
            )
        except discord.HTTPException:
            await ctx.reply(
                (
                    "An error occurred trying to assign you the Nintendo Directs ping "
                    "role."
                ),
            )
            return None

        await ctx.reply("Successfully subscribed you to Nintendo Direct notifications.")
        return None

    @subscribe.command(name="pokemon")
    @app_commands.guild_only()
    async def subscribe_pokemon(
        self,
        ctx: commands.Context[DirectAnnouncerBot],
    ) -> None:
        """Subscribe to Pokémon Presents notifications

        **Required Bot Permissions**:

        - Manage Roles

        Parameters
        ----------
        ctx : commands.Context[DirectAnnouncerBot]
        """
        if ctx.guild is None:
            return None
        elif isinstance(ctx.author, discord.User):
            return None
        elif not ctx.guild.me.guild_permissions.manage_roles:
            await ctx.reply(
                (
                    "The bot cannot currently assign/remove roles, which is required "
                    "for users to be able to subscribe/unsubscribe from pings. Please "
                    "provide the bot with the `Manage Roles` permission."
                ),
            )
            return None

        pokemon_enabled = GuildDB.get_pings_enabled(
            guild_id=ctx.guild.id,
            event=EventType.POKEMON,
        )
        if not pokemon_enabled:
            await ctx.reply(
                (
                    "This server has not enabled notifications for Pokémon Presents so "
                    "you cannot subscribe to them."
                ),
            )
            return None

        role_id = GuildDB.get_ping_role(
            guild_id=ctx.guild.id,
            event=EventType.POKEMON,
        )
        if role_id is None:
            await ctx.reply(
                (
                    "This server has not configured a notification role for Pokémon "
                    "Presents so you cannot subscribe to them."
                ),
            )
            return None
        elif role_id in [r.id for r in ctx.author.roles]:
            await ctx.reply(
                (
                    "You are currently subscribed to Pokémon Presents. Use "
                    "`/unsubscribe directs` to unsubscribe."
                ),
            )
            return None

        try:
            await ctx.author.add_roles(
                discord.Object(id=role_id),
                reason="Subscribed to Pokémon Presents notifications",
            )
        except discord.HTTPException:
            await ctx.reply(
                (
                    "An error occurred trying to assign you the Pokémon Presents ping "
                    "role."
                ),
            )
            return None

        await ctx.reply(
            "Successfully subscribed you to Pokémon Presents notifications.",
        )
        return None

    @commands.hybrid_group()
    @app_commands.guild_only()
    async def unsubscribe(self, _: commands.Context[DirectAnnouncerBot]) -> None:
        pass

    @unsubscribe.command(name="directs")
    @app_commands.guild_only()
    async def unsubscribe_directs(
        self,
        ctx: commands.Context[DirectAnnouncerBot],
    ) -> None:
        """Unsubscribe from Nintendo Direct notifications

        **Required Bot Permissions**:

        - Manage Roles

        Parameters
        ----------
        ctx : commands.Context[DirectAnnouncerBot]
        """
        if ctx.guild is None:
            return None
        elif isinstance(ctx.author, discord.User):
            return None
        elif not ctx.guild.me.guild_permissions.manage_roles:
            await ctx.reply(
                (
                    "The bot cannot currently assign/remove roles, which is required "
                    "for users to be able to subscribe/unsubscribe from pings. Please "
                    "provide the bot with the `Manage Roles` permission."
                ),
            )
            return None

        directs_enabled = GuildDB.get_pings_enabled(
            guild_id=ctx.guild.id,
            event=EventType.DIRECT,
        )
        if not directs_enabled:
            await ctx.reply(
                (
                    "This server has not enabled notifications for Nintendo Directs so "
                    "you cannot unsubscribe from them."
                ),
            )
            return None

        role_id = GuildDB.get_ping_role(
            guild_id=ctx.guild.id,
            event=EventType.DIRECT,
        )
        if role_id is None:
            await ctx.reply(
                (
                    "This server has not configured notifications for Nintendo "
                    "Directs, so you cannot unsubscribe from them."
                ),
            )
            return None
        elif role_id not in [r.id for r in ctx.author.roles]:
            await ctx.reply(
                (
                    "You are not currently subscribed to Nintendo Direct "
                    "notifications. Use `/subscribe directs` to subscribe."
                ),
            )
            return None

        try:
            await ctx.author.remove_roles(discord.Object(id=role_id))
        except discord.HTTPException:
            await ctx.reply(
                (
                    "An error occurred trying to remove you from the Nintendo Directs "
                    "notification role."
                ),
            )
            return None

        await ctx.reply(
            "Successfully unsubscribed you from Nintendo Direct notifications.",
        )
        return None

    @unsubscribe.command(name="pokemon")
    @app_commands.guild_only()
    async def unsubscribe_pokemon(
        self,
        ctx: commands.Context[DirectAnnouncerBot],
    ) -> None:
        """Unsubscribe from Pokémon Presents notifications

        **Required Bot Permissions**:

        - Manage Roles

        Parameters
        ----------
        ctx : commands.Context[DirectAnnouncerBot]
        """
        if ctx.guild is None:
            return None
        elif isinstance(ctx.author, discord.User):
            return None
        elif not ctx.guild.me.guild_permissions.manage_roles:
            await ctx.reply(
                (
                    "The bot cannot currently assign/remove roles, which is required "
                    "for users to be able to subscribe/unsubscribe from pings. Please "
                    "provide the bot with the `Manage Roles` permission."
                ),
            )
            return None

        directs_enabled = GuildDB.get_pings_enabled(
            guild_id=ctx.guild.id,
            event=EventType.POKEMON,
        )
        if not directs_enabled:
            await ctx.reply(
                (
                    "This server has not enabled notifications for Pokémon Presents so "
                    "you cannot unsubscribe from them."
                ),
            )
            return None

        role_id = GuildDB.get_ping_role(
            guild_id=ctx.guild.id,
            event=EventType.POKEMON,
        )
        if role_id is None:
            await ctx.reply(
                (
                    "This server has not configured notifications for Pokémon "
                    "Presents, so you cannot unsubscribe from them."
                ),
            )
            return None
        elif role_id not in [r.id for r in ctx.author.roles]:
            await ctx.reply(
                (
                    "You are not currently subscribed to Pokémon Presents "
                    "notifications. Use `/subscribe directs` to subscribe."
                ),
            )
            return None

        try:
            await ctx.author.remove_roles(discord.Object(id=role_id))
        except discord.HTTPException:
            await ctx.reply(
                (
                    "An error occurred trying to remove you from the Pokémon Presents "
                    "notification role."
                ),
            )
            return None

        await ctx.reply(
            "Successfully unsubscribed you from Pokémon Presents notifications.",
        )
        return None

    @commands.hybrid_command()
    @app_commands.guild_only()
    async def upcoming(self, ctx: commands.Context[DirectAnnouncerBot]) -> None:
        """Show upcoming events, if any

        Parameters
        ----------
        ctx : commands.Context[DirectAnnouncerBot]
        """
        if ctx.guild is None:
            return None

        now = datetime.now(UTC)

        direct_events = EventDB.get_events(EventType.DIRECT)
        pokemon_events = EventDB.get_events(EventType.POKEMON)

        msgs: list[str] = []

        if direct_events is not None and len(direct_events) > 0:
            for direct in direct_events:
                if direct.start_dt > now:
                    msgs.append(_make_upcoming_text(direct))

        if pokemon_events is not None and len(pokemon_events) > 0:
            for pokemon in pokemon_events:
                if pokemon.start_dt > now:
                    msgs.append(_make_upcoming_text(pokemon))

        if len(msgs) == 0:
            msg = "None at this time"
        else:
            # Discord does automatic list numbering even if everything is "1."
            msg = f"1. {"\n1. ".join(msgs)}"

        out = (
            f"__Upcoming Events__\n\n"
            f"{msg.strip()}"
            f"\n\n-# Please note that it may take a bit for new events to be found."
        )

        await ctx.reply(out)
        return None

    @commands.command(hidden=True, aliases=["debug", "state"])
    async def jobs(self, ctx: commands.Context[DirectAnnouncerBot]) -> None:
        if ctx.author.id != DEV_ID or ctx.guild is None or ctx.guild.id != DEV_GUILD:
            return None

        jobs: list[Job] = self.scheduler.get_jobs()
        jobs.sort(key=lambda j: j.next_run_time)
        job_strs: list[str] = []
        for idx, job in enumerate(jobs, start=1):
            run_dt: datetime = job.next_run_time
            job_strs.append(
                (
                    f"{idx}. Scheduled job `{job.id}`:\n"
                    f"  Name: `{job.name}`\n"
                    f"  Next run time: `{run_dt.isoformat()}` "
                    f"({format_dt(run_dt, style="s")}) ({format_dt(run_dt, style="R")})"
                ),
            )

        msg = "" + "\n---\n".join(job_strs).strip()

        if msg.strip() == "":
            msg = "No jobs currently scheduled."

        await ctx.reply(msg)
        return None

    @commands.command(hidden=True)
    async def restart(self, ctx: commands.Context[DirectAnnouncerBot]) -> None:
        if ctx.author.id != DEV_ID or ctx.guild is None or ctx.guild.id != DEV_GUILD:
            return None

        self.scraper_task.restart()

        await ctx.reply("Background task restarted successfully.")
        return None

    @commands.hybrid_command()
    @app_commands.guild_only()
    @app_commands.guilds(DEV_GUILD)
    async def schedule(
        self,
        ctx: commands.Context[DirectAnnouncerBot],
        kind: Literal["direct", "pokemon"],
        timestamp: int,
        topic: str,
        duration: int,
    ) -> None:
        if ctx.author.id != DEV_ID or ctx.guild is None or ctx.guild.id != DEV_GUILD:
            return None

        kind_str = kind.casefold()
        if kind_str == "direct":
            event_type = EventType.DIRECT
        elif kind_str == "pokemon":
            event_type = EventType.POKEMON
        else:
            await ctx.reply(f"Unknown event {kind!r}")
            return None

        event_dt = datetime.fromtimestamp(timestamp, UTC)
        if datetime.now(UTC) > event_dt:
            await ctx.reply("New events must be in the future!")
            return None

        formatted_dt = format_dt(event_dt, style="S")

        confirmation_view = EditConfirmationView()
        msg = await ctx.reply(
            (
                f"Is this {event_type.to_display_str()} date correct?\n"
                f"{formatted_dt}\n\n"
                f"Is this topic correct?\n"
                f"> {topic}\n\n"
                f"Is this duration correct?\n"
                f"**{duration}** Minutes"
            ),
            view=confirmation_view,
        )

        await confirmation_view.wait()
        if confirmation_view.confirmed is None:
            await msg.edit(view=None)
            return None
        elif not confirmation_view.confirmed:
            await msg.edit(content=f"{msg.content}\n\nCancelled.", view=None)
            return None

        stored_events = EventDB.get_events(event_type)
        if stored_events is not None and any(
            e.start_dt == event_dt for e in stored_events
        ):
            await msg.edit(
                content=f"A {event_type} is already scheduled for {formatted_dt}.",
                view=None,
            )
            return None

        event = Event(
            type=event_type,
            start_dt=event_dt,
            topic=topic,
            duration=duration,
        )

        EventDB.store_manual_event(event)
        self._schedule_notification(event)

        await msg.edit(
            content=(
                f"Scheduled {event.type.to_display_str()} for {formatted_dt} "
                f"(Duration: {duration} Minutes).\n"
                f"Topic: {topic}"
            ),
            view=None,
        )
        return None


async def setup(bot: DirectAnnouncerBot) -> None:
    await bot.add_cog(CoreCog(bot))
