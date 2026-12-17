import asyncio
from unittest.mock import MagicMock

from conftest import CAMPAIGN, DM, OFFICER, OFFICER_ROLE, make_member, make_role
from modules.CampaignReactionHandler import CampaignReactionHandler
from modules.api import actions


def payload(user_id, emoji, staff=False):
    p = MagicMock(user_id=user_id)
    p.emoji.name = emoji
    p.member = make_member(user_id, [make_role(OFFICER_ROLE)] if staff else [])
    return p


def status_of(bot, request_id):
    return bot.db.execute("SELECT status FROM action_requests WHERE id = ?", (request_id,)).fetchone()["status"]


def test_officer_reaction_resolves_website_request(bot):
    async def run():
        campaign = bot.CampaignSQLHelper.select_campaign(CAMPAIGN)
        request = await actions.create_request(bot, campaign, DM, "unlock", [], "", None)
        handler = CampaignReactionHandler(bot)
        message = MagicMock(id=request["message_id"])

        assert await handler.handle_campaign_action(message, payload(DM, "✅")) is False  # not staff
        assert await handler.handle_campaign_action(message, payload(OFFICER, "⏳", staff=True)) is None
        assert status_of(bot, request["id"]) == "pending"

        await handler.handle_campaign_action(message, payload(OFFICER, "✅", staff=True))
        assert status_of(bot, request["id"]) == "approved"
        assert bot.CampaignManager.update_lock_status.await_args.args[1:] == (CAMPAIGN, 0)

        # already resolved, a second reaction does nothing
        assert await handler.handle_campaign_action(message, payload(OFFICER, "✅", staff=True)) is None
        bot.CampaignManager.update_lock_status.assert_awaited_once()

    asyncio.run(run())


def test_officer_deny_reaction(bot):
    async def run():
        campaign = bot.CampaignSQLHelper.select_campaign(CAMPAIGN)
        request = await actions.create_request(bot, campaign, DM, "end", ["done"], "", None)
        await CampaignReactionHandler(bot).handle_campaign_action(MagicMock(id=request["message_id"]),
                                                                  payload(OFFICER, "❌", staff=True))
        assert status_of(bot, request["id"]) == "denied"
        bot.CampaignManager.delete_campaign.assert_not_awaited()

    asyncio.run(run())


def test_reactions_on_other_messages_ignored(bot):
    result = asyncio.run(CampaignReactionHandler(bot).handle_campaign_action(MagicMock(id=123456),
                                                                             payload(OFFICER, "✅", staff=True)))
    assert result is None
