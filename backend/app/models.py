from sqlalchemy import Column, ForeignKey, Integer, String, UniqueConstraint
from .database import Base

class User(Base):
    __tablename__ = "users"

    id = Column(Integer, primary_key=True, index=True)
    # GitHub's numeric id is stable; the login can be renamed and then taken by someone else.
    github_id = Column(Integer, unique=True, index=True, nullable=False)
    login = Column(String, nullable=False)
    # Tokens are encrypted with crypto.encrypt_token; expiry times are Unix timestamps.
    # Empty when GitHub rejected them and the user has to sign in again.
    github_access_token = Column(String)
    github_access_token_expires_at = Column(Integer)
    github_refresh_token = Column(String)
    github_refresh_token_expires_at = Column(Integer)


class SessionGeneration(Base):
    """How often the user logged out; session JWTs from an earlier generation are rejected.

    A table of its own instead of a column on `users`, so existing databases need no ALTER.
    """

    __tablename__ = "session_generations"

    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    generation = Column(Integer, nullable=False)


class HiddenScope(Base):
    """An owner ("octo-org") or repository ("octo-org/hoot") the user hid from the overview."""

    __tablename__ = "hidden_scopes"
    __table_args__ = (UniqueConstraint("user_id", "scope"),)

    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), index=True, nullable=False)
    # Lowercase, because GitHub owner and repository names are case-insensitive.
    scope = Column(String, nullable=False)


class ShownLabel(Base):
    """A label the user picked in the overview's label filter: only items with a picked label show."""

    __tablename__ = "shown_labels"
    __table_args__ = (UniqueConstraint("user_id", "label"),)

    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), index=True, nullable=False)
    # Lowercase, because GitHub label names are case-insensitive.
    label = Column(String, nullable=False)


class ItemState(Base):
    """An item the user marked as done or snoozed; it is hidden while the state applies."""

    __tablename__ = "item_states"
    __table_args__ = (UniqueConstraint("user_id", "url"),)

    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), index=True, nullable=False)
    # The item's GitHub URL, which identifies it across lists.
    url = Column(String, nullable=False)
    # Unix timestamps; exactly one is set. Done hides the item until it is updated after done_at.
    done_at = Column(Integer)
    snoozed_until = Column(Integer)
