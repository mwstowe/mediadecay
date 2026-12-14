"""Shared HTTP helpers for the app clients."""
import requests

_MAX_BODY = 300


def raise_for_status(r: requests.Response) -> None:
    """Like Response.raise_for_status, but keeps the app's explanation.

    Sonarr, Radarr and Medusa say why they refused a request in the response body
    (for example "Root folder '/x' does not exist"). The bare status line, "400 Bad
    Request", hides that, which leaves a failed move with nothing to go on.
    """
    try:
        r.raise_for_status()
    except requests.HTTPError as e:
        body = " ".join((r.text or "").split())[:_MAX_BODY]
        if not body:
            raise
        raise requests.HTTPError(f"{e} - {body}", response=r, request=e.request) from e
