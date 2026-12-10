"""HTTP requests shared by the service updaters."""

from urllib.error import HTTPError, URLError
from urllib.request import urlopen


def fetch(request, *, error_prefix, read_body=True):
    try:
        with urlopen(request, timeout=30) as response:
            return response.read() if read_body else None
    except HTTPError as error:
        error.close()
        raise RuntimeError(f"{error_prefix}: {error.code} {error.reason}") from error
    except OSError as error:
        reason = error.reason if isinstance(error, URLError) else error
        raise RuntimeError(f"{error_prefix}: {reason}") from error
