import json

import pytest

from conftest import API_TOKEN, CAMPAIGN, DM, OFFICER, PLAYER, STRANGER, WAITLISTED, bearer

LOCK = "Lock a campaign as a Dungeon Master"
LEAVE = "Leave a campaign as a player"
UPDATE = "Update Max Player Count as a Dungeon Master"


def body(resp):
    """Most endpoints return a JSON-encoded string, so decode twice when needed"""
    data = resp.json()
    return json.loads(data) if isinstance(data, str) else data


# campaign reads are public

def test_campaign_list_is_public(client):
    resp = client.get("/campaigns")
    assert resp.status_code == 200
    campaign = body(resp)[0]
    assert campaign["players"] == [PLAYER] and campaign["waitlist"] == [WAITLISTED]


def test_campaign_by_numeric_id(client):
    resp = client.get(f"/campaigns/{CAMPAIGN}")
    assert resp.status_code == 200 and body(resp)["name"] == "Test Campaign"


def test_campaign_by_name(client):
    assert body(client.get("/campaigns/Test Campaign"))["id"] == CAMPAIGN


def test_getmany(client):
    assert len(body(client.get(f"/campaigns/getmany/[{CAMPAIGN}]"))) == 1
    assert body(client.get("/campaigns/getmany/[]")) == {}
    assert client.get("/campaigns/getmany/[abc]").status_code == 400


def test_unknown_campaign(client):
    assert client.get("/campaigns/987654").status_code == 404


# authentication

@pytest.mark.parametrize("headers, query, expected", [
    ({}, "", 401),
    ({}, f"?auth={API_TOKEN}", 200),  # deprecated query param still works during rollout
    ({}, "?auth=wrong", 401),
    (bearer(API_TOKEN), "", 200),
    (bearer("tok-player"), "", 200),  # self
    (bearer("tok-dm"), "", 401),  # someone else
    (bearer("tok-officer"), "", 200),
    (bearer("not-a-token"), "", 401),
    ({"Authorization": "Basic abc"}, "", 401),
])
def test_user_read_auth(client, headers, query, expected):
    assert client.get(f"/users/{PLAYER}{query}", headers=headers).status_code == expected


def test_profile_update_writes_path_user_and_commits(client, bot):
    data = {"first_name": "New", "last_name": "Name", "id": DM, "unt_email": "", "unt_student": False}
    assert client.post(f"/users/{PLAYER}/update", json=data, headers=bearer("tok-player")).status_code == 200
    bot.connection.rollback()  # anything uncommitted would be lost here
    assert bot.db.execute("SELECT first_name FROM users WHERE id = ?", (PLAYER,)).fetchone()["first_name"] == "New"
    assert bot.db.execute("SELECT 1 FROM users WHERE id = ?", (DM,)).fetchone() is None


def test_profile_update_other_user_refused(client):
    data = {"first_name": "X", "last_name": "Y", "id": DM, "unt_email": "", "unt_student": False}
    assert client.post(f"/users/{DM}/update", json=data, headers=bearer("tok-player")).status_code == 401


def test_roster_for_dm_and_officer_only(client):
    resp = client.get(f"/campaigns/{CAMPAIGN}/roster", headers=bearer("tok-dm"))
    assert resp.status_code == 200
    roster = body(resp)
    assert [p["id"] for p in roster["players"]] == [PLAYER]
    assert [p["id"] for p in roster["waitlist"]] == [WAITLISTED]
    assert client.get(f"/campaigns/{CAMPAIGN}/roster", headers=bearer("tok-officer")).status_code == 200
    assert client.get(f"/campaigns/{CAMPAIGN}/roster", headers=bearer("tok-player")).status_code == 401


def test_apply_only_as_self(client):
    application = {"campaigns": ["Test Campaign"], "first_name": "A", "last_name": "B", "discord_tag": "x",
                   "discord_id": STRANGER, "unt_email": ""}
    assert client.post("/campaigns/apply", json=application, headers=bearer("tok-player")).status_code == 401
    assert client.post("/campaigns/apply", json=application, headers=bearer("tok-stranger")).status_code == 200


# action requests

def request_action(client, token, action, **extra):
    return client.post(f"/campaigns/{CAMPAIGN}/action", json={"action": action, **extra}, headers=bearer(token))


def test_dm_request_creates_pending_request_and_embed(client, bot):
    resp = request_action(client, "tok-dm", LOCK, reasons=["full"], elaboration="table is full")
    assert resp.status_code == 200
    request = body(resp)["request"]
    assert request["status"] == "pending" and request["requester"] == DM and request["message_id"]
    assert "embed" in bot.sent[-1]


@pytest.mark.parametrize("token, action, expected", [
    ("tok-player", LOCK, 403),  # only the DM can request DM actions
    ("tok-stranger", LEAVE, 403),  # can't leave a campaign you're not in
    ("tok-waitlisted", LEAVE, 200),  # waitlisted players can leave the waitlist
    ("tok-player", LEAVE, 200),
])
def test_request_permissions(client, token, action, expected):
    assert request_action(client, token, action).status_code == expected


def test_request_requires_login(client):
    assert client.post(f"/campaigns/{CAMPAIGN}/action", json={"action": LEAVE}).status_code == 401


def test_update_request_needs_count(client):
    assert request_action(client, "tok-dm", UPDATE).status_code == 400
    assert request_action(client, "tok-dm", UPDATE, new_player_count=6).status_code == 200


def test_duplicate_pending_request_refused(client):
    assert request_action(client, "tok-dm", LOCK).status_code == 200
    assert request_action(client, "tok-dm", LOCK).status_code == 400


def test_legacy_token_requests_on_behalf_of_user(client):
    resp = client.post(f"/campaigns/{CAMPAIGN}/action?auth={API_TOKEN}", json={"action": LOCK, "id": DM})
    assert resp.status_code == 200 and body(resp)["request"]["requester"] == DM


def test_request_listings(client):
    request_action(client, "tok-dm", LOCK)
    request_action(client, "tok-player", LEAVE)
    assert len(body(client.get(f"/campaigns/{CAMPAIGN}/requests", headers=bearer("tok-dm")))) == 2
    assert len(body(client.get(f"/users/{PLAYER}/requests", headers=bearer("tok-player")))) == 1
    assert client.get(f"/users/{PLAYER}/requests", headers=bearer("tok-dm")).status_code == 401
    assert client.get("/requests", headers=bearer("tok-dm")).status_code == 401
    assert len(body(client.get("/requests", headers=bearer("tok-officer")))) == 2


def test_approve_runs_action_once(client, bot):
    request_id = body(request_action(client, "tok-dm", LOCK))["request"]["id"]
    assert client.post(f"/requests/{request_id}/approve", headers=bearer("tok-dm")).status_code == 401

    resp = client.post(f"/requests/{request_id}/approve", headers=bearer("tok-officer"))
    assert resp.status_code == 200
    assert body(resp)["request"]["status"] == "approved" and body(resp)["request"]["resolved_by"] == OFFICER
    assert bot.CampaignManager.update_lock_status.await_args.args[1:] == (CAMPAIGN, 1)

    assert client.post(f"/requests/{request_id}/approve", headers=bearer("tok-officer")).status_code == 400
    bot.CampaignManager.update_lock_status.assert_awaited_once()


def test_approve_leave_removes_requester(client, bot):
    request_id = body(request_action(client, "tok-player", LEAVE))["request"]["id"]
    client.post(f"/requests/{request_id}/approve", headers=bearer("tok-officer"))
    removed = bot.CampaignPlayerManager.remove_player.await_args.args[1]
    assert removed.id == PLAYER


def test_deny_does_not_run_action(client, bot):
    request_id = body(request_action(client, "tok-player", LEAVE))["request"]["id"]
    resp = client.post(f"/requests/{request_id}/deny", headers=bearer("tok-officer"))
    assert body(resp)["request"]["status"] == "denied"
    bot.CampaignPlayerManager.remove_player.assert_not_awaited()


def test_failed_action_marks_request_failed(client, bot):
    bot.CampaignManager.update_lock_status.side_effect = RuntimeError("discord down")
    request_id = body(request_action(client, "tok-dm", LOCK))["request"]["id"]
    with pytest.raises(RuntimeError):
        client.post(f"/requests/{request_id}/approve", headers=bearer("tok-officer"))
    status = bot.db.execute("SELECT status FROM action_requests WHERE id = ?", (request_id,)).fetchone()["status"]
    assert status == "failed"


def test_bad_decision(client):
    assert client.post("/requests/1/maybe", headers=bearer("tok-officer")).status_code == 422


# officer actions

def test_patch_fields(client, bot):
    resp = client.patch(f"/campaigns/{CAMPAIGN}", json={"fields": {"system": "PF2e", "max_players": 7}},
                        headers=bearer("tok-officer"))
    assert resp.status_code == 200
    assert body(resp)["system"] == "PF2e" and body(resp)["max_players"] == 7


def test_patch_rejects_protected_fields(client):
    resp = client.patch(f"/campaigns/{CAMPAIGN}", json={"fields": {"dm": STRANGER}}, headers=bearer("tok-officer"))
    assert resp.status_code == 400


def test_patch_requires_officer(client):
    resp = client.patch(f"/campaigns/{CAMPAIGN}", json={"fields": {"system": "x"}}, headers=bearer("tok-dm"))
    assert resp.status_code == 401


@pytest.mark.parametrize("action, mock_name", [
    ("lock", "update_lock_status"),
    ("unlock", "update_lock_status"),
    ("pause", "pause_resume_campaign"),
    ("resume", "pause_resume_campaign"),
    ("end", "delete_campaign"),
])
def test_manage_actions(client, bot, action, mock_name):
    resp = client.post(f"/campaigns/{CAMPAIGN}/manage/{action}", json={"reason": "because"},
                       headers=bearer("tok-officer"))
    assert resp.status_code == 200
    getattr(bot.CampaignManager, mock_name).assert_awaited_once()


def test_manage_end_passes_reason(client, bot):
    client.post(f"/campaigns/{CAMPAIGN}/manage/end", json={"reason": "done"}, headers=bearer("tok-officer"))
    assert bot.CampaignManager.delete_campaign.await_args.args[2] == "done"


def test_manage_update_max_players(client, bot):
    url = f"/campaigns/{CAMPAIGN}/manage/update"
    assert client.post(url, headers=bearer("tok-officer")).status_code == 400
    assert client.post(url, json={"new_player_count": 6}, headers=bearer("tok-officer")).status_code == 200
    assert bot.CampaignPlayerManager.set_max_player_count.await_args.args[1:] == (CAMPAIGN, 6)


def test_manage_rejects_unknown_and_non_officers(client):
    assert client.post(f"/campaigns/{CAMPAIGN}/manage/leave", headers=bearer("tok-officer")).status_code == 400
    assert client.post(f"/campaigns/{CAMPAIGN}/manage/lock", headers=bearer("tok-dm")).status_code == 401


def test_add_player(client, bot):
    url = f"/campaigns/{CAMPAIGN}/players"
    assert client.post(f"{url}/{PLAYER}", headers=bearer("tok-officer")).status_code == 400  # already in
    assert client.post(f"{url}/{DM}", headers=bearer("tok-officer")).status_code == 400  # the DM
    assert client.post(f"{url}/999999", headers=bearer("tok-officer")).status_code == 404  # not in server
    assert client.post(f"{url}/{STRANGER}", json={"force": True}, headers=bearer("tok-officer")).status_code == 200
    assert bot.CampaignPlayerManager.add_player.await_args.kwargs == {"waitlisted": False, "force": True}


def test_promote_waitlisted_player(client, bot):
    resp = client.post(f"/campaigns/{CAMPAIGN}/players/{WAITLISTED}", json={"force": True},
                       headers=bearer("tok-officer"))
    assert resp.status_code == 200
    assert bot.CampaignPlayerManager.add_player.await_args.kwargs == {"waitlisted": True, "force": True}


def test_remove_player(client, bot):
    url = f"/campaigns/{CAMPAIGN}/players"
    assert client.delete(f"{url}/{STRANGER}", headers=bearer("tok-officer")).status_code == 400
    assert client.delete(f"{url}/{PLAYER}", headers=bearer("tok-officer")).status_code == 200
    bot.CampaignPlayerManager.remove_player.assert_awaited_once()


def test_remove_waitlisted_player_skips_manager(client, bot):
    assert client.delete(f"/campaigns/{CAMPAIGN}/players/{WAITLISTED}",
                         headers=bearer("tok-officer")).status_code == 200
    bot.CampaignPlayerManager.remove_player.assert_not_awaited()
    assert bot.db.execute("SELECT 1 FROM players WHERE id = ?", (WAITLISTED,)).fetchone() is None


# history and names

def history(client):
    return body(client.get(f"/campaigns/{CAMPAIGN}/history", headers=bearer("tok-officer")))


def test_edit_history_records_old_and_new_values(client):
    client.patch(f"/campaigns/{CAMPAIGN}", json={"fields": {"system": "PF2e", "location": "Online"}},
                 headers=bearer("tok-officer"))
    entry = history(client)[0]
    assert entry["action"] == "edit" and entry["actor"] == OFFICER and entry["actor_name"] == f"User {OFFICER}"
    # location didn't change, so only system is recorded
    assert json.loads(entry["details"]) == {"system": ["5e", "PF2e"]}
    assert entry["campaign_name"] == "Test Campaign"


def test_unchanged_edit_records_nothing(client):
    client.patch(f"/campaigns/{CAMPAIGN}", json={"fields": {"system": "5e"}}, headers=bearer("tok-officer"))
    assert history(client) == []


def test_actions_and_roster_changes_recorded(client):
    client.post(f"/campaigns/{CAMPAIGN}/manage/update", json={"new_player_count": 6}, headers=bearer("tok-officer"))
    client.post(f"/campaigns/{CAMPAIGN}/players/{STRANGER}", headers=bearer("tok-officer"))
    client.post(f"/campaigns/{CAMPAIGN}/players/{WAITLISTED}", headers=bearer("tok-officer"))
    client.delete(f"/campaigns/{CAMPAIGN}/players/{PLAYER}", headers=bearer("tok-officer"))
    entries = history(client)
    assert [e["action"] for e in entries] == ["remove_player", "promote_player", "add_player", "update"]
    assert json.loads(entries[-1]["details"]) == {"max_players": [5, 6]}
    assert json.loads(entries[0]["details"]) == {"player": PLAYER, "waitlisted": False}


def test_api_token_actions_recorded_as_actor_zero(client):
    client.post(f"/campaigns/{CAMPAIGN}/manage/lock", headers=bearer(API_TOKEN))
    entry = history(client)[0]
    assert entry["actor"] == 0 and entry["actor_name"] is None


def test_request_resolution_recorded_with_officer(client):
    approved = body(request_action(client, "tok-dm", LOCK))["request"]["id"]
    denied = body(request_action(client, "tok-player", LEAVE))["request"]["id"]
    client.post(f"/requests/{approved}/approve", headers=bearer("tok-officer"))
    client.post(f"/requests/{denied}/deny", headers=bearer("tok-officer"))
    entries = history(client)
    assert entries[0]["action"] == "request_denied" and json.loads(entries[0]["details"])["request"] == denied
    assert entries[1]["action"] == "lock" and json.loads(entries[1]["details"]) == {"request": approved}

    requests = body(client.get(f"/campaigns/{CAMPAIGN}/requests", headers=bearer("tok-officer")))
    assert all(r["resolved_by"] == OFFICER and r["resolved_by_name"] == f"User {OFFICER}" for r in requests)
    assert {r["requester_name"] for r in requests} == {f"User {DM}", f"User {PLAYER}"}


def test_global_history_and_permissions(client):
    client.post(f"/campaigns/{CAMPAIGN}/manage/lock", headers=bearer("tok-officer"))
    assert len(body(client.get("/history", headers=bearer("tok-officer")))) == 1
    assert client.get("/history", headers=bearer("tok-dm")).status_code == 401
    assert client.get(f"/campaigns/{CAMPAIGN}/history", headers=bearer("tok-dm")).status_code == 401


# schedule rules (same as campaign creation)

def patch(client, fields):
    return client.patch(f"/campaigns/{CAMPAIGN}", json={"fields": fields}, headers=bearer("tok-officer"))


@pytest.mark.parametrize("fields, expected", [
    ({"meeting_frequency": "Once (one-shot)", "meeting_day": "", "meeting_date": "2027-01-08"}, 200),
    ({"meeting_frequency": "Once (one-shot)"}, 400),  # still has a day and no date
    ({"meeting_frequency": "Once (one-shot)", "meeting_date": "2027-01-08"}, 400),  # day must be cleared
    ({"meeting_frequency": "Once every other week", "meeting_day": "Monday"}, 200),
    ({"meeting_date": "2027-01-08"}, 400),  # recurring campaigns can't have a date
    ({"meeting_day": ""}, 400),  # recurring campaigns need a day
    ({"location": "Play-By-Post (Text-based)", "meeting_day": "", "meeting_frequency": ""}, 200),
])
def test_schedule_rules(client, fields, expected):
    assert patch(client, fields).status_code == expected


def test_unrelated_edit_allowed_on_inconsistent_schedule(client, bot):
    bot.db.execute("UPDATE campaigns SET meeting_date = '2027-01-08' WHERE id = ?", (CAMPAIGN,))
    bot.connection.commit()
    assert patch(client, {"system": "PF2e"}).status_code == 200
    assert patch(client, {"meeting_day": "Monday"}).status_code == 400
