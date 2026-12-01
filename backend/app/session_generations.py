"""Session generations: a logout ends every session of the user, on every device.

Each session JWT carries the user's generation at sign-in (`gen`). A logout moves the user
to the next generation, so all earlier tokens, including copied ones, stop working.
"""

from sqlalchemy.orm import Session

from . import models


def current(db: Session, user_id: int) -> int:
    """The user's current session generation; 0 before the first logout."""
    stored = db.get(models.SessionGeneration, user_id)
    return stored.generation if stored else 0


def advance(db: Session, user_id: int) -> None:
    """Move the user to the next generation, which ends all of their current sessions."""
    stored = db.get(models.SessionGeneration, user_id)
    if stored is None:
        db.add(models.SessionGeneration(user_id=user_id, generation=1))
    else:
        stored.generation += 1
    db.commit()
