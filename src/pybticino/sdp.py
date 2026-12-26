"""Session descriptions (SDP) as the devices take them.

Plain functions on the text of a description, with no connection involved.
"""

from itertools import zip_longest
import re
import secrets

# What an H264 format without a profile stands for in libwebrtc, which is what
# the devices and the browsers use.
_DEFAULT_H264_PROFILE = "42e01f"

_CODEC = re.compile(r"^a=rtpmap:(\d+) (\S+)", re.MULTILINE)
_FORMAT_LINE = re.compile(r"a=(rtpmap|fmtp|rtcp-fb):(\d+) ")
_PROFILE = re.compile(r"(?<=profile-level-id=)\w+")
_FORMAT_PROFILE = re.compile(r"^a=fmtp:(\d+) .*?profile-level-id=(\w+)", re.MULTILINE)
_NEGOTIATED = ("a=extmap", "a=rtcp-rsize", "a=rtcp-fb:")


def answer_with_offered(answer: str, offer: str) -> str:
    """Leave in an answer only the formats and extensions of the device's offer.

    A browser's own offer, sent to the device as the answer to a ring, lists
    every format the browser knows. After such an answer a BNC1 (2.03.11) sent
    video that Chrome counted and could not use: the visitor was heard and never
    seen. The same ring answered with nothing but the offered formats was seen.

    Args:
        answer: The answer, with its sections in the order of the offer.
        offer: The offer the device rings with.

    Returns:
        The answer to send. A section that shares no format with the offer keeps
        its own.

    """
    pairs = zip_longest(_sections(answer), _sections(offer), fillvalue="")
    return "".join(_only_offered(section, offered) for section, offered in pairs)


def answer_without_media(offer: str) -> str:
    """Return an answer to an offer that no connection stands behind.

    It is enough to take a call that is hung up at once.
    """
    fingerprint = ":".join(f"{byte:02X}" for byte in secrets.token_bytes(32))
    ours = {
        "o=": f"o=- {secrets.randbits(62)} 2 IN IP4 127.0.0.1",
        "c=": "c=IN IP4 0.0.0.0",
        "a=ice-ufrag:": f"a=ice-ufrag:{secrets.token_hex(4)}",
        "a=ice-pwd:": f"a=ice-pwd:{secrets.token_hex(12)}",
        "a=fingerprint:": f"a=fingerprint:sha-256 {fingerprint}",
        "a=setup:": "a=setup:active",
        "a=sendonly": "a=recvonly",
    }
    theirs = ("a=ssrc", "a=msid", "a=candidate:", "a=end-of-candidates")
    lines = [
        next((our_line for start, our_line in ours.items() if line.startswith(start)), line)
        for line in re.sub(r"^(m=\w+) \d+", r"\1 9", offer, flags=re.MULTILINE).splitlines()
        if not line.startswith(theirs)
    ]
    return "".join(f"{line}\r\n" for line in lines)


def _sections(sdp: str) -> list[str]:
    """Split a description into its session part and its media sections."""
    return re.split(r"^(?=m=)", sdp, flags=re.MULTILINE)


def _only_offered(section: str, offered: str) -> str:
    """Reduce one section of an answer to what the same section offers."""
    offered_lines = set(offered.splitlines())
    offered_codecs = {number: codec.upper() for number, codec in _CODEC.findall(offered)}
    shared = {number for number, codec in _CODEC.findall(section) if offered_codecs.get(number) == codec.upper()}
    if section.startswith("m=") and not shared:
        return section
    profiles = dict(_FORMAT_PROFILE.findall(offered))

    lines = []
    for line in section.splitlines():
        about = _FORMAT_LINE.match(line)
        if about and about[2] not in shared:
            continue
        if line.startswith(_NEGOTIATED) and line not in offered_lines:
            continue
        if line.startswith("m="):
            media, port, protocol, *numbers = line.split()
            line = " ".join([media, port, protocol, *(number for number in numbers if number in shared)])
        elif about and about[1] == "fmtp":
            line = _PROFILE.sub(profiles.get(about[2], _DEFAULT_H264_PROFILE), line)
        lines.append(line)
    return "".join(f"{line}\r\n" for line in lines)
