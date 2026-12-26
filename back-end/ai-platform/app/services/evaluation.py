"""Finalisation of model fit assessments."""

from __future__ import annotations

from app.schemas.ats import FitAssessmentSchema
from app.services.text_utils import sanitise_evaluation


def finalise_assessment(assessment: FitAssessmentSchema) -> FitAssessmentSchema:
    """Cleans one assessment before scoring and storage."""
    return sanitise_evaluation(assessment)
