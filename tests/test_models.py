from sqlalchemy import select

from monitor.models import Course, Program


def test_course_belongs_to_program(session):
    program = Program(code="27.04.03", name="Системный анализ и управление")
    session.add(program)
    session.flush()
    session.add(Course(program_id=program.id, name="CDIO", teacher="Петрова"))
    session.commit()

    course = session.scalar(select(Course))
    assert course.program.code == "27.04.03"
    assert course.status == "active"
