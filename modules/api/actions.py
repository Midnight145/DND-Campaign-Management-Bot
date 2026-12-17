"""
Campaign actions shared by the web API (officer actions) and the website request/approval flow.
Every action runs under bot.mutex and reports to the staff botspam channel, like the bot commands do.
"""
import datetime
import json
import typing
from typing import TYPE_CHECKING

import discord

from modules.CampaignInfo import CampaignInfo
from modules.FakeMember import FakeMember

if TYPE_CHECKING:
    from DNDBot import DNDBot

DM_ACTIONS = {"end", "pause", "resume", "lock", "unlock", "update"}
PLAYER_ACTIONS = {"leave"}

ACTION_LABELS = {
    "leave": "Leave Campaign",
    "end": "End Campaign",
    "pause": "Pause Campaign",
    "resume": "Resume Campaign",
    "lock": "Lock Campaign",
    "unlock": "Unlock Campaign",
    "update": "Update Max Players",
}

# fields that can be edited directly from the website, same list as the update_campaign command
EDITABLE_FIELDS = {"name", "min_players", "max_players", "info_message", "location", "playstyle", "session_length",
                   "meeting_frequency", "meeting_day", "meeting_time", "meeting_date", "system",
                   "new_player_friendly"}

CREATE_REQUESTS_TABLE = ("CREATE TABLE IF NOT EXISTS action_requests (id INTEGER PRIMARY KEY, campaign INTEGER, "
                         "requester INTEGER, action TEXT, reasons TEXT, elaboration TEXT, new_player_count INTEGER, "
                         "status TEXT DEFAULT 'pending', message_id INTEGER, created INTEGER, resolved_by INTEGER)")

# audit log of changes made through the API. actor is the officer's Discord ID, or 0 for an API token.
# the campaign name is kept because ended campaigns are deleted from the campaigns table
CREATE_HISTORY_TABLE = ("CREATE TABLE IF NOT EXISTS campaign_history (id INTEGER PRIMARY KEY, campaign INTEGER, "
                        "campaign_name TEXT, actor INTEGER, action TEXT, details TEXT, created INTEGER)")

ONE_SHOT = "Once (one-shot)"
SCHEDULE_FIELDS = {"meeting_frequency", "meeting_day", "meeting_date", "location"}


class ActionError(Exception):
    pass


def log_channel(bot: 'DNDBot') -> discord.TextChannel:
    return bot.get_channel(bot.config["staff_botspam"])


def request_channel_id(bot: 'DNDBot') -> int:
    """Where website action requests are posted for approval, staff botspam unless configured"""
    return bot.config.get("campaign_action_channel", bot.config["staff_botspam"])


def request_channel(bot: 'DNDBot') -> discord.TextChannel:
    return bot.get_channel(request_channel_id(bot))


def get_member_or_fake(guild: discord.Guild, user_id: int) -> typing.Union[discord.Member, FakeMember]:
    return guild.get_member(user_id) or FakeMember(user_id)


def now() -> int:
    return int(datetime.datetime.now(datetime.timezone.utc).timestamp())


def record_history(bot: 'DNDBot', campaign: CampaignInfo, actor: int, action: str, details: dict = None):
    """Adds an entry to campaign_history and commits. Caller should hold bot.mutex."""
    bot.db.execute("INSERT INTO campaign_history (campaign, campaign_name, actor, action, details, created) "
                   "VALUES (?, ?, ?, ?, ?, ?)",
                   (campaign.id, campaign.name, actor, action, json.dumps(details or {}), now()))
    bot.connection.commit()


def validate_schedule(campaign: dict):
    """
    Same rules as campaign creation: play-by-post (text-based) campaigns have no schedule, one-shots have a meeting
    date and no day, and everything else has a meeting day and no date.
    """
    if "text-based" in (campaign.get("location") or "").lower():
        return
    day, date = campaign.get("meeting_day"), campaign.get("meeting_date")
    if campaign.get("meeting_frequency") == ONE_SHOT:
        if not date:
            raise ActionError("One-shots need a meeting date")
        if day:
            raise ActionError("One-shots use a meeting date, not a meeting day")
    else:
        if not day:
            raise ActionError("Recurring campaigns need a meeting day")
        if date:
            raise ActionError("Only one-shots have a meeting date, recurring campaigns use a meeting day")


async def perform(bot: 'DNDBot', campaign: CampaignInfo, action: str, subject_id: int = 0, reason: str = "",
                  new_player_count: typing.Optional[int] = None, actor: int = 0, request_id: int = None):
    """
    Runs a campaign action. Caller must not hold bot.mutex.
    :param subject_id: The player affected, only used by "leave"
    :param actor: Who did it, for the history log
    :param request_id: The action request this came from, if any
    """
    channel = log_channel(bot)
    async with bot.mutex:
        if action in ("lock", "unlock"):
            await bot.CampaignManager.update_lock_status(channel, campaign.id, 1 if action == "lock" else 0)
        elif action in ("pause", "resume"):
            await bot.CampaignManager.pause_resume_campaign(channel, campaign, action)
        elif action == "end":
            await bot.CampaignManager.delete_campaign(channel, campaign, reason or "Campaign ended")
        elif action == "update":
            if not new_player_count or new_player_count < 1:
                raise ActionError("new_player_count must be a positive integer")
            await bot.CampaignPlayerManager.set_max_player_count(channel, campaign.id, new_player_count)
        elif action == "leave":
            await bot.CampaignPlayerManager.remove_player(channel, get_member_or_fake(channel.guild, subject_id),
                                                         campaign.id)
        else:
            raise ActionError(f"Unknown action {action}")
        # some of the manager methods (pause/resume) don't commit themselves
        bot.connection.commit()
        details = {}
        if reason:
            details["reason"] = reason
        if action == "update":
            details["max_players"] = [campaign.max_players, new_player_count]
        if action == "leave":
            details["player"] = subject_id
        if request_id is not None:
            details["request"] = request_id
        record_history(bot, campaign, actor, action, details)


async def add_player(bot: 'DNDBot', campaign: CampaignInfo, member: discord.Member, force: bool = False,
                     actor: int = 0):
    """Adds a player, promoting them from the waitlist if they're on it. Waitlists them if full and not forced."""
    channel = log_channel(bot)
    async with bot.mutex:
        waitlist = bot.CampaignSQLHelper.get_waitlist(campaign) or []
        waitlisted = any(i["id"] == member.id for i in waitlist)
        await bot.CampaignPlayerManager.add_player(channel, member, campaign.id, waitlisted=waitlisted, force=force)
        record_history(bot, campaign, actor, "promote_player" if waitlisted else "add_player",
                       {"player": member.id, "force": force})


async def remove_player(bot: 'DNDBot', campaign: CampaignInfo, user_id: int, actor: int = 0):
    """Removes a player or waitlisted player from a campaign."""
    channel = log_channel(bot)
    async with bot.mutex:
        row = bot.db.execute("SELECT waitlisted FROM players WHERE id = ? AND campaign = ?",
                             (user_id, campaign.id)).fetchone()
        if row is None:
            raise ActionError("Player is not in this campaign")
        member = get_member_or_fake(channel.guild, user_id)
        if row["waitlisted"]:
            bot.CampaignSQLHelper.remove_waitlisted_player(campaign, member)
            bot.connection.commit()
            await channel.send(f"Removed {member.display_name} from the waitlist for {campaign.name} (website).")
        else:
            await bot.CampaignPlayerManager.remove_player(channel, member, campaign.id)
        record_history(bot, campaign, actor, "remove_player",
                       {"player": user_id, "waitlisted": bool(row["waitlisted"])})


async def update_fields(bot: 'DNDBot', campaign: CampaignInfo, fields: dict, actor: int = 0):
    bad = set(fields) - EDITABLE_FIELDS
    if bad:
        raise ActionError(f"Fields cannot be edited: {', '.join(sorted(bad))}")
    async with bot.mutex:
        current = bot.db.execute("SELECT * FROM campaigns WHERE id = ?", (campaign.id,)).fetchone()
        # only check the schedule when it's being changed, so unrelated edits still work on old campaigns
        if SCHEDULE_FIELDS & set(fields):
            validate_schedule({**current, **fields})
        changes = {key: [current[key], value] for key, value in fields.items() if current[key] != value}
        if not changes:
            return
        for key in changes:
            if not bot.CampaignSQLHelper.set_campaign_field(campaign, key, fields[key]):
                bot.connection.rollback()
                raise ActionError(f"Failed to set {key}")
        bot.connection.commit()
        record_history(bot, campaign, actor, "edit", changes)
    await log_channel(bot).send(f"Campaign {campaign.name} updated from the website: "
                                + ", ".join(f"{k}={v!r}" for k, (_, v) in changes.items()))


def request_embed(campaign: CampaignInfo, request: dict) -> discord.Embed:
    embed = discord.Embed(
        title=f"Website Action Request - {ACTION_LABELS[request['action']]}",
        color=discord.Color.orange(),
        timestamp=datetime.datetime.fromtimestamp(request["created"], datetime.timezone.utc),
    )
    embed.add_field(name="Campaign", value=f"{campaign.name} ({campaign.id})")
    embed.add_field(name="Requested by", value=f"<@{request['requester']}> ({request['requester']})")
    if request["action"] == "update":
        embed.add_field(name="New Max Players", value=str(request["new_player_count"]))
    reasons = json.loads(request["reasons"] or "[]")
    if reasons:
        embed.add_field(name="Reasons", value="\n".join(reasons)[:1024], inline=False)
    if request["elaboration"]:
        embed.add_field(name="Elaboration", value=request["elaboration"][:1024], inline=False)
    embed.set_footer(text=f"Request #{request['id']} - officers react ✅ to approve or ❌ to deny, or use the website")
    return embed


async def create_request(bot: 'DNDBot', campaign: CampaignInfo, requester: int, action: str,
                         reasons: list[str], elaboration: str, new_player_count: typing.Optional[int]) -> dict:
    if action == "update" and (not new_player_count or new_player_count < 1):
        raise ActionError("new_player_count must be a positive integer")
    async with bot.mutex:
        existing = bot.db.execute("SELECT id FROM action_requests WHERE campaign = ? AND requester = ? AND action = ? "
                                  "AND status = 'pending'", (campaign.id, requester, action)).fetchone()
        if existing:
            raise ActionError(f"You already have a pending {ACTION_LABELS[action].lower()} request for this campaign")
        created = now()
        bot.db.execute("INSERT INTO action_requests (campaign, requester, action, reasons, elaboration, "
                       "new_player_count, created) VALUES (?, ?, ?, ?, ?, ?, ?)",
                       (campaign.id, requester, action, json.dumps(reasons or []), elaboration or "",
                        new_player_count, created))
        request_id = bot.db.lastrowid
        bot.connection.commit()
        request = bot.db.execute("SELECT * FROM action_requests WHERE id = ?", (request_id,)).fetchone()

    message = await request_channel(bot).send(embed=request_embed(campaign, request))
    await message.add_reaction("✅")
    await message.add_reaction("❌")
    async with bot.mutex:
        bot.db.execute("UPDATE action_requests SET message_id = ? WHERE id = ?", (message.id, request_id))
        bot.connection.commit()
    request["message_id"] = message.id
    return request


async def resolve_request(bot: 'DNDBot', request_id: int, approve: bool, resolver: int) -> dict:
    """Approves (and performs) or denies a pending request. Returns the updated request row."""
    async with bot.mutex:
        request = bot.db.execute("SELECT * FROM action_requests WHERE id = ?", (request_id,)).fetchone()
        if request is None:
            raise ActionError("Request not found")
        if request["status"] != "pending":
            raise ActionError(f"Request is already {request['status']}")
        # claim it before releasing the mutex so a second approval can't run it twice
        bot.db.execute("UPDATE action_requests SET status = 'processing', resolved_by = ? WHERE id = ?",
                       (resolver, request_id))
        bot.connection.commit()
        campaign = bot.CampaignSQLHelper.select_campaign(request["campaign"])

    new_status = "denied"
    try:
        if approve:
            if campaign is None:
                raise ActionError("Campaign no longer exists")
            await perform(bot, campaign, request["action"], subject_id=request["requester"],
                          reason="\n".join(json.loads(request["reasons"] or "[]")) or request["elaboration"],
                          new_player_count=request["new_player_count"], actor=resolver, request_id=request_id)
            new_status = "approved"
    except Exception:
        new_status = "failed"
        raise
    finally:
        async with bot.mutex:
            bot.db.execute("UPDATE action_requests SET status = ? WHERE id = ?", (new_status, request_id))
            # approvals are logged by perform as the action itself
            if new_status != "approved":
                record_history(bot, campaign or CampaignInfo(id=request["campaign"]), resolver,
                               "request_" + new_status,
                               {"request": request_id, "requested": request["action"],
                                "requester": request["requester"]})
            bot.connection.commit()
        await _mark_message(bot, request, campaign, new_status, resolver)

    request["status"] = new_status
    request["resolved_by"] = resolver
    return request


async def _mark_message(bot: 'DNDBot', request: dict, campaign: typing.Optional[CampaignInfo], new_status: str,
                        resolver: int):
    if not request["message_id"]:
        return
    try:
        message = await request_channel(bot).fetch_message(request["message_id"])
        name = campaign.name if campaign else request["campaign"]
        await message.edit(content=f"Request #{request['id']} ({ACTION_LABELS[request['action']]}, {name}) "
                                   f"{new_status} by <@{resolver}>.", embed=None)
        await message.clear_reactions()
    except discord.HTTPException:
        pass
