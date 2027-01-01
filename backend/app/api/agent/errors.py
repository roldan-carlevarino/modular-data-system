"""Domain errors, translated to HTTP statuses by the API layer (agent.api.common.tx).
They subclass ValueError so brain tools can turn any of them into a ToolError."""


class AgentError(ValueError):
    status = 400


class Invalid(AgentError):
    status = 400


class NotFound(AgentError):
    status = 404


class Conflict(AgentError):
    status = 409


class StaleProposal(Conflict):
    """The subject changed after the proposal was made; it can no longer be applied."""
