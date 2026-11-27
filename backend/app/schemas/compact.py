"""Versioned AI transport contracts. Source geometry and application IDs stay local."""

from typing import Literal

from app.schemas.intelligence import (
    ClarificationQuestion,
    FindingDraft,
    RequirementClassification,
    StrictModel,
)
from pydantic import Field, model_validator

VERSION = "3a.1"


class CompactLimits(StrictModel):
    live_enabled: bool = False
    max_source_blocks: int = Field(default=128, ge=1, le=1000)
    max_input_tokens: int = Field(default=16000, ge=1000, le=100000)
    max_expected_output_tokens: int = Field(default=11000, ge=256, le=30000)
    max_requirements: int = Field(default=64, ge=1, le=200)
    extraction_output_tokens: int = Field(default=12288, ge=512, le=65536)
    individual_output_tokens: int = Field(default=8192, ge=512, le=65536)
    global_output_tokens: int = Field(default=8192, ge=512, le=65536)
    extraction_thinking: int = Field(default=256, ge=0, le=24576)
    individual_thinking: int = Field(default=512, ge=0, le=24576)
    global_thinking: int = Field(default=1024, ge=0, le=24576)

    @model_validator(mode="after")
    def output_room(self):
        for stage in ("extraction", "individual", "global"):
            if getattr(self, stage + "_thinking") >= getattr(self, stage + "_output_tokens"):
                raise ValueError("Thinking must leave room for structured output")
        return self


class CompactRequirement(StrictModel):
    original_id: str | None
    source_ids: list[str] = Field(min_length=1, max_length=20)
    statement: str = Field(min_length=1, max_length=6000)
    category: RequirementClassification
    origin: Literal["explicit", "inferred"]
    uncertainty: list[str]


class CompactExtraction(StrictModel):
    requirements: list[CompactRequirement] = Field(max_length=500)
    descriptive_source_ids: list[str]
    limitations: list[str]


class CompactAssessment(StrictModel):
    requirement_id: str
    outcomes: list[Literal["satisfied", "potential_issue", "not_assessable", "not_applicable"]]
    # Only issues need prose; satisfied outcomes have no invented local explanation.
    issue_reasons: dict[str, str]


class CompactIndividual(StrictModel):
    assessments: list[CompactAssessment]
    findings: list[FindingDraft]
    limitations: list[str]


class CompactGlobal(StrictModel):
    findings: list[FindingDraft]
    reviewed_section_ids: list[str]
    limitations: list[str]
    # Reuse the small existing question contract, not the comprehensive internal result.
    clarification_questions: list[ClarificationQuestion]
