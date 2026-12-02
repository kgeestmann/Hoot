import pytest
from fastapi.testclient import TestClient

from backend.app import rate_limit
from backend.app.body_limit import MAX_BODY_BYTES
from backend.app.main import app
from backend.app.rate_limit import FixedWindowCounter, client_key

SIGN_IN_LIMIT = rate_limit.SIGN_IN.limit


class FakeClock:
    def __init__(self, now=1000.0):
        self.now = now

    def __call__(self):
        return self.now


def start_sign_in(client):
    return client.get("/auth/github/login", follow_redirects=False)


# --- The counter ---


def test_counter_allows_the_limit_and_then_says_how_long_to_wait():
    clock = FakeClock(now=1000.0)
    counter = FixedWindowCounter(limit=2, window_seconds=60, clock=clock)

    assert counter.hit("a") is None
    assert counter.hit("a") is None
    # 1000 lies in the window 960-1020.
    assert counter.hit("a") == pytest.approx(20)


def test_counter_starts_over_in_the_next_window():
    clock = FakeClock(now=1000.0)
    counter = FixedWindowCounter(limit=1, window_seconds=60, clock=clock)
    counter.hit("a")

    clock.now = 1020.0

    assert counter.hit("a") is None


def test_counter_counts_each_key_on_its_own():
    counter = FixedWindowCounter(limit=1, clock=FakeClock())
    counter.hit("a")

    assert counter.hit("b") is None


# --- Client addresses ---


@pytest.mark.parametrize(
    ("client", "key"),
    [
        (("203.0.113.7", 1234), "203.0.113.7"),
        (("2001:db8:1:2:aaaa::1", 1234), "2001:db8:1:2::/64"),
        (("::ffff:203.0.113.7", 1234), "203.0.113.7"),
        (("testclient", 50000), "testclient"),
        (None, "unknown"),
    ],
)
def test_client_key(client, key):
    assert client_key({"client": client}) == key


def test_addresses_in_one_ipv6_64_share_a_count():
    first = client_key({"client": ("2001:db8:1:2::1", 1)})
    second = client_key({"client": ("2001:db8:1:2:ffff:ffff:ffff:ffff", 1)})

    assert first == second


# --- On the app ---


def test_sign_in_is_limited_per_address(client):
    for _ in range(SIGN_IN_LIMIT):
        assert start_sign_in(client).status_code == 302

    response = start_sign_in(client)

    assert response.status_code == 429
    assert response.json() == {"detail": "Too many requests. Please try again in a minute."}
    assert 1 <= int(response.headers["Retry-After"]) <= rate_limit.WINDOW_SECONDS


def test_another_address_can_still_sign_in(client):
    for _ in range(SIGN_IN_LIMIT + 1):
        start_sign_in(client)

    other_address = TestClient(app, client=("203.0.113.9", 4321))

    assert start_sign_in(other_address).status_code == 302


def test_the_sign_in_limit_leaves_the_rest_of_the_api_alone(client):
    for _ in range(SIGN_IN_LIMIT + 1):
        start_sign_in(client)

    assert client.get("/").status_code == 200


def test_the_rest_of_the_api_is_limited_too(client, monkeypatch):
    monkeypatch.setattr(rate_limit.API, "limit", 3)
    for _ in range(3):
        assert client.get("/").status_code == 200

    assert client.get("/").status_code == 429


@pytest.mark.parametrize("chunked", [False, True])
def test_oversized_bodies_count_toward_the_limit(client, monkeypatch, chunked):
    monkeypatch.setattr(rate_limit.API, "limit", 2)
    oversized = b"x" * (MAX_BODY_BYTES + 1)
    for _ in range(2):
        content = iter([oversized]) if chunked else oversized
        response = client.put("/overview/filters", content=content, headers={"Content-Type": "application/json"})
        assert response.status_code == 413

    assert client.get("/").status_code == 429


def test_a_limited_request_is_refused_before_the_session_check(client, monkeypatch):
    monkeypatch.setattr(rate_limit.API, "limit", 0)

    assert client.get("/profile").status_code == 429


def test_the_refusal_carries_cors_headers_for_the_frontend(client, monkeypatch):
    monkeypatch.setattr(rate_limit.API, "limit", 0)

    response = client.get("/profile", headers={"Origin": "http://localhost:4200"})

    assert response.status_code == 429
    assert response.headers["access-control-allow-origin"] == "http://localhost:4200"


def test_the_proxy_prefix_is_ignored_when_matching_routes(client):
    behind_proxy = TestClient(app, root_path="/api")
    for _ in range(SIGN_IN_LIMIT):
        behind_proxy.get("/api/auth/github/login", follow_redirects=False)

    assert behind_proxy.get("/api/auth/github/login", follow_redirects=False).status_code == 429
