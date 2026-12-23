"""Tests for the Bosch API HTTP client."""

import json
import traceback
from http.client import BadStatusLine, IncompleteRead, InvalidURL
from unittest.mock import MagicMock, patch
from urllib.error import HTTPError, URLError

import pytest

import bosch_flow_mcp.api as api_module
import bosch_flow_mcp.auth as auth_module
from bosch_flow_mcp.api import (
    BoschAPIError,
    BoschAuthError,
    BoschForbiddenError,
    BoschRateLimitError,
)
from tests.test_token_replies import DEEP_BODY


@pytest.fixture(autouse=True)
def patch_refresh_token(monkeypatch):
    """Patch refresh_token to return a fake token in all API tests.

    Through `monkeypatch`, since a test here calls it too: a `patch` exits first
    and `monkeypatch` then restores the fake, for the rest of the session.
    """
    monkeypatch.setattr(api_module, "refresh_token", MagicMock(return_value="fake_access_token"))


def _mock_urlopen(response_data: dict):
    """Create a mock urlopen context manager returning JSON."""
    mock_resp = MagicMock()
    mock_resp.__enter__ = lambda s: s
    mock_resp.__exit__ = MagicMock(return_value=False)
    mock_resp.read.return_value = json.dumps(response_data).encode()
    return mock_resp


def test_get_success():
    with patch("urllib.request.urlopen", return_value=_mock_urlopen({"bikes": []})):
        result = api_module.get("/bike-profile/smart-system/v1/bikes")
    assert result == {"bikes": []}


def test_get_404_returns_none():
    err = HTTPError(url="", code=404, msg="Not Found", hdrs={}, fp=None)
    with patch("urllib.request.urlopen", side_effect=err):
        result = api_module.get("/some/path")
    assert result is None


def test_get_403_raises_forbidden():
    """403 must raise (not return None) so routing can distinguish wrong-client."""
    err = HTTPError(url="", code=403, msg="Forbidden", hdrs={}, fp=None)
    with patch("urllib.request.urlopen", side_effect=err):
        with pytest.raises(BoschForbiddenError):
            api_module.get("/some/path")


def test_forbidden_is_subclass_of_api_error():
    """run_sync's except BoschAPIError and the soc handler rely on this hierarchy."""
    assert issubclass(BoschForbiddenError, BoschAPIError)


def test_get_429_raises_rate_limit():
    err = HTTPError(url="", code=429, msg="Too Many Requests", hdrs={}, fp=None)
    with patch("urllib.request.urlopen", side_effect=err):
        with pytest.raises(BoschRateLimitError):
            api_module.get("/some/path")


def test_get_401_retries_then_raises():
    err = HTTPError(url="", code=401, msg="Unauthorized", hdrs={}, fp=None)
    with patch("urllib.request.urlopen", side_effect=err):
        with pytest.raises(BoschAuthError, match="failed after retry"):
            api_module.get("/some/path", retries=2)


def test_a_rejected_token_is_retried_with_the_token_file_as_it_is_now(tmp_path, monkeypatch):
    """A 401 on a data request is answered by reading the file again, so a
    token `bosch-flow-mcp auth` saved in the meantime is the one retried."""
    tokens = tmp_path / "bosch_tokens.json"
    tokens.write_text(json.dumps({"access_token": "tok-old", "expiry": 9999999999}))
    monkeypatch.setattr(auth_module, "BOSCH_TOKENS_PATH", tokens)
    monkeypatch.setattr(api_module, "refresh_token", auth_module.refresh_token)
    sent = []

    def urlopen(request, timeout=None):
        sent.append(request.get_header("Authorization"))
        if len(sent) == 1:
            tokens.write_text(json.dumps({"access_token": "tok-new", "expiry": 9999999999}))
            raise HTTPError(url="", code=401, msg="Unauthorized", hdrs={}, fp=None)
        return _mock_urlopen({})

    with patch("urllib.request.urlopen", urlopen):
        api_module.get("/some/path")
    assert sent == ["Bearer tok-old", "Bearer tok-new"]


def test_get_network_error_raises():
    with patch("urllib.request.urlopen", side_effect=URLError("connection refused")):
        with pytest.raises(BoschAPIError, match="Network error"):
            api_module.get("/some/path")


def _answering(read):
    resp = _mock_urlopen({})
    resp.read = MagicMock(side_effect=read) if isinstance(read, Exception) else lambda: read
    return MagicMock(return_value=resp)


SECRET = "serial=SN-SECRET"
TRANSPORT_FAULTS = {
    "timeout": TimeoutError(SECRET),
    "reset": ConnectionResetError(104, SECRET),
    "cut-short": IncompleteRead(SECRET.encode(), 100),
    "not-http": BadStatusLine(SECRET),
}


@pytest.mark.parametrize("fault", TRANSPORT_FAULTS.values(), ids=TRANSPORT_FAULTS)
@pytest.mark.parametrize("stage", ["connecting", "reading"])
def test_a_transport_fault_is_a_network_error_in_fixed_text(fault, stage):
    urlopen = MagicMock(side_effect=fault) if stage == "connecting" else _answering(fault)
    with patch("urllib.request.urlopen", urlopen), pytest.raises(BoschAPIError) as caught:
        api_module.get("/some/path")
    assert type(caught.value) is BoschAPIError
    assert str(caught.value) == "Network error. Check your connection."
    assert SECRET not in "".join(traceback.format_exception(caught.value))
    assert urlopen.call_count == 1


@pytest.mark.parametrize(
    "body",
    [b"<html>SN-SECRET</html>", b"\xff SN-SECRET", DEEP_BODY],
    ids=["not-json", "not-utf-8", "too-deep"],
)
def test_a_body_that_cannot_be_read_is_an_api_error_in_fixed_text(body):
    urlopen = _answering(body)
    with patch("urllib.request.urlopen", urlopen), pytest.raises(BoschAPIError) as caught:
        api_module.get("/some/path")
    assert type(caught.value) is BoschAPIError
    assert str(caught.value) == "Bosch's answer could not be read."
    assert "SN-SECRET" not in "".join(traceback.format_exception(caught.value))
    assert urlopen.call_count == 1


def test_an_empty_body_is_an_empty_object():
    with patch("urllib.request.urlopen", _answering(b" \n")):
        assert api_module.get("/some/path") == {}


def test_an_id_that_cannot_go_in_a_url_is_not_a_network_error():
    """Advice to check the connection would hide that the argument is what is wrong."""
    with patch("urllib.request.urlopen", side_effect=InvalidURL("control characters")):
        with pytest.raises(InvalidURL):
            api_module.get("/v1/My Bike")


def test_get_500_raises_api_error():
    mock_fp = MagicMock()
    mock_fp.read.return_value = b"Internal Server Error"
    err = HTTPError(url="", code=500, msg="Server Error", hdrs={}, fp=mock_fp)
    with patch("urllib.request.urlopen", side_effect=err):
        with pytest.raises(BoschAPIError, match="500"):
            api_module.get("/some/path")


class TestRefreshFailuresReachCallersClassified:
    """api.get maps the two types refresh_token guarantees, and nothing else.

    The messages are asserted by equality, so they stay fixed text and carry
    nothing of the exception they replace.
    """

    def _get_with_refresh_raising(self, exc, monkeypatch):
        monkeypatch.setattr(api_module, "refresh_token", MagicMock(side_effect=exc))
        return api_module.get("/bikes")

    def test_a_refusal_becomes_an_auth_error(self, monkeypatch):
        with pytest.raises(api_module.BoschAuthError) as caught:
            self._get_with_refresh_raising(
                auth_module.TokenRefused("/etc/secret/path is missing"), monkeypatch
            )
        assert str(caught.value) == "Could not obtain an access token. Run: bosch-flow-mcp auth"

    def test_a_network_failure_is_not_an_auth_error(self, monkeypatch):
        with pytest.raises(api_module.BoschAPIError) as caught:
            self._get_with_refresh_raising(
                auth_module.RefreshNetworkError("/etc/secret/path timed out"), monkeypatch
            )
        assert not isinstance(caught.value, api_module.BoschAuthError)
        assert str(caught.value) == "Network error. Check your connection."


class TestNothingLoggedCarriesTheRequestPath:
    """An MCP client captures this server's stderr to a file on disk.

    Some request paths carry a part number and a battery serial, so a log
    line naming one writes it to disk.
    """

    def test_a_403_logs_the_host_not_the_path(self, monkeypatch, caplog):
        import logging

        secret_path = "/capacity-testers?partNumber=PART-SECRET&serialNumber=SN-SECRET"
        monkeypatch.setattr(api_module, "refresh_token", lambda: "tok")
        monkeypatch.setattr(
            api_module.urllib.request,
            "urlopen",
            MagicMock(side_effect=HTTPError("https://example.invalid", 403, "no", {}, None)),
        )

        with caplog.at_level(logging.INFO, logger="bosch_flow_mcp.api"):
            with pytest.raises(BoschForbiddenError):
                api_module.get(secret_path)

        logged = " ".join(r.getMessage() for r in caplog.records)
        assert "PART-SECRET" not in logged
        assert "SN-SECRET" not in logged
        assert "capacity-testers" not in logged
