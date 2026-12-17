import datetime
import json
import typing

import discord
from fastapi import Response, status, APIRouter, Depends

from DNDBot import DNDBot
from modules.api.Permissions import permissions, Permissions
from . import actions
from .auth import Caller, Identity, get_caller
from .returned_structs import UserInfo
from .structs import CampaignApplication, PartialCampaignInfo, CampaignActionRequest, UserUpdateRequest, \
    UserUpdateManyRequest, CampaignAction, CampaignManageRequest, CampaignFieldUpdate, PlayerAddRequest
from modules import CampaignInfo

router = APIRouter()
# noinspection PyTypeChecker
guild: discord.Guild = None


def init_guild():
    global guild
    if guild is None:
        guild = DNDBot.instance.get_guild(DNDBot.instance.config["server"])


def lookup_campaign(campaign_id: typing.Union[int, str]) -> typing.Optional[CampaignInfo]:
    try:
        campaign_id = int(campaign_id)
    except ValueError:
        pass
    return DNDBot.instance.CampaignSQLHelper.select_campaign(campaign_id)


def campaign_response(row: dict) -> dict:
    """Adds DM names, player lists, and date_created to a campaigns row"""
    players = DNDBot.instance.db.execute("SELECT * FROM players WHERE campaign = ?", (row["id"],)).fetchall()
    row["players"] = [i["id"] for i in players if i["waitlisted"] == 0]
    row["waitlist"] = [i["id"] for i in players if i["waitlisted"] == 1]
    dm = guild.get_member(row["dm"])
    row["dm_username"] = dm.name if dm else "Unknown"
    row["dm_nickname"] = dm.display_name if dm else "Unknown"
    row["date_created"] = row["timestamp"]
    return row


def actor_id(caller: Caller) -> int:
    """Who to record in the history log: the officer's Discord ID, or 0 for an API token"""
    return caller.identity.id if caller.identity else 0


def with_names(rows: list[dict], *id_fields: str) -> list[dict]:
    """Adds <field>_name (server display name, or None if they've left) for each user ID field"""
    init_guild()
    for row in rows:
        for field in id_fields:
            member = guild.get_member(row[field]) if row.get(field) else None
            row[field + "_name"] = member.display_name if member else None
    return rows


def is_self(identity: Identity, user_id: int = 0, **_) -> bool:
    return identity.id == user_id


def is_campaign_dm(identity: Identity, campaign_id=None, **_) -> bool:
    campaign = lookup_campaign(campaign_id)
    return campaign is not None and campaign.dm == identity.id


def error(response: Response, code: int, message: str) -> str:
    response.status_code = code
    return json.dumps({"error": message})


async def get_user_helper(user_id: int) -> (str, int):
    try:
        user = await guild.fetch_member(user_id)
    except discord.NotFound:
        user = None
    user_info = DNDBot.instance.db.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
    if user_info is None:
        user_info = {"first_name": "", "last_name": "", "unt_email": "", "unt_student": 0, "playstyle": ""}

    resp = UserInfo()
    resp.id = user_id
    resp.campaigns_player = []
    resp.campaigns_dm = []
    resp.warnings = {}
    resp.first_name = user_info["first_name"]
    resp.last_name = user_info["last_name"]
    resp.unt_email = user_info["unt_email"]
    resp.unt_student = bool(user_info["unt_student"])
    resp.playstyle = user_info["playstyle"]

    res = DNDBot.instance.db.execute("select id, reason from warns where member = ?", (user_id,)).fetchall()
    for i in res:
        resp.warnings[i["id"]] = i["reason"]

    if user is None:
        try:
            user = await DNDBot.instance.fetch_user(user_id)
        except discord.NotFound:
            return json.dumps({"error": "User not found"}), 404
        resp.name = user.name
        resp.discriminator = user.discriminator
        resp.nickname = user.display_name
        return json.dumps(resp.__dict__), 200

    resp.name = user.name
    resp.discriminator = user.discriminator
    resp.nickname = user.display_name

    officer_role = guild.get_role(DNDBot.instance.config["officer_role"])
    developer_role = guild.get_role(DNDBot.instance.config["developer_role"])
    verified_role = guild.get_role(DNDBot.instance.config["verified_role"])
    guest_role = guild.get_role(DNDBot.instance.config["guest_role"])
    player_role = guild.get_role(DNDBot.instance.config["member_role"])
    dm_role = guild.get_role(DNDBot.instance.config["dm_role"])
    banned_player_role = guild.get_role(DNDBot.instance.config["banned_player_role"])
    banned_dm_role = guild.get_role(DNDBot.instance.config["banned_dm_role"])

    resp.in_discord = True
    resp.officer = officer_role in user.roles
    resp.developer = developer_role in user.roles
    resp.verified = verified_role in user.roles
    resp.guest = guest_role in user.roles
    resp.player = player_role in user.roles
    resp.dm = dm_role in user.roles
    resp.banned_player = banned_player_role in user.roles
    resp.banned_dm = banned_dm_role in user.roles
    resp.joined = user.joined_at.isoformat()

    res = DNDBot.instance.db.execute("select * from campaigns where dm = ?", (user.id,)).fetchall()
    for i in res:
        resp.campaigns_dm.append(i["id"])
    res = DNDBot.instance.db.execute("select * from players where id = ? and waitlisted = 0", (user.id,)).fetchall()
    for i in res:
        resp.campaigns_player.append(i["campaign"])

    return json.dumps(resp.__dict__), 200


@router.get("/images/{cid}")
async def get_image(cid: str):
    with open(f"/home/ryan/Development/CAGBot/images/{cid}.png", "rb") as file:
        return Response(file.read(), media_type="image/png")


# Campaign listings are public, they're shown on the website's campaigns page to logged-out visitors

@router.get("/campaigns")
async def get_campaigns():
    init_guild()
    return json.dumps([campaign_response(row) for row in DNDBot.instance.CampaignSQLHelper.get_campaigns()])


@router.get("/campaigns/getmany/{id_list}")
async def get_many_campaign(id_list: str, response: Response):
    init_guild()
    if '[' in id_list:
        id_list = id_list[1:-1]
    if id_list == "":
        return json.dumps({})
    try:
        campaign_ids = [int(i) for i in id_list.split(",")]
    except ValueError:
        return error(response, status.HTTP_400_BAD_REQUEST, "IDs must be valid integers.")
    campaigns = []
    for campaign_id in campaign_ids:
        row = DNDBot.instance.db.execute("SELECT * FROM campaigns WHERE id = ?", (campaign_id,)).fetchone()
        if row is None:
            return error(response, status.HTTP_404_NOT_FOUND, f"Campaign {campaign_id} not found")
        campaigns.append(campaign_response(row))
    return json.dumps(campaigns)


@router.get("/campaigns/{campaign_id}")
async def get_campaign(campaign_id: typing.Union[int, str], response: Response):
    init_guild()
    try:
        campaign_id = int(campaign_id)  # pydantic keeps "79" as a str for Union[int, str]
    except ValueError:
        pass
    if isinstance(campaign_id, int):
        row =DNDBot.instance.db.execute("SELECT * FROM campaigns WHERE id = ?", (campaign_id,)).fetchone()
    else:
        row = DNDBot.instance.db.execute("SELECT * FROM campaigns WHERE name LIKE ?", (campaign_id,)).fetchone()
    if row is None:
        return error(response, status.HTTP_404_NOT_FOUND, "Campaign not found")
    return json.dumps(campaign_response(row))


@router.get("/campaigns/{campaign_id}/players")
@permissions(Permissions.USER_READ, owner_check=is_campaign_dm)
async def get_players(campaign_id: typing.Union[int, str], response: Response,
                      caller: Caller = Depends(get_caller)):
    campaign = lookup_campaign(campaign_id)
    if campaign is None:
        return error(response, status.HTTP_404_NOT_FOUND, "Campaign not found")
    return json.dumps(DNDBot.instance.CampaignSQLHelper.get_players(campaign))


@router.get("/campaigns/{campaign_id}/roster")
@permissions(Permissions.USER_READ, owner_check=is_campaign_dm)
async def get_roster(campaign_id: int, response: Response, caller: Caller = Depends(get_caller)):
    """Players and waitlist with display names, for the DM and officers"""
    init_guild()
    campaign = lookup_campaign(campaign_id)
    if campaign is None:
        return error(response, status.HTTP_404_NOT_FOUND, "Campaign not found")
    rows = DNDBot.instance.db.execute("SELECT * FROM players WHERE campaign = ? ORDER BY pid",
                                      (campaign.id,)).fetchall()
    roster = {"players": [], "waitlist": []}
    for row in rows:
        member = guild.get_member(row["id"])
        roster["waitlist" if row["waitlisted"] else "players"].append({
            "id": row["id"],
            "username": member.name if member else None,
            "nickname": member.display_name if member else row["name"],
            "in_discord": member is not None,
        })
    return json.dumps(roster)


@router.post("/campaigns/create")
@permissions(Permissions.CAMPAIGN_CREATE,
             owner_check=lambda identity, campaign=None, **_: campaign.dm.discord_id == identity.id)
async def create_campaign(campaign: PartialCampaignInfo, response: Response, caller: Caller = Depends(get_caller)):
    init_guild()
    if DNDBot.instance.CampaignSQLHelper.select_campaign(campaign.name):
        return error(response, status.HTTP_400_BAD_REQUEST, "Campaign with this name already exists")
    text_based = False
    if "text-based" in campaign.location.lower():
        text_based = True
    if (not campaign.meeting_date and not campaign.meeting_day) and not text_based:
        return error(response, status.HTTP_400_BAD_REQUEST, "Meeting date or day must be specified")
    embed = discord.Embed(
        title="New Campaign Sign-Up! (Website)",
    )
    embed.add_field(name="First Name", value=campaign.dm.first_name, inline=True)
    embed.add_field(name="Last Name", value=campaign.dm.last_name, inline=True)
    embed.add_field(name="UNT Email", value=campaign.dm.unt_email, inline=True)
    embed.add_field(name="Discord Username", value=campaign.dm.discord_tag, inline=True)
    embed.add_field(name="Discord ID", value=campaign.dm.discord_id, inline=True)
    embed.add_field(name="DM Experience", value=campaign.dm.dm_experience, inline=True)
    embed.add_field(name="Playstyle", value=campaign.playstyle, inline=False)
    embed.add_field(name="Campaign Name", value=campaign.name, inline=True)
    embed.add_field(name="Description", value=campaign.info_message, inline=False)
    embed.add_field(name="System", value=campaign.system, inline=True)
    embed.add_field(name="Location", value=campaign.location, inline=True)
    if not text_based:
        embed.add_field(name="Meeting Frequency", value=campaign.meeting_frequency, inline=True)
        if campaign.meeting_day:
            embed.add_field(name="Meeting Day", value=campaign.meeting_day, inline=True)
        elif campaign.meeting_date:
            embed.add_field(name="Meeting Date", value=campaign.meeting_date, inline=True)
        embed.add_field(name="Meeting Time", value=campaign.meeting_time, inline=True)
        embed.add_field(name="Session Length", value=campaign.session_length, inline=True)
    embed.add_field(name="Min Players", value=campaign.min_players, inline=True)
    embed.add_field(name="Max Players", value=campaign.max_players, inline=True)
    embed.add_field(name="New Player Friendly", value=campaign.new_player_friendly, inline=True)

    channel = DNDBot.instance.get_channel(DNDBot.instance.config["dm_receipts"])
    DNDBot.instance.db.execute("UPDATE users SET playstyle = ? WHERE id = ?",
                               (campaign.playstyle, campaign.dm.discord_id))
    DNDBot.instance.connection.commit()
    message = await channel.send(embed=embed)
    if not message:
        return error(response, status.HTTP_500_INTERNAL_SERVER_ERROR, "Failed to create campaign")
    await message.add_reaction("✅")
    await message.add_reaction("❌")

    return json.dumps({"success": True})


@router.post("/campaigns/{campaign_id}/action")
async def campaign_action_request(campaign_id: typing.Union[int, str], campaign_action: CampaignActionRequest,
                                  response: Response, caller: Caller = Depends(get_caller)):
    """
    Submits an action request for officer approval. Discord users can request DM actions on campaigns they run and
    "leave" on campaigns they're in. API tokens with CAMPAIGN_CREATE can submit on behalf of campaign_action.id.
    """
    init_guild()
    campaign = lookup_campaign(campaign_id)
    if campaign is None:
        return error(response, status.HTTP_404_NOT_FOUND, "Campaign not found")
    action = campaign_action.action.name

    if caller.identity is not None:
        requester = caller.identity.id
    elif caller.permissions & Permissions.CAMPAIGN_CREATE and campaign_action.id:
        requester = campaign_action.id
    else:
        return error(response, status.HTTP_401_UNAUTHORIZED, "Unauthorized")

    if action in actions.DM_ACTIONS and requester != campaign.dm:
        return error(response, status.HTTP_403_FORBIDDEN, "Only the campaign's DM can request this")
    if action in actions.PLAYER_ACTIONS and not DNDBot.instance.db.execute(
            "SELECT 1 FROM players WHERE id = ? AND campaign = ?", (requester, campaign.id)).fetchone():
        return error(response, status.HTTP_403_FORBIDDEN, "You are not in this campaign")

    try:
        request = await actions.create_request(DNDBot.instance, campaign, requester, action,
                                               campaign_action.reasons, campaign_action.elaboration,
                                               campaign_action.new_player_count)
    except actions.ActionError as e:
        return error(response, status.HTTP_400_BAD_REQUEST, str(e))
    return json.dumps({"success": True, "request": request})


@router.get("/campaigns/{campaign_id}/requests")
@permissions(Permissions.CAMPAIGN_READ, owner_check=is_campaign_dm)
async def get_campaign_requests(campaign_id: int, response: Response, caller: Caller = Depends(get_caller)):
    rows = DNDBot.instance.db.execute("SELECT * FROM action_requests WHERE campaign = ? ORDER BY id DESC",
                                      (campaign_id,)).fetchall()
    return json.dumps(with_names(rows, "requester", "resolved_by"))


@router.get("/campaigns/{campaign_id}/history")
@permissions(Permissions.CAMPAIGN_WRITE)
async def get_campaign_history(campaign_id: int, response: Response, caller: Caller = Depends(get_caller)):
    """Officer view of every change made to a campaign through the API, newest first"""
    rows = DNDBot.instance.db.execute("SELECT * FROM campaign_history WHERE campaign = ? ORDER BY id DESC",
                                      (campaign_id,)).fetchall()
    return json.dumps(with_names(rows, "actor"))


@router.get("/history")
@permissions(Permissions.CAMPAIGN_WRITE)
async def get_history(response: Response, limit: int = 50, caller: Caller = Depends(get_caller)):
    """Recent changes across all campaigns, including ended ones, newest first"""
    rows = DNDBot.instance.db.execute("SELECT * FROM campaign_history ORDER BY id DESC LIMIT ?",
                                      (min(max(limit, 1), 500),)).fetchall()
    return json.dumps(with_names(rows, "actor"))


@router.get("/users/{user_id}/requests")
@permissions(Permissions.USER_READ, owner_check=is_self)
async def get_user_requests(user_id: int, response: Response, caller: Caller = Depends(get_caller)):
    rows = DNDBot.instance.db.execute("SELECT * FROM action_requests WHERE requester = ? ORDER BY id DESC",
                                      (user_id,)).fetchall()
    return json.dumps(with_names(rows, "resolved_by"))


@router.get("/requests")
@permissions(Permissions.CAMPAIGN_WRITE)
async def get_requests(response: Response, status_filter: str = "pending", caller: Caller = Depends(get_caller)):
    """Officer view of action requests, pending by default. status_filter=all returns everything."""
    if status_filter == "all":
        rows = DNDBot.instance.db.execute("SELECT * FROM action_requests ORDER BY id DESC").fetchall()
    else:
        rows = DNDBot.instance.db.execute("SELECT * FROM action_requests WHERE status = ? ORDER BY id DESC",
                                          (status_filter,)).fetchall()
    return json.dumps(with_names(rows, "requester", "resolved_by"))


@router.post("/requests/{request_id}/{decision}")
@permissions(Permissions.CAMPAIGN_WRITE)
async def resolve_request(request_id: int, decision: typing.Literal["approve", "deny"], response: Response,
                          caller: Caller = Depends(get_caller)):
    resolver = actor_id(caller)
    try:
        request = await actions.resolve_request(DNDBot.instance, request_id, decision == "approve", resolver)
        with_names([request], "requester", "resolved_by")
    except actions.ActionError as e:
        return error(response, status.HTTP_400_BAD_REQUEST, str(e))
    return json.dumps({"success": True, "request": request})


# Officer actions, applied immediately

@router.patch("/campaigns/{campaign_id}")
@permissions(Permissions.CAMPAIGN_WRITE)
async def update_campaign(campaign_id: int, update: CampaignFieldUpdate, response: Response,
                          caller: Caller = Depends(get_caller)):
    init_guild()
    campaign = lookup_campaign(campaign_id)
    if campaign is None:
        return error(response, status.HTTP_404_NOT_FOUND, "Campaign not found")
    try:
        await actions.update_fields(DNDBot.instance, campaign, update.fields, actor=actor_id(caller))
    except actions.ActionError as e:
        return error(response, status.HTTP_400_BAD_REQUEST, str(e))
    return json.dumps(campaign_response(
        DNDBot.instance.db.execute("SELECT * FROM campaigns WHERE id = ?", (campaign_id,)).fetchone()))


@router.post("/campaigns/{campaign_id}/manage/{action}")
@permissions(Permissions.CAMPAIGN_WRITE)
async def manage_campaign(campaign_id: int, action: str, response: Response, body: CampaignManageRequest = None,
                          caller: Caller = Depends(get_caller)):
    """Lock, unlock, pause, resume, end, or update (max players) a campaign immediately"""
    init_guild()
    if action not in actions.DM_ACTIONS:
        return error(response, status.HTTP_400_BAD_REQUEST, f"Unknown action {action}")
    campaign = lookup_campaign(campaign_id)
    if campaign is None:
        return error(response, status.HTTP_404_NOT_FOUND, "Campaign not found")
    body = body or CampaignManageRequest()
    try:
        await actions.perform(DNDBot.instance, campaign, action, reason=body.reason or "",
                              new_player_count=body.new_player_count, actor=actor_id(caller))
    except actions.ActionError as e:
        return error(response, status.HTTP_400_BAD_REQUEST, str(e))
    return json.dumps({"success": True})


@router.post("/campaigns/{campaign_id}/players/{user_id}")
@permissions(Permissions.CAMPAIGN_WRITE)
async def add_campaign_player(campaign_id: int, user_id: int, response: Response, body: PlayerAddRequest = None,
                              caller: Caller = Depends(get_caller)):
    """Adds a player (waitlisting them if the campaign is full, unless force is set)"""
    init_guild()
    campaign = lookup_campaign(campaign_id)
    if campaign is None:
        return error(response, status.HTTP_404_NOT_FOUND, "Campaign not found")
    member = guild.get_member(user_id)
    if member is None:
        return error(response, status.HTTP_404_NOT_FOUND, "User is not in the Discord server")
    if user_id == campaign.dm:
        return error(response, status.HTTP_400_BAD_REQUEST, "The DM can't be a player in their own campaign")
    if DNDBot.instance.db.execute("SELECT 1 FROM players WHERE id = ? AND campaign = ? AND waitlisted = 0",
                                  (user_id, campaign.id)).fetchone():
        return error(response, status.HTTP_400_BAD_REQUEST, "User is already a player in this campaign")
    await actions.add_player(DNDBot.instance, campaign, member, force=(body or PlayerAddRequest()).force,
                             actor=actor_id(caller))
    return json.dumps({"success": True})


@router.delete("/campaigns/{campaign_id}/players/{user_id}")
@permissions(Permissions.CAMPAIGN_WRITE)
async def remove_campaign_player(campaign_id: int, user_id: int, response: Response,
                                 caller: Caller = Depends(get_caller)):
    """Removes a player or waitlisted player"""
    init_guild()
    campaign = lookup_campaign(campaign_id)
    if campaign is None:
        return error(response, status.HTTP_404_NOT_FOUND, "Campaign not found")
    try:
        await actions.remove_player(DNDBot.instance, campaign, user_id, actor=actor_id(caller))
    except actions.ActionError as e:
        return error(response, status.HTTP_400_BAD_REQUEST, str(e))
    return json.dumps({"success": True})


@router.post("/campaigns/apply")
@permissions(Permissions.USER_CREATE,
             owner_check=lambda identity, application=None, **_: application.discord_id == identity.id)
async def apply_to_campaigns(application: CampaignApplication, response: Response,
                             caller: Caller = Depends(get_caller)):
    init_guild()
    for campaign in application.campaigns:
        if "(waitlist)" in campaign:
            campaign = campaign[:-11]
        campaign = DNDBot.instance.CampaignSQLHelper.select_campaign(campaign)
        if campaign is None:
            return error(response, status.HTTP_404_NOT_FOUND, "Campaign not found")
    for i in application.campaigns:
        campaign = DNDBot.instance.CampaignSQLHelper.select_campaign(i)
        dm = guild.get_member(campaign.dm)
        embed = discord.Embed(
            title=f"New Application for {campaign.name}",
            timestamp=datetime.datetime.utcnow()
        )
        embed.add_field(name="Campaign", value=campaign.name, inline=False)
        embed.add_field(name="DM", value=str(dm), inline=False)
        embed.add_field(name="Name", value=f"{application.first_name} {application.last_name}", inline=False)
        embed.add_field(name="Discord", value=f"{str(guild.get_member(application.discord_id))}")
        embed.add_field(name="Discord ID", value=str(application.discord_id))
        embed.set_footer(text="React with a green checkmark to approve or a red X to deny.")

        channel = DNDBot.instance.get_channel(DNDBot.instance.config["applications_channel"])
        message = await channel.send(content=dm.mention, embed=embed)
        await message.add_reaction("✅")
        await message.add_reaction("❌")

    return json.dumps({"success": True})


async def update_user_helper(user_id: int, user: UserUpdateRequest):
    try:
        await guild.fetch_member(user_id)
    except discord.NotFound:
        return json.dumps({"error": "User not found"}), 404
    user.id = user_id  # the path decides whose row is written, not the body
    exists = DNDBot.instance.db.execute("SELECT * from USERS where id = ?", (user_id,)).fetchone()
    if not exists:
        DNDBot.instance.db.execute(
            "INSERT INTO users (first_name, last_name, id, unt_email, unt_student, playstyle, bio, pronouns, "
            "image, position) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (user.first_name, user.last_name, user.id,
             user.unt_email, int(user.unt_student), user.playstyle, user.bio,
             user.pronouns, user.image, user.position))
    else:
        DNDBot.instance.db.execute("UPDATE users SET first_name = ?, last_name = ?, unt_email = ?, "
                                   "unt_student = ?, playstyle = ?, bio = ?, pronouns = ?, image = ?, position = ? "
                                   "WHERE id = ?",
                                   (user.first_name, user.last_name,
                                    user.unt_email, int(user.unt_student), user.playstyle, user.bio,
                                    user.pronouns, user.image, user.position, user.id))
    return json.dumps({"success": True}), 200


@router.get("/users/officers")
@permissions(Permissions.USER_READ)
async def get_officers(response: Response, caller: Caller = Depends(get_caller)):
    init_guild()
    members = [tuple(await get_user_helper(i.id))[0] for i in
               guild.get_role(DNDBot.instance.config["officer_role"]).members]
    return json.dumps(members)


@router.post("/users/updatemany")
@permissions(Permissions.USER_WRITE)
async def user_update_many(request: UserUpdateManyRequest, response: Response, caller: Caller = Depends(get_caller)):
    init_guild()
    for i in request.users:
        ret, status_code = await update_user_helper(i.id, i)
        if status_code != 200:
            DNDBot.instance.connection.rollback()
            response.status_code = status_code
            return ret
    DNDBot.instance.connection.commit()
    return json.dumps({"success": True})


@router.get("/users/{user_id}")
@permissions(Permissions.USER_READ, owner_check=is_self)
async def get_user(user_id: int, response: Response, caller: Caller = Depends(get_caller)) -> str:
    init_guild()
    resp, status_ = await get_user_helper(user_id)
    response.status_code = status_
    return resp


@router.post("/users/{user_id}/update")
@permissions(Permissions.USER_CREATE, owner_check=is_self)
async def update_user(user_id: int, user: UserUpdateRequest, response: Response,
                      caller: Caller = Depends(get_caller)):
    init_guild()
    ret, status_ = await update_user_helper(user_id, user)
    response.status_code = status_
    if status_ == 200:
        DNDBot.instance.connection.commit()
    return ret


@router.get("/users/{user_id}/delete")
@permissions(Permissions.USER_CREATE, owner_check=is_self)
async def delete_user(user_id: int, response: Response, caller: Caller = Depends(get_caller)):
    init_guild()
    DNDBot.instance.db.execute("DELETE FROM users WHERE id = ?", (user_id,))
    DNDBot.instance.connection.commit()
    return json.dumps({"success": True})


@router.get("/users/{user_id}/warnings")
@permissions(Permissions.USER_READ, owner_check=is_self)
async def get_user_warnings(user_id: int, response: Response, caller: Caller = Depends(get_caller)):
    warns = DNDBot.instance.db.execute("select * from warns where member = ?", (user_id,)).fetchall()
    resp = [{i["id"]: i["reason"]} for i in warns]
    return json.dumps(resp)


# async def campaign_creation_callback(instance: DNDBot, campaign_info: CampaignInfo):
async def campaign_creation_callback(*args, campaign: CampaignInfo = None):
    init_guild()
    text_based = False
    if "text-based" in campaign.location.lower():
        text_based = True
    oneshot = bool(campaign.meeting_date)
    name = campaign.name
    dungeon_master = await guild.fetch_member(campaign.dm)

    DNDBot.instance.connection.commit()
    channel = guild.get_channel(DNDBot.instance.config["notification_channel"])
    if not text_based:
        await channel.send(
            f"<@&{DNDBot.instance.config['new_campaign_role']}>: A new campaign has opened: "
            f"\"{campaign.name}\"! This {'one-shot' if oneshot else 'campaign'} will run using {campaign.system} by <@{campaign.dm}> on {campaign.meeting_date if oneshot else campaign.meeting_day}, for {campaign.session_length} starting at {campaign.meeting_time}! "
            f"Apply to join here: <https://www.untcriticalhit.org/campaigns#{campaign.id}>")
    else:
        await channel.send(
            f"<@&{DNDBot.instance.config['new_campaign_role']}>: A new campaign has opened: "
            f"\"{campaign.name}\"! This campaign will run using {campaign.system} by <@{campaign.dm}>. This is a text-based campaign, so it will likely be run entirely asynchronously on Discord with no vocal aspect. "
            f"Apply to join here: <https://www.untcriticalhit.org/campaigns#{campaign.id}>"
        )
    embed = discord.Embed(
        title="Campaign Created",
        description=f"Campaign {name} created.",
        timestamp=datetime.datetime.utcnow()
    )
    receipts = guild.get_channel(DNDBot.instance.config["dm_receipts"])
    embed.add_field(name="DM", value=f"{str(dungeon_master)} ({dungeon_master.id})")
    embed.add_field(name="Role", value=str(guild.get_role(campaign.role)))
    embed.add_field(name="Category", value=str(
        (await guild.fetch_channel(campaign.category)).name))
    embed.add_field(name="Max Players", value=f"{campaign.max_players}")
    await receipts.send(embed=embed)
