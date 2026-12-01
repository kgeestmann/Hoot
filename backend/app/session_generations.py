"""Session generations: a logout ends every session of the user, on every device.

Each session JWT carries the user's generation at sign-in (`gen`). A logout moves the user
to the next generation, so all earlier tokens, including copied ones, stop working.
"""

from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.orm import Session

from . import models


def current(db: Session, user_id: int) -> int:
    """The user's current session generation; 0 before the first logout."""
    stored = db.get(models.SessionGeneration, user_id)
    return stored.generation if stored else 0


def advance(db: Session, user_id: int) -> None:
    """Move the user to the next generation, which ends all of their current sessions.

    One upsert statement, so simultaneous logouts (two tabs) neither collide on the first
    insert nor lose an increment.
    """
    statement = (
        insert(models.SessionGeneration)
        .values(user_id=user_id, generation=1)
        .on_conflict_do_update(
            index_elements=[models.SessionGeneration.user_id],
            set_={"generation": models.SessionGeneration.generation + 1},
        )
    )
    db.execute(statement)
    db.commit()
