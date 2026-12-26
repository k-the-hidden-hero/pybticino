# WebRTC Signaling Protocol

This document describes the WebRTC signaling protocol used by BTicino Classe 100X/300X video intercoms via the Netatmo cloud infrastructure. All details were discovered through reverse engineering of the official BTicino/Netatmo Android app (com.netatmo.camera).

## WebSocket Endpoints

The system uses **two separate WebSocket connections** for different purposes:

| Purpose | URL | `app_type` | Description |
|---------|-----|-----------|-------------|
| **Push WS** | `wss://app-ws.netatmo.net/ws/` | `app_camera` | Persistent connection for real-time event notifications (doorbell rings, call offers, connection status) |
| **Signaling WS** | `wss://app-ws.netatmo.net/appws/` | `app_security` | On-demand connection for WebRTC signaling (SDP exchange, ICE candidates, session management) |

!!! important "URL distinction"
    Note the different paths: `/ws/` for push notifications and `/appws/` for signaling. The signaling endpoint is at `app-ws.netatmo.net`, NOT `app.netatmo.net` (which redirects and does not work).

## Subscribe Messages

Both WebSocket connections require a subscribe message after connecting.

### Push WS Subscribe

```json
{
    "action": "Subscribe",
    "access_token": "<oauth_token>",
    "app_type": "app_camera",
    "platform": "Android",
    "version": "4.1.1.3"
}
```

!!! warning "No filter field"
    Do **not** include a `filter` field in the push WS subscribe message. The official app does not send one. Including `filter=silent` or similar will cause real-time call notifications to be suppressed.

### Signaling WS Subscribe

```json
{
    "action": "subscribe",
    "access_token": "<oauth_token>",
    "app_type": "app_security",
    "version": "1.0",
    "platform": "android"
}
```

Both endpoints respond with:

```json
{
    "status": "ok"
}
```

## Session State

Every signaling session tracks four identifiers:

| Field | Type | Description |
|-------|------|-------------|
| `session_id` | UUID string | Unique session identifier, assigned by the server in the offer ack |
| `tag_id` | Base64 string | Session tag, assigned by the server in the offer ack |
| `correlation_id` | Number/string | Client-generated identifier to correlate requests with acks |
| `device_id` | MAC address | The bridge device MAC (e.g., `00:03:50:xx:xx:xx`) |

These values must be included in every subsequent signaling message (answer, candidate, terminate) after the session is established.

## Two Call Modes

### Offer Mode (On-Demand Viewing)

The client initiates a call to view the intercom camera on demand. The client sends an SDP offer, and the device responds with an SDP answer.

```
Client (pybticino)           Netatmo Server           BTicino Device
      |                            |                        |
      |-- subscribe -------------->|                        |
      |<-- {status: "ok"} --------|                        |
      |                            |                        |
      |-- offer (SDP) ----------->|-- forward offer ------>|
      |<-- ack (session_id, -------|                        |
      |    tag_id)                 |                        |
      |                            |<-- answer (SDP) ------|
      |<-- answer (SDP) ----------|                        |
      |                            |                        |
      |-- candidate (ICE) ------->|-- forward candidate -->|
      |<-- candidate (ICE) -------|<-- candidate (ICE) ----|
      |                            |                        |
      |========= WebRTC media flows directly ===============|
      |                            |                        |
      |-- terminate -------------->|-- forward terminate -->|
```

### Answer Mode (Incoming Call)

The device initiates a call (doorbell ring). The call offer arrives via the **push WS**, but the answer is sent via the **signaling WS**.

```
Push WS                    Client (pybticino)         Signaling WS         Device
   |                             |                         |                  |
   |<-- BNC1-rtc (offer SDP) ---|<-- doorbell ring --------|<-- ring ---------|
   |                             |                         |                  |
   |                             |-- connect + subscribe ->|                  |
   |                             |<-- {status: "ok"} ------|                  |
   |                             |                         |                  |
   |                             |-- set_session_from_push |                  |
   |                             |   (session_id, tag_id,  |                  |
   |                             |    correlation_id,      |                  |
   |                             |    device_id)           |                  |
   |                             |                         |                  |
   |                             |-- answer (SDP) -------->|-- forward ------>|
   |                             |                         |                  |
   |                             |-- candidate (ICE) ----->|-- forward ------>|
   |                             |                         |                  |
   |                             |========= WebRTC media =================== |
```

Some bridges send the call offer only to the phones of the account, through Firebase Cloud Messaging: `BDIY`, `BNCX`, `BPAC`, and `BNC1` of hardware version 200. The push WS then brings only the status pushes, such as `BDIY-incoming_call`. `FcmClient` registers as one more phone and receives those offers, in the same shape:

```python
fcm = FcmClient(account, "My client", on_push, registration=load(), on_registered=save)
task = asyncio.create_task(fcm.run())
```

A `BNC1` of another hardware version sends the same offer on both, about 140 ms later through FCM, so compare the `session_id`.

The key difference is that in answer mode:

1. The session identifiers (`session_id`, `tag_id`, `correlation_id`, `device_id`) come from the push WS event's `extra_params`, not from an offer ack
2. The client calls `set_session_from_push()` to inject these values into the `SignalingClient` before sending the answer
3. The client sends `send_answer()` instead of `send_offer()`
4. The DTLS setup role in the browser's SDP must be changed from `actpass` to `active` (since the client is now the answerer, not the offerer)

## Signaling Message Types

### Offer

Sent by the client (offer mode) or received from the device (answer mode via push WS).

**Client sends offer (offer mode):**

```json
{
    "action": "rtc",
    "data": {
        "type": "offer",
        "session_description": {
            "type": "call",
            "sdp": "v=0\r\no=- 123456 2 IN IP4 127.0.0.1\r\n...",
            "module_id": "optional_external_unit_id"
        }
    },
    "device_id": "00:03:50:xx:xx:xx",
    "correlation_id": "12345"
}
```

The `module_id` field is optional and specifies which external unit to call when there are multiple units.

**Device sends offer (answer mode, via push WS):**

```json
{
    "type": "Websocket",
    "push_type": "BNC1-rtc",
    "category": "rtc",
    "voip_call": true,
    "expiry": 30,
    "extra_params": {
        "session_id": "xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx",
        "tag_id": "base64_encoded_tag",
        "correlation_id": 12345,
        "device_id": "00:03:50:xx:xx:xx",
        "home_id": "home_id_string",
        "data": {
            "type": "offer",
            "session_description": {
                "type": "call",
                "sdp": "v=0\r\no=- 123456 2 IN IP4 127.0.0.1\r\n...",
                "module_id": "calling_unit_id",
                "modules": ["module_id_1", "module_id_2"]
            }
        }
    }
}
```

### Offer Ack

The server responds to an offer with an acknowledgement containing the session identifiers.

```json
{
    "type": "ack",
    "session_id": "xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx",
    "tag_id": "base64_encoded_tag"
}
```

!!! warning "Ack handling"
    Only the offer ack contains `session_id` and `tag_id`. Subsequent acks (for ICE candidates, terminate, etc.) return `null` for both fields. The client **must not** overwrite the session state with null values, or the terminate message will fail with `data/tag_id must be string`.

    The same goes for completing a pending offer: the ack of a `subscribe` (sent
    again before each offer to refresh the token) has no `session_id` either. An
    offer completes on an ack that echoes its `correlation_id`, or on the first
    ack that carries a `session_id`; any other ack is left alone.

### Answer

Received from the device (offer mode) or sent by the client (answer mode).

**Device answer (received in offer mode):**

```json
{
    "session_id": "xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx",
    "data": {
        "type": "answer",
        "session_description": {
            "type": "call",
            "sdp": "v=0\r\no=- 789012 2 IN IP4 127.0.0.1\r\n..."
        }
    }
}
```

**Client answer (sent in answer mode):**

```json
{
    "action": "rtc",
    "data": {
        "type": "answer",
        "session_description": {
            "type": "call",
            "sdp": "v=0\r\n..."
        }
    },
    "session_id": "xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx",
    "tag_id": "base64_encoded_tag",
    "device_id": "00:03:50:xx:xx:xx",
    "correlation_id": "12345"
}
```

!!! important "Answer with what the device offered, and nothing else"
    A browser's own offer lists every format it knows. Sent as the answer to a
    ring, it made a BNC1 (firmware 2.03.11) send video that Chrome counted and
    could not use, with the sound working. `pybticino.sdp.answer_with_offered`
    leaves the formats and extensions of the device's offer (H264 as 96 and Opus
    as 111), and the same ring was seen. That offer names no H264
    `profile-level-id`, unlike the answer to a live view: it stands for `42e01f`.

!!! important "Wait for the answer's ack before trickling candidates"
    The device refuses a candidate that arrives before it has accepted the
    answer, with `code 13, Received ICE candidate before answer`.

    The cloud acks an answer under the **correlation id of the offer that
    opened the session**, whatever the answer itself carried: answering with a
    correlation id of our own came back acked under the offer's. So the ack is
    matched on the session's correlation id, and not on the answer's. Beware
    that the resubscribe ack sent right before an answer arrives first — in the
    field 3 ms earlier — and carries `correlation_id: 0` and no session id;
    taking it for the answer's ack releases the candidates too early.

### Player

Sent by the client to take an answered call off hold. The official app's answer
button sends it on the session it has just answered.

```json
{
    "action": "rtc",
    "data": {
        "type": "player",
        "value": "unmute"
    },
    "session_id": "xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx",
    "tag_id": "base64_encoded_tag",
    "device_id": "00:03:50:xx:xx:xx",
    "correlation_id": "12346"
}
```

!!! warning "Send exactly one, and not before the device has published the ring"
    The command toggles: a second `unmute` mutes the call again in both
    directions, while the device's RTCP receiver report still shows the client's
    audio arriving with no loss.

    The one ordering rule is that it must follow the device's own
    `incoming_call` status push on the **push** WS, which on an EasyKit/BDIY can
    trail the call offer by more than a second; earlier than that the device
    drops it silently and never reports `accepted_call`.

    Wait for your own media to flow as well, which is when the app's button
    becomes pressable; nothing on the signalling socket marks that moment. A
    BDIY took a call off hold on an `unmute` 85 ms after the answer's ack, but a
    BNC1 hw 200 acked one sent before the media flowed, kept ringing, and
    reported the call as missed.

    An `ok` ack does not prove the call was taken off hold. On a BNC1 an
    `unmute` sent 661 ms before the `incoming_call` push was acked `ok` and
    dropped all the same: no `accepted_call`, and the ring ended as
    `missed_call`. Only the device's `accepted_call` confirms it.

### ICE Candidate

Exchanged bidirectionally for trickle ICE.

**Send candidate:**

```json
{
    "action": "rtc",
    "data": {
        "type": "candidate",
        "ice_candidate": {
            "sdp_m_line_index": 0,
            "candidate": "candidate:1 1 udp 2122260223 192.168.1.100 54321 typ host ..."
        }
    },
    "session_id": "xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx",
    "tag_id": "base64_encoded_tag",
    "device_id": "00:03:50:xx:xx:xx",
    "correlation_id": "12345"
}
```

**Receive candidate:**

```json
{
    "session_id": "xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx",
    "data": {
        "type": "candidate",
        "ice_candidate": {
            "sdp_m_line_index": 0,
            "candidate": "candidate:1 1 udp 2122260223 10.0.0.50 12345 typ host ..."
        }
    }
}
```

### Terminate

Ends the session. Can be sent by either side.

**Send terminate:**

```json
{
    "action": "rtc",
    "data": {
        "type": "terminate"
    },
    "session_id": "xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx",
    "tag_id": "base64_encoded_tag",
    "device_id": "00:03:50:xx:xx:xx",
    "correlation_id": "12345"
}
```

A `terminate` ends only a call that somebody has taken. A BNC1 (firmware 2.03.11) acks one for a call that is still ringing, and rings on until its 25 seconds are over. It does the same when an answer comes right before the `terminate`. After answer, `unmute` and `accepted_call`, a `terminate` stops it at once. `refuse_call()` sends that sequence with no media behind the answer, and the same BNC1 stops ringing. A BNC1 hw 200 has ignored an `unmute` sent before the media (k-the-hidden-hero/bticino_intercom#147), so it may ring on.

**Receive terminate (normal):**

```json
{
    "session_id": "xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx",
    "data": {
        "type": "terminate"
    }
}
```

**Receive terminate (with error):**

```json
{
    "session_id": "xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx",
    "data": {
        "type": "terminate",
        "error": {
            "code": 1,
            "message": "Max number of peers reached"
        }
    }
}
```

**Ack of a terminate for a session that is gone:** harmless. The bridge keeps answering normally. The ack carries the correlation id of the terminate itself, unlike the ack of an answer, which carries the one of the call's offer. Measured on an EasyKit/BDIY.

```json
{
    "type": "ack",
    "correlation_id": "<of the terminate>",
    "status": "error",
    "error": {
        "code": 21,
        "message": "Nil session"
    }
}
```

### Rescind

Received when the call is answered by another device (e.g., the physical handset or another app instance).

```json
{
    "session_id": "xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx",
    "data": {
        "type": "rescind"
    }
}
```

## Session Lifecycle

### Offer Mode Lifecycle

```
1. DISCONNECTED
   └─ connect() → signaling WS
2. CONNECTED
   └─ subscribe (app_security)
3. SUBSCRIBED
   └─ send_offer(device_id, sdp)
4. OFFER_SENT
   └─ receive ack (session_id, tag_id stored)
5. ACK_RECEIVED
   └─ receive answer (SDP)
6. ANSWER_RECEIVED
   ├─ exchange ICE candidates
   └─ WebRTC media flowing
7. CONNECTED (media)
   └─ send_terminate() or receive terminate
8. TERMINATED
   └─ session_id cleared
```

### Answer Mode Lifecycle

```
1. Push WS receives BNC1-rtc offer
   └─ extract session_id, tag_id, correlation_id, device_id, SDP
2. connect() → signaling WS (if not already connected)
   └─ subscribe (app_security)
3. set_session_from_push(session_id, tag_id, correlation_id, device_id)
4. send_answer(answer_with_offered(sdp, offer)) → returns the answer's own ack
   ├─ exchange ICE candidates (only after that ack; see Answer)
   └─ WebRTC media flowing
5. CONNECTED (media)
   └─ send_player("unmute") → device reports accepted_call, opens its audio
6. send_terminate() or receive terminate
7. TERMINATED
```

## Sessions Left Open

The bridge keeps a peer slot for a session until the client terminates it, or until its own expiry. A client that stops without terminating (a crash, a restart) leaves the slot taken, and later offers can be refused with `Max number of peers reached`. The official app stores its last session, and terminates it on the next connection when it is younger than 30 s. On an EasyKit/BDIY, a terminate sent from a new connection after the process was killed was accepted while the session was still alive.

`SignalingClient` does the same for every session it has open, when the caller stores them:

```python
signaling = SignalingClient(auth, open_sessions=load(), on_sessions_changed=save)
```

A session counts as ours once the cloud has acked the offer or the answer. A call that only rang here, or whose answer was refused or never acked, is not stored: somebody may be talking on it elsewhere, and a terminate could cut them off. The first connection terminates what is younger than 300 s. That is longer than the app's 30 s, because Home Assistant alone takes about a minute to restart.

## Device Timeout

In offer mode, the device has an approximately **30-second timeout**. If the WebRTC connection is not fully established within this window, the device sends a terminate message. The official app uses a 20-second per-transition timeout in its internal state machine.

## Keepalive

There are **no application-level keepalive messages** during active WebRTC sessions. The official app does not send ping/pong or any heartbeat during calls. TCP keepalive handles the WebSocket connection: `SignalingClient` and `WebsocketClient` both turn it on, and a dead connection closes after about two minutes.

For the push WS connection (which is long-lived), a fresh token goes on a new connection: `WebsocketClient.resubscribe()` adds a subscription to the existing one, and every push then arrives once more. See [Keeping the Connection Alive](websocket-events.md#keeping-the-connection-alive).

## TURN/STUN Servers

ICE server credentials for NAT traversal come from a host of their own:

```
POST https://app-turn.netatmo.net/api/getcredentials
Authorization: Bearer <access_token>
Content-Type: application/json; charset=utf-8

{"client_type": "user"}
```

The response contains ICE server configurations:

```json
{
    "body": {
        "iceServers": [
            {
                "urls": ["turn:turn.netatmo.net:443?transport=tcp"],
                "username": "temporary_username",
                "credential": "temporary_password",
                "credentialType": "password"
            },
            {
                "urls": ["stun:stun.netatmo.net:3478"]
            }
        ]
    }
}
```

## pybticino API Reference

### SignalingClient

#### Constructor

```python
from pybticino import AuthHandler, SignalingClient

signaling = SignalingClient(
    auth_handler=auth,
    on_answer=async_callback,     # (session_id: str, sdp: str) -> None
    on_candidate=async_callback,  # (session_id: str, ice_candidate: dict) -> None
    on_event=async_callback,      # (session_id: str, event_type: str, data: dict) -> None
    open_sessions=stored,         # what on_sessions_changed was last called with
    on_sessions_changed=callback, # (sessions: list[dict]) -> None, not async
)
```

All arguments but the first are optional. The last two are for [sessions left open](#sessions-left-open); the other callbacks are async (`async def`). `on_event` receives the `terminate` and `rescind` events.

The client reads the next message only after a callback returns. A method that waits for an ack (`resubscribe`, `ensure_ready`, `send_offer`, and `send_answer` or `send_player` with `wait_for_ack=True`) therefore raises inside a callback: start a task for it.

One client carries every session of the account. To keep them apart, give each one its own `SessionHandler(on_answer, on_candidate, on_event)`, as the `handler` of `send_offer()` or `send_answer()`. The callbacks above get the messages of the sessions that have none.

#### Methods

| Method | Description |
|--------|-------------|
| `connect()` | Connect and subscribe to the signaling WS |
| `disconnect()` | Disconnect and clean up session state |
| `send_offer(device_id, sdp, module_id=None, handler=None)` | Send an SDP offer (offer mode). Returns `session_id`, raises when the cloud refuses the offer |
| `send_answer(sdp, session_id=None, wait_for_ack=True, timeout=10, handler=None)` | Send an SDP answer (answer mode) and return its ack. Requires prior `set_session_from_push()` |
| `refuse_call(session_id, offer_sdp)` | Make a device that rings stop: answer, `unmute`, `terminate` |
| `send_player(value, session_id=None)` | Send a `player` command, e.g. `unmute` to take an answered call off hold |
| `send_candidate(candidate, sdp_m_line_index, session_id=None)` | Send an ICE candidate |
| `send_terminate(session_id=None)` | Terminate a session; the others stay open |
| `set_session_from_push(session_id, tag_id, correlation_id, device_id)` | Set session state from a push WS event for answer mode |
| `mark_session_ended(session_id)` | Let the client forget an incoming call that ended with a push |
| `resubscribe()` | Send the current OAuth token on the existing connection, renewing it if the cloud refuses it. A connection that does not answer is dropped |
| `ensure_connected()` | Ensure the signaling WS is connected, reconnecting if needed |
| `ensure_ready()` | Also check that the other side answers and takes the token. For a message whose loss matters, such as the terminate that rejects a call |

The client keeps `tag_id`, `correlation_id` and `device_id` per session, so a
caller holding several sessions (one per camera, for instance) can address one
by passing its `session_id`. Without it, the methods use the most recent session.

#### Properties

| Property | Type | Description |
|----------|------|-------------|
| `is_connected` | `bool` | `True` if the signaling WS is connected and subscribed |
| `session_id` | `str \| None` | The current signaling session ID, or `None` if no session is active |

### AsyncAccount (TURN servers)

```python
turn_servers = await account.async_get_turn_servers()
# Returns a list of ICE server dicts:
# [{"urls": ["turn:turn.netatmo.net:443?transport=tcp"],
#   "username": "...", "credential": "...", "credentialType": "password"},
#  {"urls": ["stun:stun.netatmo.net:3478"]}]
```

### Exceptions

All signaling methods can raise:

| Exception | When |
|-----------|------|
| `AuthError` | The cloud rejected the username and password |
| `ApiError` | No access token could be obtained |
| `PyBticinoException` | Connection failed or closed, subscription or offer refused, no ack in time, invalid session state |
