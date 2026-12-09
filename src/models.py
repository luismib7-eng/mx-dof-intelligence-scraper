"""Pydantic v2 models for the Mexico DOF (Diario Oficial de la Federación) Intelligence Scraper."""

from __future__ import annotations

from datetime import date
from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class Edition(StrEnum):
    MATUTINA = "Matutina"
    VESPERTINA = "Vespertina"

    @property
    def code(self) -> str:
        """Value of the `edicion` query parameter on dof.gob.mx/index.php."""
        return "MAT" if self is Edition.MATUTINA else "VES"


class ActorInput(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    date_from: date | None = Field(default=None, alias="dateFrom")
    date_to: date | None = Field(default=None, alias="dateTo")
    keywords: list[str] = Field(default_factory=list)
    agencies: list[str] = Field(default_factory=list)
    extract_full_text: bool = Field(default=True, alias="extractFullText")
    max_documents: int = Field(default=50, ge=1, le=5000, alias="maxDocuments")

    @field_validator("date_from", "date_to", mode="before")
    @classmethod
    def _empty_to_none(cls, v):
        if isinstance(v, str):
            v = v.strip()[:10]
            return v or None
        return v

    @field_validator("keywords", "agencies", mode="before")
    @classmethod
    def _clean_list(cls, v):
        if v is None:
            return []
        if isinstance(v, str):
            v = [v]
        return [s.strip() for s in v if isinstance(s, str) and s.strip()]

    @model_validator(mode="after")
    def _check_range(self):
        if self.date_from and self.date_to and self.date_to < self.date_from:
            raise ValueError("dateTo must be on or after dateFrom")
        return self


class IndexEntry(BaseModel):
    """One publication listed in a daily DOF index (sumario)."""

    model_config = ConfigDict(frozen=True)

    dof_code: str
    publication_date: date
    edition: Edition
    section: str | None = None  # e.g. "PODER EJECUTIVO"
    agency: str | None = None  # e.g. "SECRETARIA DE HACIENDA Y CREDITO PUBLICO"
    title: str
    source_url: str


class NoteContent(BaseModel):
    markdown: str | None = None
    summary: str | None = None
    plain_text: str = ""


class DofDocument(BaseModel):
    """Flat output item pushed to the dataset (one PPE `dof-document` event each)."""

    dof_code: str
    publication_date: str
    edition: Edition
    agency: str | None = None
    title: str
    summary: str | None = None
    markdown_content: str | None = None
    source_url: str
    scraped_at: str
