import functools
import inspect
import json
from enum import IntEnum

from fastapi import status


def permissions(permissions_value: 'Permissions', owner_check=None):
    """
    Requires the endpoint to take `caller: Caller = Depends(get_caller)`. Allows the request if any of these hold:
    - the caller's API token has the required permission bits
    - the caller is a Discord user with an officer/admin/developer role
    - owner_check(identity, **endpoint_kwargs) returns True, e.g. the caller is the campaign's DM
    owner_check may be sync or async.
    """
    def decorator(func):
        @functools.wraps(func)
        async def wrapper_decorator(*args, **kwargs):
            if await is_allowed(permissions_value, owner_check, kwargs):
                return await func(*args, **kwargs)
            response = kwargs.get("response", None)
            if response is not None:
                response.status_code = status.HTTP_401_UNAUTHORIZED
            return json.dumps({"error": "Unauthorized"})

        return wrapper_decorator
    return decorator


async def is_allowed(permissions_value: 'Permissions', owner_check, kwargs: dict) -> bool:
    caller = kwargs["caller"]
    if caller.permissions & permissions_value:
        return True
    identity = caller.identity
    if identity is None:
        return False
    if identity.staff:
        return True
    if owner_check is None:
        return False
    result = owner_check(identity, **kwargs)
    if inspect.isawaitable(result):
        result = await result
    return bool(result)


class Permissions(IntEnum):
    NONE = 0b0
    CAMPAIGN_READ = 0b1
    CAMPAIGN_WRITE = 0b10
    CAMPAIGN_CREATE = 0b100
    USER_READ = 0b1000
    USER_WRITE = 0b10000
    USER_CREATE = 0b100000
    FULL = 0b11111111
