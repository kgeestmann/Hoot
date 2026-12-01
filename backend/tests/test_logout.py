import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import jwt

from backend.app import models, session_generations
from backend.app.config import ALGORITHM, SECRET_KEY
from backend.app.database import SessionLocal
from backend.app.main import SESSION_COOKIE_NAME, create_access_token


def session_token(user_id, **claims):
    return create_access_token(data={"sub": str(user_id), **claims})


def log_out(client, token):
    client.cookies.set(SESSION_COOKIE_NAME, token)
    return client.post("/logout")


def profile_status(client, token):
    client.cookies.set(SESSION_COOKIE_NAME, token)
    return client.get("/profile").status_code


def stored_user(user_id):
    with SessionLocal() as db:
        return db.get(models.User, user_id)


def generation(user_id):
    with SessionLocal() as db:
        return session_generations.current(db, user_id)


def test_logout_ends_the_session_also_for_a_copied_cookie(client, user):
    token = session_token(user["id"])

    assert log_out(client, token).status_code == 204
    assert profile_status(client, token) == 401


def test_logout_ends_the_sessions_on_other_devices(client, user):
    this_device, other_device = session_token(user["id"]), session_token(user["id"])

    log_out(client, this_device)

    assert profile_status(client, other_device) == 401


def test_logout_deletes_the_stored_github_tokens(client, user):
    log_out(client, session_token(user["id"]))

    assert stored_user(user["id"]).github_access_token is None


def test_logout_leaves_other_users_alone(client, user):
    with SessionLocal() as db:
        other = models.User(github_id=1, login="hubot", github_access_token="encrypted")
        db.add(other)
        db.commit()
        other_id = other.id

    log_out(client, session_token(user["id"]))

    assert profile_status(client, session_token(other_id)) == 200
    assert stored_user(other_id).github_access_token == "encrypted"


def test_logout_with_an_ended_session_only_deletes_the_cookie(client, user):
    token = session_token(user["id"])
    log_out(client, token)

    response = log_out(client, token)

    assert response.status_code == 204
    assert "max-age=0" in response.headers["set-cookie"].lower()
    assert generation(user["id"]) == 1


def test_logout_with_an_invalid_token_changes_nothing(client, user):
    assert log_out(client, "not-a-jwt").status_code == 204
    assert generation(user["id"]) == 0
    assert stored_user(user["id"]).github_access_token is not None


def test_simultaneous_logouts_all_count(client, user):
    logouts = 8
    start = threading.Barrier(logouts)

    def advance():
        with SessionLocal() as db:
            start.wait()
            session_generations.advance(db, user["id"])

    with ThreadPoolExecutor(max_workers=logouts) as pool:
        for result in [pool.submit(advance) for _ in range(logouts)]:
            result.result()

    assert generation(user["id"]) == logouts


def test_a_session_of_the_current_generation_is_accepted(client, user):
    log_out(client, session_token(user["id"]))

    assert profile_status(client, session_token(user["id"], gen=1)) == 200


def test_a_renewed_session_keeps_its_generation(client, user):
    log_out(client, session_token(user["id"]))
    now = datetime.now(timezone.utc)
    half_over = jwt.encode(
        {"sub": str(user["id"]), "auth_time": int(now.timestamp()) - 2700, "gen": 1, "exp": now + timedelta(minutes=15)},
        SECRET_KEY,
        algorithm=ALGORITHM,
    )
    client.cookies.set(SESSION_COOKIE_NAME, half_over)

    response = client.get("/profile")

    renewed = jwt.decode(response.cookies[SESSION_COOKIE_NAME], SECRET_KEY, algorithms=[ALGORITHM])
    assert renewed["gen"] == 1
