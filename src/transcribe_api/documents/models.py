"""Pydantic models of a Word document's content controls (documents/word_document.py)."""

from __future__ import annotations

from enum import StrEnum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field


class ContentControlType(StrEnum):
    """Type of content control identifier in Word documents."""

    TAG = "tag"
    ALIAS = "alias"


class ContentControl(BaseModel):
    """Represents a content control (structured document tag) in a Word document.

    Content controls are placeholders in Word templates that can be
    programmatically populated with data.
    """

    key: str = Field(description="The tag or alias identifier of the control")
    control_type: ContentControlType = Field(description="Whether this is a tag or alias")
    value: str | None = Field(default=None, description="Current value in the control")

    model_config = ConfigDict(frozen=True)


class PopulationResult(BaseModel):
    """Result of populating a document template with data."""

    populated_fields: set[str] = Field(default_factory=set)
    missing_fields: set[str] = Field(default_factory=set)
    template_controls: set[str] = Field(default_factory=set)
    unused_data_keys: set[str] = Field(default_factory=set)

    model_config = ConfigDict(arbitrary_types_allowed=True)

    def summary(self) -> dict[str, Any]:
        """Return a summary dict suitable for logging."""
        return {
            "populated": sorted(self.populated_fields),
            "missing": sorted(self.missing_fields),
            "template_controls": sorted(self.template_controls),
            "unused_keys": sorted(self.unused_data_keys),
        }
