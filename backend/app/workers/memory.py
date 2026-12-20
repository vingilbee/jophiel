"""Memory job execution for the worker started with python -m app.workers."""
from app.db.session import SessionLocal
from app.services import open_questions, thought_memory
from app.services.long_term_memory import next_pending_job_id, process_job


def run_once() -> bool:
    """Process at most one memory job using thread-local database sessions; with none waiting, take in at
    most one of her finished thoughts (services/thought_memory.py), else read at most one message for the questions
    it asks or answers (services/open_questions.py)."""
    with SessionLocal() as db:
        job_id = next_pending_job_id(db)
    if job_id is None:
        return thought_memory.run_once() or open_questions.run_once()
    with SessionLocal() as db:
        process_job(db, job_id)
    return True


if __name__ == "__main__":
    # Keep the original command compatible; the package command is preferred.
    from app.workers.runner import run
    run()
