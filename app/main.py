"""FastAPI application for single-trial lag-correlation analysis."""

from __future__ import annotations

import os
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Annotated

from fastapi import Depends, FastAPI, HTTPException, Request, status
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from . import rolls, service
from .db import Store
from .errors import (
    CorrectionRejected,
    RollNotFound,
    RollSplitExists,
    RollSplitNotFound,
    TrialExists,
    TrialNotFound,
)
from .service import Reading


def align_utc_minute(value: datetime) -> datetime:
    """Pydantic validator: naive datetimes are UTC; reject sub-minute times."""
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    value = value.astimezone(timezone.utc)
    if value.second or value.microsecond:
        raise ValueError("minute must be aligned to the minute")
    return value


ROLL_ID_PATTERN = r"^[A-Za-z0-9._-]+$"


class TrialCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    trial_id: str = Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9._-]+$")
    max_lag: int = Field(ge=1, le=30, description="max lag L in minutes, 1..30")


class ReadingIn(BaseModel):
    """One minute reading: either a value or an explicit missing marker."""

    model_config = ConfigDict(extra="forbid")

    minute: datetime
    value: float | None = None
    missing: bool = False

    @field_validator("minute")
    @classmethod
    def _minute_aligned(cls, value: datetime) -> datetime:
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        value = value.astimezone(timezone.utc)
        if value.second or value.microsecond:
            raise ValueError("minute must be aligned to the minute")
        return value

    @model_validator(mode="after")
    def _value_xor_missing(self) -> "ReadingIn":
        if self.missing:
            if self.value is not None:
                raise ValueError("a missing reading must not carry a value")
        elif self.value is None:
            raise ValueError("a non-missing reading requires a value")
        elif not (-1e9 < self.value < 1e9):
            raise ValueError("value out of range")
        return self

    def to_reading(self) -> Reading:
        return Reading(
            minute=self.minute, value=self.value, missing=self.missing
        )


class ReadingsIn(BaseModel):
    """Backfill, value change and mark-as-missing all use this payload."""

    model_config = ConfigDict(extra="forbid")

    steam_flow: list[ReadingIn] = Field(default_factory=list)
    moisture: list[ReadingIn] = Field(default_factory=list)

    @model_validator(mode="after")
    def _no_duplicate_minutes(self) -> "ReadingsIn":
        for name, readings in (("steam_flow", self.steam_flow),
                               ("moisture", self.moisture)):
            minutes = [reading.minute for reading in readings]
            if len(minutes) != len(set(minutes)):
                raise ValueError(f"{name} contains duplicate minutes")
        return self


# ---------------------------------------------------------------------------
# roll splitting (分卷)
# ---------------------------------------------------------------------------


class RollSpecIn(BaseModel):
    """One roll and the UTC minute at which its interval starts (inclusive).

    For every roll except the last, its end is the next roll's ``start_at``;
    the last roll ends at the registration's ``end_at``.
    """

    model_config = ConfigDict(extra="forbid")

    roll_id: str = Field(min_length=1, max_length=128, pattern=ROLL_ID_PATTERN)
    start_at: datetime

    @field_validator("start_at")
    @classmethod
    def _aligned(cls, value: datetime) -> datetime:
        return align_utc_minute(value)


class RollSplitCreateIn(BaseModel):
    """One-time registration of the continuous roll sequence of a session."""

    model_config = ConfigDict(extra="forbid")

    rolls: list[RollSpecIn] = Field(min_length=1, max_length=1000)
    end_at: datetime

    @field_validator("end_at")
    @classmethod
    def _aligned_end(cls, value: datetime) -> datetime:
        return align_utc_minute(value)

    @model_validator(mode="after")
    def _ordered_and_unique(self) -> "RollSplitCreateIn":
        ids = [roll.roll_id for roll in self.rolls]
        if len(set(ids)) != len(ids):
            raise ValueError("duplicate roll_id in rolls")
        starts = [roll.start_at for roll in self.rolls]
        for prev, nxt in zip(starts, starts[1:]):
            if not prev < nxt:
                raise ValueError("rolls[].start_at must be strictly increasing")
        if not starts[-1] < self.end_at:
            raise ValueError("end_at must be later than the last roll start_at")
        return self


class RollSummaryOut(BaseModel):
    roll_id: str
    position: int
    start_at: str
    end_at: str
    total_minutes: int
    measured_minutes: int
    missing_minutes: int
    mean_moisture: float | None
    updated_at: str


class RollSplitOut(BaseModel):
    trial_id: str
    created_at: str
    rolls: list[RollSummaryOut]


class RollListOut(BaseModel):
    trial_id: str
    rolls: list[RollSummaryOut]


class CorrectionIn(BaseModel):
    """Correct the shared cut between two adjacent rolls."""

    model_config = ConfigDict(extra="forbid")

    front_roll_id: str = Field(min_length=1, max_length=128, pattern=ROLL_ID_PATTERN)
    back_roll_id: str = Field(min_length=1, max_length=128, pattern=ROLL_ID_PATTERN)
    seen_at: datetime = Field(description="the boundary time the operator saw")
    new_at: datetime = Field(description="the corrected boundary time")

    @field_validator("seen_at", "new_at")
    @classmethod
    def _aligned(cls, value: datetime) -> datetime:
        return align_utc_minute(value)


class TransferredOut(BaseModel):
    start_at: str
    end_at: str
    minutes: int
    measured_minutes: int
    missing_minutes: int
    measured_sum: float


class CorrectionResultOut(BaseModel):
    correction_id: int
    trial_id: str
    status: str
    front_roll_id: str
    back_roll_id: str
    seen_at: str
    old_boundary_at: str
    new_at: str
    direction: str
    transferred: TransferredOut
    front: RollSummaryOut
    back: RollSummaryOut
    rolls: list[RollSummaryOut]
    updated_at: str


class CorrectionRecordOut(BaseModel):
    id: int
    trial_id: str
    front_roll_id: str
    back_roll_id: str
    seen_at: str
    new_at: str
    old_boundary_at: str | None
    transferred_start: str | None
    transferred_end: str | None
    transfer_minutes: int | None
    direction: str | None
    status: str
    reason: str | None
    detail: dict | None
    created_at: str


class CorrectionsOut(BaseModel):
    trial_id: str
    corrections: list[CorrectionRecordOut]


class Correlation(BaseModel):
    lag: int
    pearson: float | None


class SummaryOut(BaseModel):
    trial_id: str
    max_lag: int
    sample_count: int
    correlations: list[Correlation]
    updated_at: str


class TrialOut(BaseModel):
    trial_id: str
    max_lag: int
    created_at: str


class ReadingsOut(SummaryOut):
    applied: dict[str, int]
    rolls: list[RollSummaryOut] = Field(default_factory=list)


def get_store(request: Request) -> Store:
    return request.app.state.store


StoreDep = Annotated[Store, Depends(get_store)]


def create_app(store: Store | None = None) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        if store is not None:
            app.state.store = store
            app.state.owns_store = False
        else:
            app.state.store = Store(
                os.environ.get("DB_PATH", "./data/trial.db")
            )
            app.state.owns_store = True
        try:
            yield
        finally:
            if app.state.owns_store:
                app.state.store.close()

    app = FastAPI(
        title="Paper machine trial lag analysis",
        version="1.0.0",
        lifespan=lifespan,
    )

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.post("/trials", response_model=TrialOut, status_code=status.HTTP_201_CREATED)
    def create_trial(payload: TrialCreate, store: StoreDep) -> dict:
        try:
            return service.create_trial(store, payload.trial_id, payload.max_lag)
        except TrialExists:
            raise HTTPException(
                status_code=409,
                detail=f"trial '{payload.trial_id}' already exists",
            )

    @app.get("/trials/{trial_id}", response_model=TrialOut)
    def get_trial(trial_id: str, store: StoreDep) -> dict:
        try:
            return service.get_trial(store, trial_id)
        except TrialNotFound:
            raise HTTPException(status_code=404, detail=f"trial '{trial_id}' not found")

    @app.put("/trials/{trial_id}/readings", response_model=ReadingsOut)
    def put_readings(
        trial_id: str, payload: ReadingsIn, store: StoreDep
    ) -> dict:
        try:
            return service.apply_readings(
                store,
                trial_id,
                [reading.to_reading() for reading in payload.steam_flow],
                [reading.to_reading() for reading in payload.moisture],
            )
        except TrialNotFound:
            raise HTTPException(status_code=404, detail=f"trial '{trial_id}' not found")

    @app.get("/trials/{trial_id}/analysis", response_model=SummaryOut)
    def analysis(trial_id: str, store: StoreDep) -> dict:
        try:
            return service.analyze(store, trial_id)
        except TrialNotFound:
            raise HTTPException(status_code=404, detail=f"trial '{trial_id}' not found")

    # -- roll splitting / QC summaries / cut correction ------------------

    @app.post(
        "/trials/{trial_id}/rolls",
        response_model=RollSplitOut,
        status_code=status.HTTP_201_CREATED,
    )
    def register_roll_split(
        trial_id: str, payload: RollSplitCreateIn, store: StoreDep
    ) -> dict:
        try:
            return rolls.register_roll_split(
                store,
                trial_id,
                [rolls.RollSpec(roll.roll_id, roll.start_at) for roll in payload.rolls],
                payload.end_at,
            )
        except TrialNotFound:
            raise HTTPException(
                status_code=404, detail=f"trial '{trial_id}' not found"
            )
        except RollSplitExists:
            raise HTTPException(
                status_code=409,
                detail=(
                    f"roll split for trial '{trial_id}' is already registered; "
                    "move a boundary with POST "
                    f"/trials/{trial_id}/roll-corrections"
                ),
            )

    @app.get("/trials/{trial_id}/rolls", response_model=RollListOut)
    def list_rolls(trial_id: str, store: StoreDep) -> dict:
        try:
            return rolls.list_rolls(store, trial_id)
        except TrialNotFound:
            raise HTTPException(
                status_code=404, detail=f"trial '{trial_id}' not found"
            )
        except RollSplitNotFound:
            raise HTTPException(
                status_code=404,
                detail=f"no roll split registered for trial '{trial_id}'",
            )

    @app.get(
        "/trials/{trial_id}/rolls/{roll_id}", response_model=RollSummaryOut
    )
    def get_roll(trial_id: str, roll_id: str, store: StoreDep) -> dict:
        try:
            return rolls.get_roll(store, trial_id, roll_id)
        except TrialNotFound:
            raise HTTPException(
                status_code=404, detail=f"trial '{trial_id}' not found"
            )
        except RollSplitNotFound:
            raise HTTPException(
                status_code=404,
                detail=f"no roll split registered for trial '{trial_id}'",
            )
        except RollNotFound:
            raise HTTPException(
                status_code=404,
                detail=f"roll '{roll_id}' not found in trial '{trial_id}'",
            )

    @app.post(
        "/trials/{trial_id}/roll-corrections",
        response_model=CorrectionResultOut,
        status_code=status.HTTP_200_OK,
    )
    def correct_roll_boundary(
        trial_id: str, payload: CorrectionIn, store: StoreDep
    ) -> dict:
        try:
            return rolls.correct_boundary(
                store,
                trial_id,
                payload.front_roll_id,
                payload.back_roll_id,
                payload.seen_at,
                payload.new_at,
            )
        except TrialNotFound:
            raise HTTPException(
                status_code=404, detail=f"trial '{trial_id}' not found"
            )
        except RollSplitNotFound:
            raise HTTPException(
                status_code=404,
                detail=f"no roll split registered for trial '{trial_id}'",
            )
        except RollNotFound as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        except CorrectionRejected as exc:
            raise HTTPException(
                status_code=409,
                detail={
                    "reason": exc.reason,
                    "message": exc.message,
                    **exc.details,
                },
            )

    @app.get(
        "/trials/{trial_id}/roll-corrections", response_model=CorrectionsOut
    )
    def list_roll_corrections(trial_id: str, store: StoreDep) -> dict:
        try:
            return rolls.list_corrections(store, trial_id)
        except TrialNotFound:
            raise HTTPException(
                status_code=404, detail=f"trial '{trial_id}' not found"
            )

    return app


app = create_app()
