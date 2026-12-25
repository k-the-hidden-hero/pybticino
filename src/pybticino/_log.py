"""What must not reach a debug log."""

import re
from typing import Any

_LINK_WITH_QUERY = re.compile(r"(https?://[^\s\"'?]+\?)[^\s\"'\\]+")


def without_link_keys(data: Any) -> str:
    """Return the text of a message, without what makes its links work.

    The links to the visitor's photo open without a login: the key is in their
    query string. Debug logs end up in public issues.
    """
    return _LINK_WITH_QUERY.sub(r"\1<redacted>", str(data))
