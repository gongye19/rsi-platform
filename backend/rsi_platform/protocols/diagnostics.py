"""Carry the most specific failed operation through callbacks without changing exception types."""
from contextlib import contextmanager


@contextmanager
def step(label: str, hint: str):
    try:
        yield
    except Exception as exc:
        if not failure_step(exc):
            exc.add_note(f"步骤【{label}】失败。{hint}")
        raise


def failure_step(exc: BaseException) -> str | None:
    return next((note for note in getattr(exc, "__notes__", ()) if note.startswith("步骤【")), None)
