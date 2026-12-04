"""Response model for the Infertrail rail. ``entities.py`` stays identical to ``_template``."""

from __future__ import annotations

from entities import ValidateGuardrailResponse


class InfertrailValidateResponse(ValidateGuardrailResponse):
    """A verdict plus a non-sensitive score summary. The gateway keeps the whole body on the trace."""

    infertrail: dict
