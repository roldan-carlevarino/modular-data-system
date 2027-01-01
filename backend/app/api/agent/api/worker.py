"""Endpoints used by the local knowledge worker (Ollama on the owner's Mac)."""
import logging

from fastapi import APIRouter, Body

from agent.actions import set_finding
from agent.api.common import tx
from agent.api.schemas import WorkerClaimIn, WorkerFailIn, WorkerResultIn
from agent.writing import AGENT_SYSTEM_PROMPT, apply_result, build_task, claim_task, finish_task
from routers import intel_review

router = APIRouter(prefix="/worker")
log = logging.getLogger("agent.worker")


@router.post("/claim")
def claim(body: WorkerClaimIn = Body(default_factory=WorkerClaimIn)):
    with tx() as cur:
        intel_review._heartbeat(cur, body.worker_id)
        while True:
            task = claim_task(cur, body.worker_id)
            if not task:
                return {"task": None}
            built = build_task(cur, task)
            if built:
                cur.execute("UPDATE agent_task SET before_hash = %s WHERE id = %s", (built["before_hash"], task["id"]))
                return {"task": {"id": task["id"], "kind": task["kind"],
                                 "system_prompt": AGENT_SYSTEM_PROMPT, "prompt": built["prompt"]}}
            finish_task(cur, task["id"], "failed", "subject no longer exists")


@router.post("/tasks/{task_id}/result")
def result(task_id: int, body: WorkerResultIn):
    with tx() as cur:
        out = apply_result(cur, task_id, body.output, body.model or None)
    log.info("Writing task %s: %s", task_id, "proposed" if out.get("proposed") else
             "applied" if out.get("applied") else out.get("reason"))
    return {"ok": True, **out}


@router.post("/tasks/{task_id}/fail")
def fail(task_id: int, body: WorkerFailIn = Body(default_factory=WorkerFailIn)):
    with tx() as cur:
        cur.execute("SELECT finding_id FROM agent_task WHERE id = %s AND status = 'in_progress'", (task_id,))
        row = cur.fetchone()
        if row:
            finish_task(cur, task_id, "failed", body.error or "unknown error")
            set_finding(cur, row["finding_id"], "open")  # retried on a later cycle
        return {"ok": True}


@router.post("/tasks/{task_id}/release")
def release(task_id: int):
    """The worker was preempted (e.g. by voice): put the task back in the queue."""
    with tx() as cur:
        cur.execute("""UPDATE agent_task SET status = 'pending', worker_id = NULL, claimed_at = NULL,
                                            attempts = GREATEST(attempts - 1, 0)
                       WHERE id = %s AND status = 'in_progress'""", (task_id,))
        return {"ok": True}
