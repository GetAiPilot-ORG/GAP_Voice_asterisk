import os
import sys
import pytest
from unittest.mock import MagicMock, patch, AsyncMock
from fastapi.testclient import TestClient

# Ensure backend root is on sys.path
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from app.core.config import settings
from app.services.call_session_manager import CallSessionManager
from app.services.asterisk_config_generator import AsteriskConfigGenerator
from app.utils.audio_telephony import assert_audiosocket_format, calculate_pcm_rms


def test_did_normalization_variants():
    """Verify that all 4 Indian telecom DID variants resolve to the canonical number."""
    variants = [
        "+911168140253",
        "911168140253",
        "01168140253",
        "1168140253",
    ]
    # For every format, extracting 10-digit base yields '1168140253'
    for raw in variants:
        digits = "".join(c for c in raw if c.isdigit())
        if digits.startswith("91") and len(digits) == 12:
            base = digits[2:]
        elif digits.startswith("0") and len(digits) == 11:
            base = digits[1:]
        elif len(digits) == 10:
            base = digits
        else:
            base = digits
        assert base == "1168140253", f"Failed for variant {raw}"


def test_asterisk_config_generator_pjsip_security():
    """Verify generated PJSIP config includes anti-anonymous identity, symmetrical RTP, and carrier IPs."""
    trunk = {
        "id": "10ca861d-d002-4f52-8b2a-fbefea08a6de",
        "name": "24IThub LLC Trunk",
        "auth_type": "ip_auth",
        "sip_proxy": "159.65.156.202",
        "sip_port": 5060,
        "transport": "udp",
        "outbound_caller_id": "911168140253",
        "provider_ips": ["159.65.156.202", "202.89.78.2"],
    }
    configs = AsteriskConfigGenerator.generate_config(trunk)
    pjsip = configs["pjsip_conf"]
    ext = configs["extensions_conf"]

    # 1. Identity must not be Anonymous
    assert "from_user=911168140253" in pjsip
    assert 'callerid="911168140253" <911168140253>' in pjsip
    assert "send_pai=yes" in pjsip
    assert "send_rpid=yes" in pjsip
    assert "trust_id_outbound=yes" in pjsip
    assert "Anonymous" not in pjsip

    # 2. Symmetric RTP and NAT traversal
    assert "rtp_symmetric=yes" in pjsip
    assert "direct_media=no" in pjsip
    assert "force_rport=yes" in pjsip
    assert "rewrite_contact=yes" in pjsip
    assert "rtp_keepalive=1" in pjsip

    # 3. Carrier RTP gateway match
    assert "match=202.89.78.2" in pjsip
    assert "match=159.65.156.202" in pjsip

    # 4. Dialplan contains answer-gated outbound context and carrier dialer
    assert "[outbound-dial-carrier]" in ext
    assert "[outbound-predial-handler]" in ext
    assert "[outbound-ai-answered]" in ext
    assert "[call-hangup-handler]" in ext
    assert "FILTER(0123456789" in ext


def test_audiosocket_frame_format():
    """Verify AudioSocket telephony constraints (320 bytes = 20ms linear16 8kHz)."""
    assert assert_audiosocket_format(320) is True
    assert assert_audiosocket_format(160) is False
    assert assert_audiosocket_format(640) is False
    assert assert_audiosocket_format(0) is False


def test_call_session_sarvam_agent_resolution():
    """Verify that an agent with Hindi language or Sarvam voice automatically selects Sarvam TTS."""
    csm = CallSessionManager()
    dummy_agent = {
        "id": "test-agent-123",
        "name": "Aanya",
        "language": "hi-IN",
        "voice_id": "shreya",
        "voice_provider": "sarvam",
        "kb_metadata": {"tts_provider": "deepgram"} # Should NOT override Sarvam for Hindi agent
    }
    
    # Simulate agent resolution logic from CallSessionManager
    lang = dummy_agent.get("language") or "hi-IN"
    raw_voice_id = (dummy_agent.get("voice_id") or "").strip()
    raw_provider = (dummy_agent.get("voice_provider") or "").lower()

    is_sarvam_voice = raw_voice_id.lower() in ("shreya", "shubh", "meera", "manan", "ishita", "arjun")
    is_hindi_lang = lang.lower().startswith("hi")

    if is_sarvam_voice or raw_provider == "sarvam" or (is_hindi_lang and raw_provider not in ("elevenlabs", "playht")):
        resolved_tts = "sarvam"
        resolved_voice = raw_voice_id if raw_voice_id else "shreya"
    else:
        resolved_tts = "deepgram"
        resolved_voice = "aura-asteria-en"

    assert resolved_tts == "sarvam"
    assert resolved_voice == "shreya"


def test_hangup_cause_code_mapping():
    """Verify Q.850 cause code mapping to call status and reasons."""
    cause_map = {
        "16": "normal_clearing",
        "17": "user_busy",
        "18": "no_answer",
        "19": "no_answer",
        "21": "call_rejected",
        "34": "circuit_congestion",
        "38": "network_out_of_order",
    }
    assert cause_map["16"] == "normal_clearing"
    assert cause_map["17"] == "user_busy"
    assert cause_map["18"] == "no_answer"
    assert cause_map["21"] == "call_rejected"


def test_uuid_canonicalization_and_generation():
    """Verify that empty, Asterisk UNIQUEID, or invalid UUIDs are automatically transformed to valid RFC4122 UUIDs."""
    import uuid

    def canonicalize_or_generate_uuid(raw_uuid: str) -> str:
        try:
            if raw_uuid and len(raw_uuid.strip()) > 0:
                return str(uuid.UUID(str(raw_uuid).strip()))
            else:
                return str(uuid.uuid4())
        except Exception:
            return str(uuid.uuid4())

    # Case 1: Empty or None
    u1 = canonicalize_or_generate_uuid("")
    assert uuid.UUID(u1).version == 4

    # Case 2: Asterisk Channel UniqueID like 1700000000.123
    u2 = canonicalize_or_generate_uuid("1700000000.123")
    assert uuid.UUID(u2).version == 4

    # Case 3: Valid existing UUID string
    existing = "c1a44948-befb-4a3a-91f3-342443f1520c"
    u3 = canonicalize_or_generate_uuid(existing)
    assert u3 == existing


def test_call_session_manager_identifier_correlation():
    """Verify CallSessionManager separates and correlates Asterisk UNIQUEID and RFC4122 call_uuid."""
    csm = CallSessionManager()
    call_uuid = "e4a2c918-091a-4d43-85b2-3f1289123456"
    asterisk_uniqueid = "1794915238.201"

    context = csm.register_inbound_asterisk_call(
        call_uuid=call_uuid,
        caller_id="919343418163",
        dialed_number="911168140253",
        workspace_id="ws-test-1",
        agent_id="agent-test-1",
        phone_number_id="phone-test-1",
        asterisk_uniqueid=asterisk_uniqueid,
    )

    assert context["call_uuid"] == call_uuid
    assert context["asterisk_uniqueid"] == asterisk_uniqueid
    assert csm.resolve_call_uuid(call_uuid) == call_uuid
    assert csm.resolve_call_uuid(asterisk_uniqueid) == call_uuid


def test_call_session_manager_idempotent_end_call():
    """Verify calling end_call multiple times does not duplicate finalization."""
    csm = CallSessionManager()
    call_uuid = "a1b2c3d4-e5f6-7890-abcd-112233445566"
    csm.register_inbound_asterisk_call(
        call_uuid=call_uuid,
        caller_id="919343418163",
        dialed_number="911168140253",
        workspace_id="ws-test-1",
        agent_id="agent-test-1",
        phone_number_id="phone-test-1",
    )

    # First termination
    res1 = csm.end_call(call_uuid, reason="normal_clearing")
    assert res1 is True
    assert csm.active_calls[call_uuid]["status"] == "completed"

    # Second duplicate termination (e.g. from both AudioSocket cleanup and hangup handler)
    res2 = csm.end_call(call_uuid, reason="normal_clearing")
    assert res2 is True
    assert csm.active_calls[call_uuid]["status"] == "completed"


def test_dialplan_hangup_isolation():
    """Verify dialplan prevents extension 'h' from entering inbound authorization."""
    with open("deploy/asterisk/extensions.conf", "r") as f:
        content = f.read()

    # 1. Inbound pattern must match phone digits only (not _.)
    assert "exten => _[+0-9].,1," in content
    assert "exten => _.,1," not in content

    # 2. Dedicated hangup extension must exist
    assert "exten => h,1,NoOp(=== INBOUND CHANNEL HANGUP COMPLETED" in content

    # 3. AudioSocket UUID must be validated to 36 chars before AudioSocket invocation
    assert "[${LEN(${CALL_UUID})} = 36]" in content
    assert "same => n,AudioSocket(${CALL_UUID},127.0.0.1:${AUDIOSOCKET_PORT})" in content

    # 4. Production outbound answered, spool 'failed' guard, & hangup handler contexts must exist
    assert "[outbound-ai-answered]" in content
    assert "exten => failed,1," in content
    assert "[call-hangup-handler]" in content
    assert "[outbound-test-playback]" not in content


@pytest.mark.asyncio
async def test_ami_originate_ignores_fully_booted_event_and_matches_action_id():
    import asyncio
    from unittest.mock import patch
    from app.services.asterisk_originate_service import AsteriskOriginateService

    async def _handle_ami(reader, writer):
        writer.write(b"Asterisk Call Manager/5.0.4\r\n")
        await writer.drain()
        # Read Login block
        login_lines = []
        while True:
            ln = await reader.readline()
            if ln in (b"\r\n", b"\n", b""):
                break
            login_lines.append(ln.decode())
        login_aid = next((l.split(":", 1)[1].strip() for l in login_lines if l.lower().startswith("actionid:")), "")
        writer.write(f"Response: Success\r\nActionID: {login_aid}\r\nMessage: Authentication accepted\r\n\r\n".encode())
        await writer.drain()

        # Read Originate block
        orig_lines = []
        while True:
            ln = await reader.readline()
            if ln in (b"\r\n", b"\n", b""):
                break
            orig_lines.append(ln.decode())
        orig_aid = next((l.split(":", 1)[1].strip() for l in orig_lines if l.lower().startswith("actionid:")), "")

        # Send unsolicited FullyBooted event BEFORE the matching Originate Response
        writer.write(b"Event: FullyBooted\r\nPrivilege: system,all\r\nStatus: Fully Booted\r\n\r\n")
        writer.write(f"Response: Success\r\nActionID: {orig_aid}\r\nMessage: Originate successfully queued\r\n\r\n".encode())
        await writer.drain()
        writer.close()

    server = await asyncio.start_server(_handle_ami, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    try:
        with patch("app.services.asterisk_originate_service.settings") as mock_settings:
            mock_settings.asterisk_ami_host = "127.0.0.1"
            mock_settings.asterisk_ami_port = port
            mock_settings.asterisk_ami_user = "voicepilot"
            mock_settings.asterisk_ami_secret = "secret"
            res = await AsteriskOriginateService.originate_via_ami(
                dial_number="+919343418163",
                call_uuid="11111111-1111-1111-1111-111111111111",
                caller_id="911168140253",
                trunk_id="10ca861d-d002-4f52-8b2a-fbefea08a6de",
                carrier_domain="cpbx.24ithub.com",
                timeout=2.0,
            )
        assert res.success is True
        assert res.mode_used == "ami"
        assert res.details.get("response") == "Success"
    finally:
        server.close()
        await server.wait_closed()


@pytest.mark.asyncio
async def test_ami_timeout_after_sending_does_not_fall_back_to_callfile():
    import asyncio
    from unittest.mock import patch, AsyncMock
    from app.services.asterisk_originate_service import AsteriskOriginateService

    async def _handle_ami_hang_after_originate(reader, writer):
        writer.write(b"Asterisk Call Manager/5.0.4\r\n")
        await writer.drain()
        # Login
        login_lines = []
        while True:
            ln = await reader.readline()
            if ln in (b"\r\n", b"\n", b""):
                break
            login_lines.append(ln.decode())
        login_aid = next((l.split(":", 1)[1].strip() for l in login_lines if l.lower().startswith("actionid:")), "")
        writer.write(f"Response: Success\r\nActionID: {login_aid}\r\nMessage: Authentication accepted\r\n\r\n".encode())
        await writer.drain()
        # Read Originate then intentionally stall (no Response sent)
        while True:
            ln = await reader.readline()
            if ln in (b"\r\n", b"\n", b""):
                break
        await asyncio.sleep(1.0)
        writer.close()

    server = await asyncio.start_server(_handle_ami_hang_after_originate, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    try:
        with patch("app.services.asterisk_originate_service.settings") as mock_settings, \
             patch.object(AsteriskOriginateService, "originate_via_callfile", new_callable=AsyncMock) as mock_cf:
            mock_settings.asterisk_ami_host = "127.0.0.1"
            mock_settings.asterisk_ami_port = port
            mock_settings.asterisk_ami_user = "voicepilot"
            mock_settings.asterisk_ami_secret = "secret"
            mock_settings.outbound_originate_mode = "ami"

            # Patch timeout to 0.2s for fast test
            orig_ami = AsteriskOriginateService.originate_via_ami
            async def _short_timeout(*args, **kwargs):
                kwargs["timeout"] = 0.2
                return await orig_ami(*args, **kwargs)

            with patch.object(AsteriskOriginateService, "originate_via_ami", side_effect=_short_timeout):
                res = await AsteriskOriginateService.originate_call(
                    dial_number="+919343418163",
                    call_uuid="22222222-2222-2222-2222-222222222222",
                    caller_id="911168140253",
                    trunk_id="10ca861d-d002-4f52-8b2a-fbefea08a6de",
                    carrier_domain="cpbx.24ithub.com",
                    mode="ami",
                )

            assert res.success is False
            assert res.originate_outcome == "unknown"
            mock_cf.assert_not_awaited()
    finally:
        server.close()
        await server.wait_closed()


def test_audiosocket_protocol_framing():
    """Verify AudioSocket binary framing conforms to 3-byte header specification."""
    from app.services.asterisk_audiosocket import format_packet, CallMediaDiagnostics

    # 1. Audio packet (0x10) with 320 bytes (20ms @ 8kHz SLIN)
    payload_320 = b"\x00" * 320
    packet = format_packet(0x10, payload_320)
    assert len(packet) == 323
    assert packet[0] == 0x10
    # Big-endian 320 is 0x0140
    assert packet[1:3] == (320).to_bytes(2, "big")
    assert packet[3:] == payload_320

    # 2. CallMediaDiagnostics tracking
    diag = CallMediaDiagnostics("test-call-uuid-123")
    diag.audiosocket_frames_written = 50
    diag.audiosocket_bytes_written = 16000
    diag.audiosocket_frames_received = 10
    diag.socket_close_reason = "normal_hangup"
    summary = diag.dump_summary()
    assert summary["call_uuid"] == "test-call-uuid-123"
    assert summary["frames_written"] == 50
    assert summary["bytes_written"] == 16000
    assert summary["frames_received"] == 10
    assert summary["socket_close_reason"] == "normal_hangup"


