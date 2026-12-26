"""Tests for the session descriptions the devices take."""

import re

from pybticino.sdp import answer_with_offered, answer_without_media


def crlf(text: str) -> str:
    return "".join(f"{line.strip()}\r\n" for line in text.strip().splitlines())


# What a Classe 100X (BNC1, 2.03.11) offers when it rings: one format each, and
# no H264 profile. In a live view it names 42e01f.
DEVICE_OFFER = crlf("""
    v=0
    o=- 1234567890 2 IN IP4 127.0.0.1
    s=-
    t=0 0
    a=group:BUNDLE video0 audio1
    m=video 9 UDP/TLS/RTP/SAVPF 96
    c=IN IP4 0.0.0.0
    a=setup:actpass
    a=ice-ufrag:device
    a=ice-pwd:devicedevicedevicedevice
    a=rtcp-mux
    a=sendonly
    a=rtpmap:96 H264/90000
    a=rtcp-fb:96 nack
    a=rtcp-fb:96 nack pli
    a=fmtp:96 packetization-mode=1
    a=ssrc:1 msid:user@host webrtctransceiver0
    a=ssrc:1 cname:user@host
    a=mid:video0
    a=fingerprint:sha-256 AA:BB
    a=candidate:1 1 UDP 1 192.0.2.1 5000 typ host
    m=audio 9 UDP/TLS/RTP/SAVPF 111
    c=IN IP4 0.0.0.0
    a=setup:actpass
    a=ice-ufrag:device
    a=ice-pwd:devicedevicedevicedevice
    a=rtcp-mux
    a=sendrecv
    a=rtpmap:111 OPUS/48000/2
    a=rtcp-fb:111 nack pli
    a=fmtp:111 sprop-maxcapturerate=16000;sprop-stereo=1
    a=ssrc:2 cname:user@host
    a=mid:audio1
    a=fingerprint:sha-256 AA:BB
""")

# What Chrome 159 says of itself, in the order of the device's sections.
BROWSER_ANSWER = crlf("""
    v=0
    o=- 42 2 IN IP4 127.0.0.1
    s=-
    t=0 0
    a=group:BUNDLE video0 audio1
    a=extmap-allow-mixed
    m=video 9 UDP/TLS/RTP/SAVPF 96 102 104
    c=IN IP4 0.0.0.0
    a=ice-ufrag:browser
    a=setup:active
    a=mid:video0
    a=extmap:1 urn:ietf:params:rtp-hdrext:toffset
    a=recvonly
    a=rtcp-mux
    a=rtcp-rsize
    a=rtpmap:96 H264/90000
    a=rtcp-fb:96 goog-remb
    a=rtcp-fb:96 nack
    a=rtcp-fb:96 nack pli
    a=fmtp:96 level-asymmetry-allowed=1;packetization-mode=1;profile-level-id=42001f
    a=rtpmap:102 H264/90000
    a=rtcp-fb:102 nack
    a=fmtp:102 level-asymmetry-allowed=1;packetization-mode=0;profile-level-id=42001f
    a=rtpmap:104 H264/90000
    a=fmtp:104 level-asymmetry-allowed=1;packetization-mode=1;profile-level-id=42e01f
    m=audio 9 UDP/TLS/RTP/SAVPF 111 63 9
    c=IN IP4 0.0.0.0
    a=ice-ufrag:browser
    a=setup:active
    a=mid:audio1
    a=extmap:14 urn:ietf:params:rtp-hdrext:ssrc-audio-level
    a=sendrecv
    a=rtcp-mux
    a=rtpmap:111 opus/48000/2
    a=rtcp-fb:111 transport-cc
    a=fmtp:111 minptime=10;useinbandfec=1
    a=rtpmap:63 red/48000/2
    a=fmtp:63 111/111
    a=rtpmap:9 G722/8000
    a=ssrc:7 cname:browser
""")


class TestAnswerWithOffered:
    """An answer names what the device offered, and nothing else."""

    def test_only_the_offered_formats_and_attributes_stay(self):
        assert answer_with_offered(BROWSER_ANSWER, DEVICE_OFFER) == crlf("""
            v=0
            o=- 42 2 IN IP4 127.0.0.1
            s=-
            t=0 0
            a=group:BUNDLE video0 audio1
            m=video 9 UDP/TLS/RTP/SAVPF 96
            c=IN IP4 0.0.0.0
            a=ice-ufrag:browser
            a=setup:active
            a=mid:video0
            a=recvonly
            a=rtcp-mux
            a=rtpmap:96 H264/90000
            a=rtcp-fb:96 nack
            a=rtcp-fb:96 nack pli
            a=fmtp:96 level-asymmetry-allowed=1;packetization-mode=1;profile-level-id=42e01f
            m=audio 9 UDP/TLS/RTP/SAVPF 111
            c=IN IP4 0.0.0.0
            a=ice-ufrag:browser
            a=setup:active
            a=mid:audio1
            a=sendrecv
            a=rtcp-mux
            a=rtpmap:111 opus/48000/2
            a=fmtp:111 minptime=10;useinbandfec=1
            a=ssrc:7 cname:browser
        """)

    def test_the_profile_is_the_one_the_device_names(self):
        offer = DEVICE_OFFER.replace("packetization-mode=1", "packetization-mode=1;profile-level-id=64001f")
        answer = answer_with_offered(BROWSER_ANSWER, offer)
        assert re.findall(r"profile-level-id=(\w+)", answer) == ["64001f"]

    def test_what_the_device_offers_too_stays(self):
        """An extension keeps its number, so only the same line is the same thing."""
        shared = "a=extmap:1 urn:ietf:params:rtp-hdrext:toffset\r\n"
        offer = DEVICE_OFFER.replace("a=mid:video0\r\n", f"a=mid:video0\r\n{shared}a=rtcp-rsize\r\n")
        answer = answer_with_offered(BROWSER_ANSWER, offer)
        assert shared in answer
        assert "a=rtcp-rsize\r\n" in answer
        assert "ssrc-audio-level" not in answer

    def test_each_format_keeps_the_profile_of_its_own_offer(self):
        offer = DEVICE_OFFER.replace("SAVPF 96", "SAVPF 96 104").replace(
            "a=ssrc:1 cname", "a=rtpmap:104 H264/90000\r\na=fmtp:104 profile-level-id=640c1f\r\na=ssrc:1 cname"
        )
        answer = answer_with_offered(BROWSER_ANSWER, offer)
        assert re.findall(r"a=fmtp:(96|104) .*profile-level-id=(\w+)", answer) == [("96", "42e01f"), ("104", "640c1f")]

    def test_a_section_without_a_common_format_keeps_its_formats(self):
        """A browser that gives 96 to VP8 cannot show the ring, but it can talk."""
        answer = answer_with_offered(BROWSER_ANSWER.replace("a=rtpmap:96 H264", "a=rtpmap:96 VP8"), DEVICE_OFFER)
        assert "m=video 9 UDP/TLS/RTP/SAVPF 96 102 104\r\n" in answer
        assert "profile-level-id=42001f" in answer
        assert "m=audio 9 UDP/TLS/RTP/SAVPF 111\r\n" in answer


class TestAnswerWithoutMedia:
    """An answer that nobody stands behind, to refuse a call."""

    def test_it_takes_the_offer_as_it_is(self):
        answer = answer_without_media(DEVICE_OFFER)
        for line in ("a=group:BUNDLE video0 audio1", "a=mid:video0", "a=rtpmap:96 H264/90000", "a=mid:audio1"):
            assert f"{line}\r\n" in answer
        assert answer.count("a=setup:active\r\n") == 2
        assert "a=recvonly\r\n" in answer
        assert "a=sendonly" not in answer
        assert "a=sendrecv\r\n" in answer

    def test_nothing_of_the_device_is_sent_back_as_ours(self):
        offer = DEVICE_OFFER.replace("m=video 9", "m=video 5000").replace("c=IN IP4 0.0.0.0", "c=IN IP4 192.0.2.1")
        answer = answer_without_media(offer)
        assert "m=video 9 UDP/TLS/RTP/SAVPF 96\r\nc=IN IP4 0.0.0.0\r\n" in answer
        for theirs in ("192.0.2.1", "1234567890", "ufrag:device", "pwd:device", "AA:BB", "a=ssrc", "a=candidate"):
            assert theirs not in answer

    def test_bundled_sections_share_their_credentials(self):
        answer = answer_without_media(DEVICE_OFFER)
        for name, value in (
            ("ice-ufrag", r"\w{4,}"),
            ("ice-pwd", r"\w{22,}"),
            ("fingerprint", r"sha-256 (?:[0-9A-F]{2}:){31}[0-9A-F]{2}"),
        ):
            found = re.findall(rf"a={name}:({value})\r\n", answer)
            assert len(found) == 2
            assert len(set(found)) == 1
        assert answer_without_media(DEVICE_OFFER) != answer
