"""
Test fixtures for the web API. Discord is stubbed out: the guild, members, channels and the campaign/player managers
are mocks, and Discord OAuth tokens resolve through a fixed table instead of calling discord.com. The database is a
fresh sqlite file per test with the real schema.
"""
import asyncio
import sqlite3
import types
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from DNDBot import DNDBot
from modules.api import actions, api, auth
from modules.CampaignSQLHelper import CampaignSQLHelper

OFFICER_ROLE = 1
CAMPAIGN = 10
DM, PLAYER, WAITLISTED, STRANGER, OFFICER = 100, 200, 300, 400, 500
API_TOKEN = "test-api-token"
DISCORD_TOKENS = {"tok-dm": DM, "tok-player": PLAYER, "tok-waitlisted": WAITLISTED, "tok-stranger": STRANGER,
                  "tok-officer": OFFICER}

SCHEMA = [
    'CREATE TABLE campaigns ("id" INTEGER PRIMARY KEY, "name" TEXT, "dm" INTEGER, "role" INTEGER, '
    '"category" INTEGER, "information_channel" INTEGER, "min_players" INTEGER, "max_players" INTEGER, '
    '"current_players" INTEGER, "status_message" INTEGER, "locked" INTEGER DEFAULT 0, "info_message" TEXT, '
    '"location" TEXT, "playstyle" TEXT DEFAULT \' \', "session_length" TEXT, "meeting_frequency" TEXT, '
    '"meeting_day" TEXT, "meeting_time" TEXT, "meeting_date" TEXT, "system" TEXT, "new_player_friendly" INTEGER, '
    '"timestamp" INTEGER DEFAULT 0, "paused" INTEGER DEFAULT 0)',
    "CREATE TABLE players (pid INTEGER PRIMARY KEY AUTOINCREMENT, campaign INTEGER, id INTEGER, "
    "waitlisted INTEGER, name TEXT)",
    "CREATE TABLE users (id INTEGER PRIMARY KEY, first_name TEXT, last_name TEXT, unt_email TEXT, "
    "unt_student INTEGER, playstyle TEXT, bio TEXT, pronouns TEXT, image TEXT, position TEXT)",
    'CREATE TABLE authorized_users ("token" TEXT PRIMARY KEY, "name" TEXT, "permissions" INTEGER)',
    "CREATE TABLE warns (id INTEGER PRIMARY KEY, member INTEGER, reason TEXT)",
    actions.CREATE_REQUESTS_TABLE,
    actions.CREATE_HISTORY_TABLE,
]


def dict_factory(cursor, row):
    return {col[0]: row[idx] for idx, col in enumerate(cursor.description)}


def make_role(role_id):
    role = MagicMock()
    role.id = role_id
    return role


def make_member(member_id, roles=()):
    member = MagicMock()
    member.id, member.name, member.display_name, member.discriminator = (member_id, f"user{member_id}",
                                                                         f"User {member_id}", "0")
    member.roles = list(roles)
    member.joined_at.isoformat.return_value = "2024-01-01T00:00:00"
    return member


@pytest.fixture
def bot(tmp_path):
    connection = sqlite3.connect(tmp_path / "test.db", check_same_thread=False)
    connection.row_factory = dict_factory
    db = connection.cursor()
    for statement in SCHEMA:
        db.execute(statement)
    db.execute("INSERT INTO campaigns (id, name, dm, role, category, min_players, max_players, current_players, "
               "info_message, location, system, new_player_friendly, meeting_day, meeting_time) "
               "VALUES (?, 'Test Campaign', ?, 11, 12, 3, 5, 1, 'desc', 'Online', '5e', 'Yes', 'Friday', '18:00')",
               (CAMPAIGN, DM))
    db.execute("INSERT INTO players (campaign, id, waitlisted, name) VALUES (?, ?, 0, 'Player')", (CAMPAIGN, PLAYER))
    db.execute("INSERT INTO players (campaign, id, waitlisted, name) VALUES (?, ?, 1, 'Waiting')",
               (CAMPAIGN, WAITLISTED))
    db.execute("INSERT INTO authorized_users (token, name, permissions) VALUES (?, 'test', 255)", (API_TOKEN,))
    connection.commit()

    roles = {}
    guild = MagicMock()
    guild.get_role.side_effect = lambda role_id: roles.setdefault(role_id, make_role(role_id))
    members = {i: make_member(i) for i in (DM, PLAYER, WAITLISTED, STRANGER)}
    members[OFFICER] = make_member(OFFICER, [guild.get_role(OFFICER_ROLE)])
    guild.get_member.side_effect = members.get
    guild.fetch_member = AsyncMock(side_effect=lambda member_id: members[member_id])

    sent = []
    channel = MagicMock()
    channel.guild = guild

    async def send(*args, **kwargs):
        message = MagicMock()
        message.id = 1000 + len(sent)
        message.add_reaction = AsyncMock()
        sent.append(kwargs)
        return message

    channel.send = send
    channel.fetch_message = AsyncMock(return_value=MagicMock(edit=AsyncMock(), clear_reactions=AsyncMock()))

    instance = types.SimpleNamespace(
        db=db, connection=connection, mutex=asyncio.Lock(), sent=sent, members=members,
        config={"server": 1, "officer_role": OFFICER_ROLE, "staff_botspam": 5, "developer_role": 2,
                "verified_role": 3, "guest_role": 4, "member_role": 6, "dm_role": 7, "banned_player_role": 8,
                "banned_dm_role": 9, "applications_channel": 5},
        get_guild=lambda _: guild, get_channel=lambda _: channel,
        CampaignManager=MagicMock(update_lock_status=AsyncMock(), pause_resume_campaign=AsyncMock(),
                                  delete_campaign=AsyncMock()),
        CampaignPlayerManager=MagicMock(add_player=AsyncMock(), remove_player=AsyncMock(),
                                        set_max_player_count=AsyncMock()),
    )
    instance.CampaignSQLHelper = CampaignSQLHelper(instance)
    DNDBot.instance = instance
    api.guild = None  # cached per process by init_guild
    yield instance
    connection.close()


@pytest.fixture(autouse=True)
def fake_discord_oauth(monkeypatch):
    async def resolve(token):
        return DISCORD_TOKENS.get(token)

    monkeypatch.setattr(auth, "_resolve_discord_user_id", resolve)


@pytest.fixture
def client(bot):
    app = FastAPI()
    app.include_router(api.router)
    with TestClient(app) as test_client:
        yield test_client


def bearer(token):
    return {"Authorization": f"Bearer {token}"}
