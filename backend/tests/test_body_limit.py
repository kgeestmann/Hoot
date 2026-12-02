import json

from backend.app.body_limit import MAX_BODY_BYTES
from backend.app.main import SESSION_COOKIE_NAME, create_access_token

JSON_HEADERS = {"Content-Type": "application/json"}


def sign_in_as(client, user_id):
    client.cookies.set(SESSION_COOKIE_NAME, create_access_token(data={"sub": str(user_id)}))


def put_filters_raw(client, content, headers=JSON_HEADERS):
    return client.put("/overview/filters", content=content, headers=headers)


def test_a_body_over_the_limit_is_refused_before_the_session_check(client):
    response = put_filters_raw(client, b"x" * (MAX_BODY_BYTES + 1))

    assert response.status_code == 413
    assert response.json() == {"detail": "The request body is too large."}


def test_a_body_without_content_length_is_counted(client):
    chunks = (b"x" * 1024 for _ in range(MAX_BODY_BYTES // 1024 + 1))

    response = put_filters_raw(client, chunks)

    assert response.status_code == 413


def test_a_body_larger_than_its_content_length_is_refused(client):
    response = put_filters_raw(
        client, b"x" * (MAX_BODY_BYTES + 1), headers={**JSON_HEADERS, "Content-Length": "10"}
    )

    assert response.status_code == 413


def test_a_body_at_the_limit_reaches_the_route(client):
    start, end = b'{"hidden": [], "padding": "', b'"}'
    body = start + b"x" * (MAX_BODY_BYTES - len(start) - len(end)) + end

    response = put_filters_raw(client, body)

    assert len(body) == MAX_BODY_BYTES
    assert response.status_code == 401


def test_the_largest_filters_fit_under_the_limit(client, user):
    sign_in_as(client, user["id"])
    # 140 characters each, the longest scope the schema accepts.
    hidden = [f"{'o' * 39}/{index:03d}{'r' * 97}" for index in range(500)]
    # 50 characters outside the BMP each, escaped as surrogate pairs (12 bytes per character).
    labels = [chr(0x20000 + index) * 50 for index in range(100)]
    body = json.dumps({"hidden": hidden, "labels": labels}).encode("ascii")

    response = put_filters_raw(client, body)

    assert len(body) < MAX_BODY_BYTES
    assert response.status_code == 200
    assert len(response.json()["hidden"]) == 500


def test_a_refused_request_does_not_reach_its_route(client, user):
    sign_in_as(client, user["id"])

    response = client.post("/logout", content=b"x" * (MAX_BODY_BYTES + 1))

    assert response.status_code == 413
    assert client.get("/profile").status_code == 200


def test_the_refusal_carries_cors_headers_for_the_frontend(client):
    response = put_filters_raw(
        client,
        b"x" * (MAX_BODY_BYTES + 1),
        headers={**JSON_HEADERS, "Origin": "http://localhost:4200"},
    )

    assert response.status_code == 413
    assert response.headers["access-control-allow-origin"] == "http://localhost:4200"
