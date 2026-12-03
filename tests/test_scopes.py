from job_tracker.constants import SCOPES
from job_tracker.google_io import _scopes_ok


class _Creds:
    def __init__(self, scopes):
        self.scopes = scopes


def test_empty_scopes_are_not_treated_as_valid():
    assert _scopes_ok(_Creds([])) is False
    assert _scopes_ok(_Creds(None)) is False
    assert _scopes_ok(_Creds(())) is False


def test_missing_scope_is_rejected_and_a_full_grant_is_accepted():
    assert _scopes_ok(_Creds(SCOPES[:2])) is False
    assert _scopes_ok(_Creds(list(SCOPES))) is True
    assert _scopes_ok(_Creds([*SCOPES, "https://www.googleapis.com/auth/gmail.send"])) is True
