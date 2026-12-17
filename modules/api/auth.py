import dataclasses
import hashlib
import time
import typing

import aiohttp
import discord
from fastapi import Header, HTTPException, Query, status

from DNDBot import DNDBot

DISCORD_ME_URL = "https://discord.com/api/v10/users/@me"
CACHE_SECONDS = 300

# sha256(token) -> (user_id, expires_at). Tokens themselves are never stored.
_token_cache: dict[str, tuple[int, float]] = {}


@dataclasses.dataclass
class Identity:
    """
    A Discord user verified through their OAuth access token
    :param id: The user's Discord ID
    :param member: The user's guild member object, None if they aren't in the server
    :param staff: Whether the user is an officer, admin, or developer
    """
    id: int
    member: typing.Optional[discord.Member]
    staff: bool


@dataclasses.dataclass
class Caller:
    """
    Whoever made the request. Either an API token from authorized_users (permissions set, identity None) or a
    Discord user (identity set, permissions 0), or anonymous (both empty).
    """
    permissions: int = 0
    identity: typing.Optional[Identity] = None


def _staff_role_ids() -> set[int]:
    config = DNDBot.instance.config
    return {config[key] for key in ("officer_role", "admin_role", "developer_role") if key in config}


def _api_token_permissions(token: str) -> typing.Optional[int]:
    row = DNDBot.instance.db.execute("SELECT permissions FROM authorized_users WHERE token = ?", (token,)).fetchone()
    return None if row is None else row["permissions"]


async def _resolve_discord_user_id(token: str) -> typing.Optional[int]:
    key = hashlib.sha256(token.encode()).hexdigest()
    cached = _token_cache.get(key)
    if cached and cached[1] > time.monotonic():
        return cached[0]

    async with aiohttp.ClientSession() as session:
        async with session.get(DISCORD_ME_URL, headers={"Authorization": f"Bearer {token}"}) as resp:
            if resp.status == 401:
                return None
            if resp.status != 200:
                raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "Could not verify token with Discord")
            user_id = int((await resp.json())["id"])

    # drop expired entries so the cache doesn't grow forever
    now = time.monotonic()
    for k in [k for k, (_, expires) in _token_cache.items() if expires <= now]:
        del _token_cache[k]
    _token_cache[key] = (user_id, now + CACHE_SECONDS)
    return user_id


async def get_caller(authorization: typing.Optional[str] = Header(None),
                     auth: typing.Optional[str] = Query(None, deprecated=True)) -> Caller:
    """
    FastAPI dependency. Reads `Authorization: Bearer <token>`, where the token is either an API token from
    authorized_users or a Discord OAuth access token. No header means an anonymous caller; a bad token is a 401.
    """
    if authorization:
        scheme, _, token = authorization.partition(" ")
        if scheme.lower() != "bearer" or not token:
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Malformed Authorization header")
    elif auth:
        # TODO: remove once the website sends Authorization headers; kept so the deployed site keeps working
        token = auth
    else:
        return Caller()

    permissions = _api_token_permissions(token)
    if permissions is not None:
        return Caller(permissions=permissions)
    if not authorization:
        # the deprecated query param only ever carried API tokens
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid token")

    user_id = await _resolve_discord_user_id(token)
    if user_id is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid or expired token")
    guild = DNDBot.instance.get_guild(DNDBot.instance.config["server"])
    member = guild.get_member(user_id)
    staff = member is not None and any(role.id in _staff_role_ids() for role in member.roles)
    return Caller(identity=Identity(id=user_id, member=member, staff=staff))
