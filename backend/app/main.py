import logging
import secrets
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]

# Started as a script (python backend/app/main.py): load this file as part of the
# backend.app package, so that the relative imports below resolve (PEP 366).
if not __package__:
    sys.path.insert(0, str(REPO_ROOT))
    __package__ = "backend.app"

import httpx
import jwt
import uvicorn
from fastapi import Cookie, Depends, FastAPI, HTTPException, Path as PathParam, Query, Request, Response, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.security import APIKeyCookie
from sqlalchemy.orm import Session

from . import (
    github,
    github_tokens,
    item_states,
    lists,
    models,
    org_overview,
    overview,
    overview_filters,
    rate_limit,
    schemas,
    session_generations,
)
from .config import (
    ACCESS_TOKEN_EXPIRE_MINUTES,
    ALGORITHM,
    API_DOCS,
    COOKIE_SECURE,
    CORS_ORIGINS,
    DEFAULT_GITHUB_API_URL,
    DEFAULT_GITHUB_URL,
    FRONTEND_URL,
    GITHUB_API_URL,
    GITHUB_URL,
    ROOT_PATH,
    SECRET_KEY,
    SESSION_MAX_DAYS,
)
from .database import engine, SessionLocal

logger = logging.getLogger(__name__)

if (GITHUB_URL, GITHUB_API_URL) != (DEFAULT_GITHUB_URL, DEFAULT_GITHUB_API_URL):
    logger.warning("Not using github.com: GitHub is %s, its API %s", GITHUB_URL, GITHUB_API_URL)

models.Base.metadata.create_all(bind=engine)


def api_docs_urls(enabled: bool) -> dict[str, str | None]:
    """FastAPI's URLs for the API reference; all None turns its routes off."""
    if enabled:
        return {"docs_url": "/docs", "redoc_url": "/redoc", "openapi_url": "/openapi.json"}
    return {"docs_url": None, "redoc_url": None, "openapi_url": None}


# The largest body the frontend sends is PUT /overview/filters at its limits: 500 owners or
# repositories and 100 labels, about 130 KB even with every label character escaped.
# Caddy has the same limit (deploy/Caddyfile).
MAX_BODY_BYTES = 256 * 1024

# max_body_size: Starlette answers 413 once a body grows past it while being read. FastAPI reads
# the body before it resolves dependencies, so this comes before the session check.
app = FastAPI(root_path=ROOT_PATH, max_body_size=MAX_BODY_BYTES, **api_docs_urls(API_DOCS))

# The last one added runs first: CORS, then the rate limit. CORS wraps it, so a 429 carries the
# CORS headers.
app.add_middleware(rate_limit.RateLimit)
app.add_middleware(
    CORSMiddleware,
    allow_origins=CORS_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

SESSION_COOKIE_NAME = "hoot_session"

# auto_error=False so that a missing cookie gets the same 401 as an invalid one.
session_cookie = APIKeyCookie(name=SESSION_COOKIE_NAME, auto_error=False)

# Holds state and PKCE verifier between /auth/github/login and the callback.
OAUTH_COOKIE_NAME = "hoot_oauth"
# The browser sees the routes under the proxy's prefix, so the cookie path needs it too.
OAUTH_COOKIE_PATH = f"{ROOT_PATH}/auth/github"
OAUTH_COOKIE_MINUTES = 10
# An audience keeps OAuth cookies and session tokens from being accepted in place of each other.
OAUTH_AUDIENCE = "hoot:github-oauth"

SIGN_IN_FAILED_URL = f"{FRONTEND_URL}/login?error=github"


def set_session_cookie(response: Response, token: str) -> None:
    """Store the session JWT in a cookie that JavaScript cannot read."""
    response.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=token,
        max_age=ACCESS_TOKEN_EXPIRE_MINUTES * 60,
        path="/",
        httponly=True,
        secure=COOKIE_SECURE,
        samesite="lax",
    )


def clear_session_cookie(response: Response) -> None:
    """Tell the browser to delete the session cookie."""
    response.delete_cookie(
        key=SESSION_COOKIE_NAME,
        path="/",
        httponly=True,
        secure=COOKIE_SECURE,
        samesite="lax",
    )


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def get_github_client():
    """HTTP client for calls to GitHub; tests replace it with a mock transport."""
    with httpx.Client(timeout=10) as client:
        yield client


def create_access_token(data: dict):
    """Sign the claims as a session JWT.

    `auth_time` (Unix time of the sign-in) defaults to now. The token expires after
    ACCESS_TOKEN_EXPIRE_MINUTES, but never later than SESSION_MAX_DAYS after `auth_time`.
    """
    to_encode = data.copy()
    now = datetime.now(timezone.utc)
    signed_in_at = to_encode.setdefault("auth_time", int(now.timestamp()))
    latest = datetime.fromtimestamp(signed_in_at, timezone.utc) + timedelta(days=SESSION_MAX_DAYS)
    to_encode["exp"] = min(now + timedelta(minutes=ACCESS_TOKEN_EXPIRE_MINUTES), latest)
    return jwt.encode(to_encode, SECRET_KEY, algorithm=ALGORITHM)


def renew_session_if_half_over(response: Response, claims: dict) -> None:
    """Give an active session a fresh cookie once half of its idle time has passed."""
    seconds_left = claims["exp"] - datetime.now(timezone.utc).timestamp()
    if seconds_left < ACCESS_TOKEN_EXPIRE_MINUTES * 60 / 2:
        token = create_access_token(
            data={"sub": claims["sub"], "auth_time": claims["auth_time"], "gen": claims.get("gen", 0)}
        )
        set_session_cookie(response, token)


def active_session(db: Session, token: str | None) -> tuple[models.User, dict] | None:
    """Return the user and claims of a valid session token, or None.

    Rejects tokens that are invalid, expired, older than SESSION_MAX_DAYS, or from a session
    generation the user has left by logging out. Tokens without `gen` count as generation 0.
    """
    if token is None:
        return None
    try:
        claims = jwt.decode(
            token,
            SECRET_KEY,
            algorithms=[ALGORITHM],
            options={"require": ["exp", "sub", "auth_time"]},
        )
        user_id = int(claims["sub"])
        signed_in_at = int(claims["auth_time"])
        generation = int(claims.get("gen", 0))
    except (jwt.PyJWTError, ValueError, TypeError):
        return None

    session_ends = signed_in_at + SESSION_MAX_DAYS * 24 * 60 * 60
    if datetime.now(timezone.utc).timestamp() >= session_ends:
        return None

    user = db.query(models.User).filter(models.User.id == user_id).first()
    if user is None or generation != session_generations.current(db, user.id):
        return None
    return user, claims


def get_current_user(
    response: Response,
    token: str | None = Depends(session_cookie),
    db: Session = Depends(get_db)
):
    """Return the user the session cookie belongs to, or raise 401; renews an active session."""
    session = active_session(db, token)
    if session is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Could not validate credentials",
        )
    user, claims = session
    renew_session_if_half_over(response, claims)
    return user


def create_oauth_cookie(state: str, verifier: str) -> str:
    """Sign state and PKCE verifier so the callback can trust them for a few minutes."""
    expire = datetime.now(timezone.utc) + timedelta(minutes=OAUTH_COOKIE_MINUTES)
    claims = {"state": state, "verifier": verifier, "aud": OAUTH_AUDIENCE, "exp": expire}
    return jwt.encode(claims, SECRET_KEY, algorithm=ALGORITHM)


def verified_code_verifier(oauth_cookie: str | None, state: str | None) -> str:
    """Return the PKCE verifier if the callback's state matches the signed cookie, else raise 400."""
    invalid_state = HTTPException(
        status_code=status.HTTP_400_BAD_REQUEST,
        detail="Invalid or expired sign-in attempt. Please start again.",
    )
    if oauth_cookie is None or state is None:
        raise invalid_state
    try:
        claims = jwt.decode(
            oauth_cookie,
            SECRET_KEY,
            algorithms=[ALGORITHM],
            audience=OAUTH_AUDIENCE,
            options={"require": ["exp", "aud", "state", "verifier"]},
        )
    except jwt.PyJWTError:
        raise invalid_state
    if not secrets.compare_digest(str(claims["state"]), state):
        raise invalid_state
    return str(claims["verifier"])


def save_github_user(
    db: Session, github_user: github.GitHubUser, tokens: github.GitHubTokens
) -> models.User:
    """Create or update the user for a GitHub account and store its tokens encrypted."""
    user = db.query(models.User).filter(models.User.github_id == github_user.id).first()
    if user is None:
        user = models.User(github_id=github_user.id)
        db.add(user)

    user.login = github_user.login
    github_tokens.store_tokens(user, tokens)

    db.commit()
    db.refresh(user)
    return user


def redirect_after_sign_in(url: str) -> RedirectResponse:
    """Redirect to a fixed frontend URL and drop the one-time OAuth cookie."""
    response = RedirectResponse(url, status_code=status.HTTP_302_FOUND)
    response.delete_cookie(
        key=OAUTH_COOKIE_NAME,
        path=OAUTH_COOKIE_PATH,
        httponly=True,
        secure=COOKIE_SECURE,
        samesite="lax",
    )
    return response


@app.exception_handler(github_tokens.SignInRequired)
def github_sign_in_expired(request: Request, error: github_tokens.SignInRequired) -> JSONResponse:
    """Answer 401 and end the session, so the frontend sends the user back to the sign-in."""
    response = JSONResponse(
        status_code=status.HTTP_401_UNAUTHORIZED,
        content={"detail": "The GitHub sign-in has expired. Please sign in again."},
    )
    clear_session_cookie(response)
    return response


@app.exception_handler(github.GitHubError)
def github_failed(request: Request, error: github.GitHubError) -> JSONResponse:
    """Answer 502 when GitHub can't be reached or answers with something unexpected."""
    logger.warning("GitHub request for %s failed: %s", request.url.path, error)
    return JSONResponse(
        status_code=status.HTTP_502_BAD_GATEWAY,
        content={"detail": "GitHub could not be reached. Please try again."},
    )


@app.get("/")
def read_root():
    return {"message": "Hoot backend is running."}


@app.get("/auth/github/login")
def github_login():
    """Send the browser to GitHub to authorize Hoot (OAuth with state and PKCE)."""
    state = secrets.token_urlsafe(32)
    verifier = secrets.token_urlsafe(64)

    response = RedirectResponse(
        github.authorize_url(state, verifier), status_code=status.HTTP_302_FOUND
    )
    response.set_cookie(
        key=OAUTH_COOKIE_NAME,
        value=create_oauth_cookie(state, verifier),
        max_age=OAUTH_COOKIE_MINUTES * 60,
        path=OAUTH_COOKIE_PATH,
        httponly=True,
        secure=COOKIE_SECURE,
        samesite="lax",
    )
    return response


@app.get("/auth/github/callback")
def github_callback(
    state: str | None = None,
    code: str | None = None,
    oauth_cookie: str | None = Cookie(default=None, alias=OAUTH_COOKIE_NAME),
    db: Session = Depends(get_db),
    github_client: httpx.Client = Depends(get_github_client),
):
    """Finish the GitHub sign-in: check state, exchange the code, start a Hoot session."""
    verifier = verified_code_verifier(oauth_cookie, state)

    # Without a code the user cancelled on GitHub (GitHub then sends ?error=access_denied).
    if code is None:
        return redirect_after_sign_in(SIGN_IN_FAILED_URL)

    try:
        tokens = github.exchange_code(github_client, code, verifier)
        github_user = github.fetch_user(github_client, tokens.access_token)
    except github.GitHubError as error:
        logger.warning("GitHub sign-in failed: %s", error)
        return redirect_after_sign_in(SIGN_IN_FAILED_URL)

    user = save_github_user(db, github_user, tokens)

    response = redirect_after_sign_in(f"{FRONTEND_URL}/")
    claims = {"sub": str(user.id), "gen": session_generations.current(db, user.id)}
    set_session_cookie(response, create_access_token(data=claims))
    return response


@app.post("/logout", status_code=status.HTTP_204_NO_CONTENT)
def logout(
    response: Response,
    token: str | None = Depends(session_cookie),
    db: Session = Depends(get_db),
):
    """Log the user out on every device: end all their sessions, delete their GitHub tokens
    and the session cookie. Without a valid session only the cookie is deleted.
    """
    session = active_session(db, token)
    if session is not None:
        user, _ = session
        session_generations.advance(db, user.id)
        github_tokens.forget_tokens(db, user)
    clear_session_cookie(response)


@app.get("/profile", response_model=schemas.UserResponse)
def get_profile(current_user: models.User = Depends(get_current_user)):
    return current_user


@app.get("/overview", response_model=schemas.Overview)
def get_overview(
    current_user: models.User = Depends(get_current_user),
    db: Session = Depends(get_db),
    github_client: httpx.Client = Depends(get_github_client),
):
    """Return everything on GitHub that is waiting on the user."""
    return github_tokens.call_as_user(
        db,
        github_client,
        current_user,
        lambda access_token: overview.fetch_overview(github_client, access_token),
    )


@app.get("/lists/{name}", response_model=schemas.ListPage)
def get_list(
    name: lists.ListName,
    sort: lists.ListSort = "updated",
    after: str | None = Query(None, max_length=200, pattern=r"^[A-Za-z0-9+/=_-]+$"),
    current_user: models.User = Depends(get_current_user),
    db: Session = Depends(get_db),
    github_client: httpx.Client = Depends(get_github_client),
):
    """Return one page of one of the overview's lists; `after` continues from the previous page."""
    return github_tokens.call_as_user(
        db,
        github_client,
        current_user,
        lambda access_token: lists.fetch_list(github_client, access_token, name, sort, after),
    )


@app.get("/overview/filters", response_model=schemas.OverviewFilters)
def get_overview_filters(
    current_user: models.User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Return the user's overview filters: hidden owners/repositories and shown labels."""
    return overview_filters.stored_filters(db, current_user)


@app.put("/overview/filters", response_model=schemas.OverviewFilters)
def put_overview_filters(
    filters: schemas.OverviewFilters,
    current_user: models.User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Replace the user's overview filters and return them as stored."""
    overview_filters.replace_filters(db, current_user, filters.hidden, filters.labels)
    return overview_filters.stored_filters(db, current_user)


@app.get("/item-states", response_model=list[schemas.ItemState])
def get_item_states(
    current_user: models.User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Return the items the user marked as done or snoozed, while that still applies."""
    return item_states.stored_states(db, current_user, datetime.now(timezone.utc))


@app.put("/item-states", response_model=schemas.ItemState)
def put_item_state(
    change: schemas.ItemStateChange,
    current_user: models.User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Mark an item as done or snooze it, replacing any earlier state; returns the stored state."""
    now = datetime.now(timezone.utc)
    if change.state == "done":
        return item_states.mark_done(db, current_user, change.url, now)
    try:
        return item_states.snooze(db, current_user, change.url, change.until, now)
    except item_states.InvalidSnooze as error:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(error)) from error


@app.delete("/item-states", status_code=status.HTTP_204_NO_CONTENT)
def delete_item_state(
    url: str = Query(max_length=schemas.ITEM_URL_MAX_LENGTH, pattern=schemas.ITEM_URL_PATTERN),
    current_user: models.User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Show the item again; succeeds also when it had no state."""
    item_states.forget(db, current_user, url, datetime.now(timezone.utc))


@app.get("/orgs/{organization}/overview", response_model=schemas.OrgOverview)
def get_org_overview(
    organization: str = PathParam(max_length=39, pattern=r"^[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?$"),
    current_user: models.User = Depends(get_current_user),
    db: Session = Depends(get_db),
    github_client: httpx.Client = Depends(get_github_client),
):
    """Return the team view of an organization where Hoot is installed for the user."""
    try:
        return github_tokens.call_as_user(
            db,
            github_client,
            current_user,
            lambda access_token: org_overview.fetch_org_overview(
                github_client, access_token, organization
            ),
        )
    except org_overview.OrganizationNotFound:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Hoot isn't installed on this organization, or you can't see it.",
        )


@app.get("/github/installations", response_model=schemas.GitHubAccess)
def get_github_installations(
    current_user: models.User = Depends(get_current_user),
    db: Session = Depends(get_db),
    github_client: httpx.Client = Depends(get_github_client),
):
    """List the accounts where Hoot can see the user's repositories, and where to add more."""
    installations = github_tokens.call_as_user(
        db,
        github_client,
        current_user,
        lambda access_token: github.fetch_installations(github_client, access_token),
    )
    return {"install_url": github.INSTALL_URL, "installations": installations}


def run_dev_server() -> None:
    """Start the API on http://localhost:8000 and restart it when backend code changes."""
    uvicorn.run(
        "backend.app.main:app",
        reload=True,
        reload_dirs=[str(REPO_ROOT / "backend")],
        app_dir=str(REPO_ROOT),
    )


if __name__ == "__main__":
    run_dev_server()
