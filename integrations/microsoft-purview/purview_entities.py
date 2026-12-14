"""Purview-specific response model. The shared contract models live in entities.py, unchanged."""

from entities import ValidateGuardrailResponse


class PurviewValidateResponse(ValidateGuardrailResponse):
    """Adds a non-identifying ``purview`` summary (reason, actions, latency) that shows up on the gateway trace."""

    purview: dict
