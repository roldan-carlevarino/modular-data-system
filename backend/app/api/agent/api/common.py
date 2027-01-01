import logging
from contextlib import contextmanager

import psycopg2
from fastapi import HTTPException

from agent.db import transaction
from agent.errors import AgentError

log = logging.getLogger("agent.api")


@contextmanager
def tx():
    """Transaction for one request; domain errors become HTTP errors with their message."""
    try:
        with transaction() as cur:
            yield cur
    except HTTPException:
        raise
    except AgentError as e:
        raise HTTPException(e.status, str(e)) from e
    except ValueError as e:
        raise HTTPException(400, str(e)) from e
    except psycopg2.Error as e:
        log.exception("Database error")
        raise HTTPException(503, "Database error, please try again") from e
