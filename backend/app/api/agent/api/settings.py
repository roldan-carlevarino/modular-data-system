"""Guidelines, allowed tools, the owner's profile and goals."""
from fastapi import APIRouter

from agent import goals
from agent.api.common import tx
from agent.api.schemas import GoalIn, GoalPatch, ProfileIn, SettingsIn
from agent.brain import prompt
from agent.errors import NotFound
from agent_events import emit as emit_agent_event

router = APIRouter()


@router.get("/settings")
def get_settings():
    with tx() as cur:
        return prompt.settings_view(cur)


@router.put("/settings")
def put_settings(body: SettingsIn):
    with tx() as cur:
        prompt.save_settings(cur, guidelines=body.guidelines, disabled_tools=body.disabled_tools, reset=body.reset)
        return prompt.settings_view(cur)


@router.post("/settings/restore/{history_id}")
def restore_guidelines(history_id: int):
    with tx() as cur:
        prompt.restore_guidelines(cur, history_id)
        return prompt.settings_view(cur)


@router.get("/profile")
def get_profile():
    with tx() as cur:
        return goals.profile_view(cur)


@router.put("/profile")
def put_profile(body: ProfileIn):
    with tx() as cur:
        goals.set_about(cur, body.about)
        emit_agent_event(cur, "profile_changed", {})
        return goals.profile_view(cur)


@router.post("/goals")
def create_goal(body: GoalIn):
    with tx() as cur:
        fields = goals.clean_goal(body.model_dump(exclude_unset=True))
        goals.check_links(cur, fields)
        goal_id = goals.insert_goal(cur, fields)
        emit_agent_event(cur, "goal_changed", {"goal_id": goal_id, "title": fields["title"], "change": "created"})
        return goals.profile_view(cur)


@router.patch("/goals/{goal_id}")
def patch_goal(goal_id: int, body: GoalPatch):
    with tx() as cur:
        goals.owner_update_goal(cur, goal_id, body.model_dump(exclude_unset=True))
        emit_agent_event(cur, "goal_changed", {"goal_id": goal_id, "change": sorted(body.model_fields_set)})
        return goals.profile_view(cur)


@router.delete("/goals/{goal_id}")
def delete_goal(goal_id: int):
    with tx() as cur:
        cur.execute("DELETE FROM agent_goal WHERE id = %s", (goal_id,))
        if not cur.rowcount:
            raise NotFound("Goal not found")
        return goals.profile_view(cur)
