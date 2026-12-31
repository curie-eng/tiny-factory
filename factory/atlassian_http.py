"""Shared Atlassian HTTP session and error mapping."""
from requests import HTTPError, RequestException, Session

class NoRedirectSession(Session):
    def request(self, *args, **kwargs):
        kwargs["allow_redirects"], kwargs["timeout"] = False, 20
        resp = super().request(*args, **kwargs)
        if 300 <= resp.status_code < 400:
            raise RequestException("Redirects are not allowed.")
        if resp.status_code == 429:
            resp.raise_for_status()
        return resp

def atlassian_call(label, fn, *args, missing=None, value_errors=(ValueError,), **kwargs):
    try:
        return fn(*args, **kwargs)
    except HTTPError as exc:
        code = getattr(exc.response, "status_code", 0)
        if missing is not None and code == missing:
            return None
        if missing is not None or not (400 <= code < 500 and code != 429):
            raise RuntimeError(f"{label} request failed.") from None
        raise ValueError(f"{label} refused the request (HTTP {code}).") from None
    except (RequestException, KeyError, TypeError, *value_errors):
        raise RuntimeError(f"{label} request failed.") from None
