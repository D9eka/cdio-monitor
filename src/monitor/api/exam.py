"""REST API для тренажёра к экзамену и коллоквиуму (/exam)."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.orm import Session

from monitor.agent.exam import build_course_questions, evaluate_exam_answer, get_course_progress, list_exam_courses
from monitor.agent.providers import ProviderError
from monitor.api.deps import get_session, settings as get_settings
from monitor.config import Settings
from monitor.models import Course

router = APIRouter(prefix="/api/exam", tags=["exam"])


class EvaluateBody(BaseModel):
    course_id: int
    question: str
    topic: str = "Общие вопросы"
    question_id: str | None = None
    answer: str
    provider_id: str | None = None
    model: str | None = None


@router.get("/courses")
def exam_courses(
    session: Session = Depends(get_session),
    settings: Settings = Depends(get_settings),
) -> list[dict]:
    return list_exam_courses(session, settings)


@router.get("/questions")
def exam_questions(
    course_id: int,
    session: Session = Depends(get_session),
    settings: Settings = Depends(get_settings),
) -> dict:
    course = session.get(Course, course_id)
    if course is None:
        raise HTTPException(404, "Курс не найден")
    questions = build_course_questions(session, settings, course)
    progress = get_course_progress(session, settings, course)
    return {"course": {"id": course.id, "name": course.name, "short": course.short_name or course.name}, "questions": questions, "progress": progress}


@router.get("/progress")
def exam_progress(
    course_id: int,
    session: Session = Depends(get_session),
    settings: Settings = Depends(get_settings),
) -> dict:
    course = session.get(Course, course_id)
    if course is None:
        raise HTTPException(404, "Курс не найден")
    return get_course_progress(session, settings, course)


@router.post("/evaluate")
async def exam_evaluate(
    body: EvaluateBody,
    session: Session = Depends(get_session),
    settings: Settings = Depends(get_settings),
) -> dict:
    course = session.get(Course, body.course_id)
    if course is None:
        raise HTTPException(404, "Курс не найден")
    try:
        return await evaluate_exam_answer(
            session,
            settings,
            course,
            question=body.question,
            topic=body.topic,
            question_id=body.question_id,
            answer=body.answer,
            provider_id=body.provider_id,
            model=body.model,
        )
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    except ProviderError as exc:
        raise HTTPException(503, str(exc)) from exc
