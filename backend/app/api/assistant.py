"""Assistant endpoints (Milestone 5): grounded Q&A over CCMS data."""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.config import get_settings
from app.database import get_db
from app.services.assistant import (
    AssistantNotConfigured,
    AssistantUnavailable,
    answer_question,
)

router = APIRouter(prefix="/api/assistant", tags=["assistant"])


class AskIn(BaseModel):
    question: str


@router.post("/ask")
def ask(body: AskIn, db: Session = Depends(get_db)):
    """Ask the assistant a question about cases, departments or workflow.

    The answer is grounded in retrieved CCMS records; every cited case
    number is validated against them (see services/assistant.py guardrails).
    503 when no API key is configured, 502 when the model is unreachable,
    422 for a bad question. It never fabricates an answer in those cases.
    """
    settings = get_settings()
    question = body.question.strip()
    if not question:
        raise HTTPException(status_code=422, detail="question must not be empty")
    if len(question) > settings.assistant_max_question_chars:
        raise HTTPException(
            status_code=422,
            detail=f"question too long (max {settings.assistant_max_question_chars} characters)",
        )
    try:
        return answer_question(db, question, settings)
    except AssistantNotConfigured as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except AssistantUnavailable as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
