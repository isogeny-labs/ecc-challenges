"""GitHub sign-in failures render the site's error page instead of a traceback."""
from authlib.integrations.base_client.errors import OAuthError
from fastapi.testclient import TestClient
import httpx

from ecc_challenges.app import create_app


def test_declined_or_stale_callback_is_a_client_error(database, aws_resources, settings):
    app = create_app(settings, db=database, storage=aws_resources[0])
    with TestClient(app, base_url=settings.public_origin) as client:
        # GitHub sends the user back with ?error= when they cancel on the consent page.
        declined = client.get("/auth/callback?error=access_denied&state=abc", follow_redirects=False)
        assert declined.status_code == 400 and "cancelled" in declined.text
        # A callback whose state is not in the session (expired or replayed) is refused, not a 500.
        stale = client.get("/auth/callback?code=x&state=nope", follow_redirects=False)
        assert stale.status_code == 400 and "expired" in stale.text
        # Neither failure signed anyone in.
        assert client.get("/dashboard", follow_redirects=False).status_code == 401


def test_rejected_client_credentials_is_a_server_error(database, aws_resources, settings, monkeypatch, caplog):
    app = create_app(settings, db=database, storage=aws_resources[0])

    async def bad_credentials(request):
        raise OAuthError(error="incorrect_client_credentials",
                         description="The client_id and/or client_secret passed are incorrect.")
    monkeypatch.setattr(app.state.oauth.github, "authorize_access_token", bad_credentials)
    with TestClient(app, base_url=settings.public_origin) as client, caplog.at_level("ERROR"):
        page = client.get("/auth/callback?code=x&state=y", follow_redirects=False)
    assert page.status_code == 502
    assert "misconfigured" in page.text and "Traceback" not in page.text
    assert page.headers["cache-control"] == "no-store"
    assert any("incorrect_client_credentials" in message for message in caplog.messages)


def test_failed_profile_lookup_is_a_server_error(database, aws_resources, settings, monkeypatch):
    app = create_app(settings, db=database, storage=aws_resources[0])

    async def token(request): return {"access_token": "test"}

    class Profile:
        status_code = 503
        def raise_for_status(self):
            raise httpx.HTTPStatusError("unavailable", request=httpx.Request("GET", "https://api.github.com/user"),
                                        response=httpx.Response(503))
    async def profile(*args, **kwargs): return Profile()
    monkeypatch.setattr(app.state.oauth.github, "authorize_access_token", token)
    monkeypatch.setattr(app.state.oauth.github, "get", profile)
    with TestClient(app, base_url=settings.public_origin) as client:
        page = client.get("/auth/callback?code=x&state=y", follow_redirects=False)
    assert page.status_code == 502 and "usable profile" in page.text
