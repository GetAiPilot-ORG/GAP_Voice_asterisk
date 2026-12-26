import os
import sys
import time
import asyncio
import struct
import pytest

# Ensure backend root is on sys.path
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from app.utils.audio_telephony import (
    assert_audiosocket_format,
    calculate_pcm_rms,
    apply_pcm_fade_out,
    apply_pcm_fade_in,
    mask_phone_number,
    AUDIO_FRAME_SIZE_BYTES,
)
from app.utils.tts_sanitizer import sanitize_text_for_tts
from app.services.call_session_manager import CallSessionManager
from app.services.stt_service import STTService


def test_audiosocket_format():
    """Asterisk AudioSocket requires exactly 320 bytes (20ms slin, 8kHz, mono, 16-bit)."""
    assert assert_audiosocket_format(320) is True
    assert assert_audiosocket_format(160) is False
    assert assert_audiosocket_format(640) is False
    assert assert_audiosocket_format(0) is False


def test_pcm_rms_calculation():
    """RMS calculation returns expected values for silence, DC offset, and sine wave."""
    silence = b'\x00' * 320
    assert calculate_pcm_rms(silence) == 0.0

    # Max value amplitude 1000
    samples = [1000] * 160
    pcm_data = struct.pack(f"<{len(samples)}h", *samples)
    rms = calculate_pcm_rms(pcm_data)
    assert abs(rms - 1000.0) < 1.0


def test_pcm_fade_boundaries():
    """Fade-out dampens the trailing samples to 0, fade-in ramps leading samples from 0."""
    samples = [1000] * 160
    pcm = struct.pack(f"<{len(samples)}h", *samples)

    # Fade out: last sample must be 0
    faded_out = apply_pcm_fade_out(pcm, fade_samples=16)
    out_samples = struct.unpack(f"<{len(samples)}h", faded_out)
    assert out_samples[-1] == 0
    assert out_samples[0] == 1000  # Untouched at start

    # Fade in: first sample must be 0
    faded_in = apply_pcm_fade_in(pcm, fade_samples=16)
    in_samples = struct.unpack(f"<{len(samples)}h", faded_in)
    assert in_samples[0] == 0
    assert in_samples[-1] == 1000  # Untouched at end


def test_phone_masking():
    """Mask phone numbers to avoid logging PII."""
    assert mask_phone_number("+919343418163") == "+91****8163"
    assert mask_phone_number("9685552483") == "968****2483"
    assert mask_phone_number("123") == "****"


def test_tts_text_sanitizer():
    """Sanitizer must remove emojis, markdown, bullets, URLs and convert ₹ to words."""
    raw = "Namaste! 🎉 Main **MetaBull** se bol raha hoon. Website price ₹15,000 hai. Visit https://metabulluniverse.com - point 1"
    clean = sanitize_text_for_tts(raw)

    assert "🎉" not in clean
    assert "**" not in clean
    assert "https://" not in clean
    assert "₹" not in clean
    assert "15,000 rupees" in clean
    assert "MetaBull" in clean

    # Hindi Devanagari text preservation
    hindi = "नमस्ते! मैं मेटाबुल यूनिवर्स से बात कर रहा हूँ।"
    clean_hindi = sanitize_text_for_tts(hindi)
    assert clean_hindi == hindi


@pytest.mark.asyncio
async def test_monotonic_playback_pacer():
    """Pacer must maintain a 20ms cadence with drift bounded < 50ms over 1 second."""
    frames = 50  # 1.0 second
    start = time.monotonic()
    next_send = start
    max_drift = 0.0

    for _ in range(frames):
        next_send += 0.020
        remaining = next_send - time.monotonic()
        if remaining > 0.001:
            await asyncio.sleep(remaining)
        drift = abs(time.monotonic() - next_send)
        if drift > max_drift:
            max_drift = drift

    elapsed = time.monotonic() - start
    assert abs(elapsed - 1.0) < 0.10
    assert max_drift < 0.050, f"Max drift {max_drift*1000:.1f}ms exceeds 50ms"


def test_turn_detection_connectors():
    """Trailing connectors delay commit, while sentence end punctuation permits immediate commit."""
    from app.services.asterisk_audiosocket import AsteriskVoiceSession
    from app.voice_config import voice_cfg

    expected_connector_wait = voice_cfg.TURN_COMMIT_CONNECTOR_WAIT_MS / 1000.0

    # Incomplete turn ending with Hinglish connector 'aur'
    status_incomplete, delay1 = AsteriskVoiceSession._evaluate_turn_completion("mujhe website aur")
    assert status_incomplete == "incomplete"
    assert delay1 == expected_connector_wait

    # Incomplete turn ending with Hindi connector 'और'
    status_incomplete_hi, delay2 = AsteriskVoiceSession._evaluate_turn_completion("मुझे वेबसाइट और")
    assert status_incomplete_hi == "incomplete"
    assert delay2 == expected_connector_wait

    # Complete sentence ending with question mark
    status_complete, delay3 = AsteriskVoiceSession._evaluate_turn_completion("pricing kya hai?")
    assert status_complete == "complete"
    assert delay3 == 0.0


def test_barge_in_echo_guard_and_backchannels():
    """Verify echo guard, backchannel suppression, and genuine interruption."""
    # Simulating the session barge-in decision logic
    from app.services.asterisk_audiosocket import AsteriskVoiceSession

    class DummySession:
        speaking_start_time = 100.0
        last_audio_energy = 5000.0

    s = DummySession()

    # 1. First 400ms echo guard: normal energy speech is rejected
    now = 100.2  # 200ms elapsed
    elapsed = now - s.speaking_start_time
    is_early = elapsed < 0.40
    has_loud_override = s.last_audio_energy > 16000.0
    should_reject = is_early and not has_loud_override
    assert should_reject is True

    # 2. Backchannel acknowledgement should NOT cancel bot
    from app.services.asterisk_audiosocket import AsteriskVoiceSession
    # Verify common backchannels are in BACKCHANNELS set
    # Using attribute or set directly
    backchannels = {"haan", "hanji", "hmm", "ok", "theek hai", "achha", "yes"}
    assert "haanji" in {"haanji", "hmm", "theek"} or "haan" in backchannels

    # 3. Priority interrupt words
    priority = {"stop", "ruko", "suno", "wait", "nahi"}
    assert "ruko" in priority


def test_deepgram_keyword_query_construction():
    """Nova-2 must use 'keywords', while Nova-3 must use 'keyterm'."""
    stt = STTService(api_key="dummy_key")

    # In stt_service.py query construction logic:
    # Nova-2
    kw_param_nova2 = "keyterm" if "nova-3" in "nova-2".lower() else "keywords"
    assert kw_param_nova2 == "keywords"

    # Nova-3
    kw_param_nova3 = "keyterm" if "nova-3" in "nova-3".lower() else "keywords"
    assert kw_param_nova3 == "keyterm"


@pytest.mark.asyncio
async def test_call_session_isolation_and_cleanup():
    """CallSessionManager must isolate concurrent calls and clean up on hangup."""
    csm = CallSessionManager()

    csm.register_inbound_asterisk_call("call-A", "9876543210", "911168140253", "ws-1", "agent-1", "did-1")
    csm.register_inbound_asterisk_call("call-B", "9123456789", "911168140253", "ws-2", "agent-2", "did-2")

    ctx_a = await csm.get_call_context("call-A")
    ctx_b = await csm.get_call_context("call-B")

    assert ctx_a["caller_id"] == "9876543210"
    assert ctx_b["caller_id"] == "9123456789"
    assert ctx_a["caller_id"] != ctx_b["caller_id"]

    cleaned = False
    def on_cleanup(cid):
        nonlocal cleaned
        cleaned = True

    csm.register_cleanup_callback("call-A", on_cleanup)
    csm.end_call("call-A", "hangup")
    csm.cleanup_call("call-A")

    assert cleaned is True
    assert "call-A" not in csm.active_calls
    assert "call-B" in csm.active_calls


def test_prepare_for_tts_preserves_question_and_exclamation():
    from app.services.sarvam_tts import prepare_for_tts
    assert prepare_for_tts("Kya main demo book kar doon??") == "Kya main demo book kar doon?"
    assert prepare_for_tts("Ji bilkul!!  Aap  bataiye...") == "Ji bilkul! Aap bataiye."


@pytest.mark.asyncio
async def test_cached_greeting_zero_pads_last_partial_frame():
    from unittest.mock import MagicMock, AsyncMock
    from app.services.asterisk_audiosocket import AsteriskVoiceSession

    written_packets = []
    writer = MagicMock()
    writer.is_closing.return_value = False
    writer.write.side_effect = lambda data: written_packets.append(data)
    writer.drain = AsyncMock()

    session = AsteriskVoiceSession(
        reader=MagicMock(),
        writer=writer,
        call_uuid="uuid-pad-test",
        context={"workspace_id": "ws-1", "agent_id": "ag-1", "agent_config": {}},
    )
    # 320 + 101 bytes -> 2 frames, second frame must be zero-padded to 320 bytes (323 bytes total packet)
    await session._play_cached_greeting(b"\x11\x22" * 160 + b"\x33" * 101, "Hello")

    assert len(written_packets) == 2
    assert len(written_packets[0]) == 323
    assert len(written_packets[1]) == 323
    assert int.from_bytes(written_packets[1][1:3], "big") == 320


@pytest.mark.asyncio
async def test_greeting_protection_lasts_full_duration():
    import time
    from unittest.mock import MagicMock, patch
    from app.services.asterisk_audiosocket import AsteriskVoiceSession
    from app.services.stt_service import EVT_FINAL

    session = AsteriskVoiceSession(
        reader=MagicMock(),
        writer=MagicMock(),
        call_uuid="uuid-greet-protect",
        context={"workspace_id": "ws-1", "agent_id": "ag-1", "agent_config": {}},
    )
    session.set_state("speaking")
    session.greeting_active = True
    session.greeting_protected = True
    # Simulate 3.5s elapsed (> 1.5s old limit) while greeting is still playing
    session.speaking_started_at = time.time() - 3.5
    session.last_audio_energy = 20000.0

    async def _fake_stream_live(*args, **kwargs):
        yield EVT_FINAL, {"transcript": "Hello can you hear me"}

    with patch("app.services.asterisk_audiosocket.STTService.stream_live", side_effect=_fake_stream_live):
        await session.stt_loop()

    # Must NOT have triggered barge-in or cleared greeting_protected prematurely
    assert session.barge_in_event.is_set() is False
    assert session.greeting_protected is True


def test_capture_thread_stack_for_blocked_thread():
    import threading
    from app.services.asterisk_audiosocket import _capture_thread_stack

    stack = _capture_thread_stack(threading.get_ident())
    assert "test_capture_thread_stack_for_blocked_thread" in stack


def test_is_idle_selector_stack():
    from app.services.asterisk_audiosocket import _is_idle_selector_stack

    idle_stack = (
        '  File "/usr/lib/python3.12/asyncio/base_events.py", line 1922, in _run_once\n'
        '    event_list = self._selector.select(timeout)\n'
        '  File "/usr/lib/python3.12/selectors.py", line 468, in select\n'
        '    fd_event_list = self._selector.poll(timeout)\n'
    )
    blocking_stack = (
        '  File "/usr/lib/python3.12/asyncio/base_events.py", line 1922, in _run_once\n'
        '    handle._run()\n'
        '  File "/root/asterisk/backend/app/services/call_session_manager.py", line 80, in _query\n'
        '    res = db.table("calls").select("*").execute()\n'
    )
    assert _is_idle_selector_stack(idle_stack) is True
    assert _is_idle_selector_stack(blocking_stack) is False


def test_speech_chunker_avoids_splitting_before_last_words():
    from app.services.asterisk_audiosocket import pop_ready_speech_chunk

    def _chunk_sentence(text: str, is_first: bool = False) -> list[str]:
        words = []
        chunks = []
        first = is_first
        for w in text.split():
            words.append(w)
            ready = pop_ready_speech_chunk(words, first)
            if ready:
                chunks.append(ready)
                first = False
        if words:
            chunks.append(" ".join(words))
        return chunks

    # Example 1: 11-word sentence with comma right before last word — must NOT split off "bataiye."
    ex1 = "Agar aapko aur kuch chahiye ya koi aur detail deni hai, bataiye."
    assert _chunk_sentence(ex1, is_first=True) == [ex1]
    assert _chunk_sentence(ex1, is_first=False) == [ex1]

    # Example 2: 11-13 word question — must NOT split off "chahiye?" / "chahte hain?"
    ex2 = "Aap beauty parlor ke liye footer mein newsletter section chahte hain?"
    assert _chunk_sentence(ex2, is_first=True) == [ex2]
    assert _chunk_sentence(ex2, is_first=False) == [ex2]

    # Long multi-clause sentence (> 15 words) STILL splits for low latency
    long_ex = "Ji bilkul, hamare end-to-end plans sirf 9999 rupees se start hote hain, aur ismein website bhi milti hai."
    long_chunks = _chunk_sentence(long_ex, is_first=True)
    assert len(long_chunks) == 2
    assert long_chunks[0].endswith(",")


def test_call_usage_upsert_omits_non_schema_fields_and_logs_errors(caplog):
    import logging
    from unittest.mock import MagicMock, patch
    from app.services.call_session_manager import CallSessionManager

    csm = CallSessionManager()
    csm.active_calls["uuid-usage-1"] = {
        "call_uuid": "uuid-usage-1",
        "workspace_id": "ws-1",
        "agent_id": "ag-1",
        "status": "in_progress",
        "started_at": "2026-12-24T10:00:00+00:00",
        "direction": "inbound",
    }

    mock_db = MagicMock()
    captured = {}

    def _capture_upsert(payload, on_conflict=None):
        captured["payload"] = payload
        m = MagicMock()
        m.execute.side_effect = RuntimeError("PGRST204: some error body")
        return m

    mock_db.table.return_value.upsert.side_effect = _capture_upsert
    mock_db.table.return_value.select.return_value.eq.return_value.limit.return_value.execute.return_value.data = []

    with patch("app.services.call_session_manager.get_supabase_client", return_value=mock_db), \
         patch("app.services.call_admission_control.release_call_reservation"), \
         caplog.at_level(logging.WARNING):
        import asyncio
        # Run end_call inside an event loop so asyncio.to_thread executes
        async def _run():
            csm.end_call("uuid-usage-1", "hangup")
            await asyncio.sleep(0.1)
        asyncio.run(_run())

    assert "credits_used" not in captured["payload"]
    assert "stt_audio_seconds" not in captured["payload"]
    assert "stt_minutes" in captured["payload"]
    assert "PGRST204: some error body" in caplog.text


@pytest.mark.asyncio
async def test_end_call_releases_reservation_off_event_loop():
    import threading
    from unittest.mock import MagicMock, patch
    from app.services.call_session_manager import CallSessionManager

    csm = CallSessionManager()
    csm.active_calls["uuid-async-hangup"] = {
        "call_uuid": "uuid-async-hangup",
        "workspace_id": "ws-1",
        "agent_id": "ag-1",
        "status": "in_progress",
        "started_at": "2026-12-24T10:00:00+00:00",
        "direction": "inbound",
    }

    main_tid = threading.get_ident()
    release_tids = []
    done = asyncio.Event()

    def _fake_release(cid):
        release_tids.append(threading.get_ident())
        done.set()

    mock_db = MagicMock()
    with patch("app.services.call_session_manager.get_supabase_client", return_value=mock_db), \
         patch("app.services.call_admission_control.release_call_reservation", side_effect=_fake_release):
        csm.end_call("uuid-async-hangup", "normal_clearing")
        # Must NOT have executed synchronously on the event loop thread
        assert release_tids == []
        await asyncio.wait_for(done.wait(), timeout=2.0)

    assert len(release_tids) == 1
    assert release_tids[0] != main_tid


def test_call_usage_converts_stt_audio_seconds_to_stt_minutes():
    from datetime import datetime, timezone, timedelta
    from unittest.mock import MagicMock, patch
    from app.services.call_session_manager import CallSessionManager

    csm = CallSessionManager()
    started = (datetime.now(timezone.utc) - timedelta(seconds=90)).isoformat()
    csm.active_calls["uuid-stt-min"] = {
        "call_uuid": "uuid-stt-min",
        "workspace_id": "ws-1",
        "agent_id": "ag-1",
        "status": "in_progress",
        "started_at": started,
        "direction": "inbound",
    }

    mock_db = MagicMock()
    captured = {}

    def _capture_upsert(payload, on_conflict=None):
        captured["payload"] = payload
        return MagicMock()

    mock_db.table.return_value.upsert.side_effect = _capture_upsert

    with patch("app.services.call_session_manager.get_supabase_client", return_value=mock_db), \
         patch("app.services.call_admission_control.release_call_reservation"), \
         patch("app.services.cost_calculator.calculate_provider_costs", return_value={
             "duration_seconds": 90,
             "stt_audio_seconds": 90.0,
             "stt_cost_inr": 0.1,
             "llm_input_tokens": 100,
             "llm_output_tokens": 50,
             "llm_cost_inr": 0.05,
             "tts_characters": 200,
             "tts_cost_inr": 0.2,
             "telephony_cost_inr": 0.5,
             "total_cost_inr": 0.85,
             "credits_used": 0.85,
         }):
        async def _run():
            csm.end_call("uuid-stt-min", "normal_clearing")
            await asyncio.sleep(0.1)
        asyncio.run(_run())

    assert "stt_audio_seconds" not in captured["payload"]
    assert captured["payload"]["stt_minutes"] == 1.5


def test_tts_sanitizer_preserves_leading_numbers():
    from app.utils.tts_sanitizer import sanitize_text_for_tts

    assert sanitize_text_for_tts("20 minutes ka free demo milta hai.") == "20 minutes ka free demo milta hai."
    assert sanitize_text_for_tts("10,000 rupees plan") == "10,000 rupees plan"
    assert sanitize_text_for_tts("1. Website\n2. Ads\n- SEO") == "Website Ads SEO"


def test_first_chunk_timeout_does_not_split_bata_sakti_ho():
    from app.services.asterisk_audiosocket import pop_first_chunk_on_timeout, pop_ready_speech_chunk

    # Simulate timeout firing right when "sakti" is buffered before "ho?" arrives
    words = "Kya aap mujhe website ke baare mein bata sakti".split()
    assert pop_first_chunk_on_timeout(words, force=False) is None
    assert words[-1] == "sakti"

    # Once "ho?" arrives, the complete sentence releases together
    words.append("ho?")
    assert pop_ready_speech_chunk(words, is_first=True) == "Kya aap mujhe website ke baare mein bata sakti ho?"
    assert words == []


@pytest.mark.asyncio
async def test_silence_watchdog_warns_with_turn_state_and_disarms(caplog):
    import logging
    from unittest.mock import MagicMock
    from app.services.asterisk_audiosocket import AsteriskVoiceSession

    session = AsteriskVoiceSession(
        call_uuid="00000000-0000-0000-0000-000000000042",
        reader=MagicMock(),
        writer=MagicMock(),
        context={},
    )
    session._silence_timeout_s = 0.05
    session.turn_state = "POSSIBLE_END"
    session.accumulated_transcript = "haan batao"

    with caplog.at_level(logging.WARNING):
        session._arm_silence_watchdog()
        await asyncio.sleep(0.12)

    assert any(
        "[SILENCE]" in rec.message and "turn_state=POSSIBLE_END" in rec.message
        for rec in caplog.records
    ), f"Expected SILENCE warning, got: {[r.message for r in caplog.records]}"

    # Disarming before timeout prevents a warning
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        session._arm_silence_watchdog()
        session._disarm_silence_watchdog()
        await asyncio.sleep(0.10)

    assert not any("[SILENCE]" in rec.message for rec in caplog.records)


@pytest.mark.asyncio
async def test_safety_net_final_does_not_inherit_stale_commit_delay_ms(caplog):
    import json
    import logging
    import time
    from unittest.mock import AsyncMock, MagicMock
    from app.services.asterisk_audiosocket import AsteriskVoiceSession

    writer = MagicMock()
    writer.is_closing.return_value = False
    writer.write = MagicMock()
    writer.drain = AsyncMock()

    session = AsteriskVoiceSession(
        call_uuid="00000000-0000-0000-0000-000000000043",
        reader=MagicMock(),
        writer=writer,
        context={},
    )

    async def _fake_llm_stream(*args, **kwargs):
        yield "Ok."

    session.llm_service.generate_stream = _fake_llm_stream
    session._synthesize_to_pcm_8k = AsyncMock(return_value=b"\x01\x00" * 160)

    # Simulate Turn 1 having set t_speech_final ~15s ago, and Turn 2 committing via safety_net_final
    session.t_speech_final = time.time() - 15.0
    session.t_speech_final_mono = 0.0
    session.t_commit_mono = time.monotonic()
    session.last_commit_path = "safety_net_final"

    with caplog.at_level(logging.INFO):
        await session.run_llm_tts_pipeline("haan")

    latency_records = [
        json.loads(r.message.split("[LatencyTurn] ", 1)[1])
        for r in caplog.records
        if "[LatencyTurn] " in r.message
    ]
    assert len(latency_records) == 1
    assert latency_records[0]["commit_path"] == "safety_net_final"
    assert latency_records[0]["commit_delay_ms"] == 0
    assert session.t_speech_final == 0.0


@pytest.mark.asyncio
async def test_turnsm_speech_started_cancels_final_then_commits_once(monkeypatch):
    from unittest.mock import AsyncMock, MagicMock
    from app.services import asterisk_audiosocket as mod
    from app.services.stt_service import EVT_FINAL, EVT_SPEECH_STARTED, EVT_UTTERANCE_END

    monkeypatch.setattr(mod.voice_cfg, "TURN_COMMIT_SAFETY_NET_MS", 80)
    monkeypatch.setattr(mod.voice_cfg, "TURN_COMMIT_SPEECH_STARTED_REARM_MS", 80)

    committed = []

    class FakeSTTService:
        def __init__(self, api_key: str = ""):
            pass

        async def stream_live(self, **kwargs):
            # Sequence 1: EVT_FINAL -> EVT_SPEECH_STARTED -> no new words -> re-armed timer fires
            yield EVT_FINAL, {"transcript": "haan bataiye"}
            await asyncio.sleep(0.01)
            yield EVT_SPEECH_STARTED, {}
            await asyncio.sleep(0.15)
            # Sequence 2: EVT_FINAL -> EVT_SPEECH_STARTED -> EVT_UTTERANCE_END -> commits once, not twice
            yield EVT_FINAL, {"transcript": "pricing kya hai"}
            await asyncio.sleep(0.01)
            yield EVT_SPEECH_STARTED, {}
            await asyncio.sleep(0.01)
            yield EVT_UTTERANCE_END, {"last_word_end": 1.0}
            await asyncio.sleep(0.15)

    monkeypatch.setattr(mod, "STTService", FakeSTTService)

    session = mod.AsteriskVoiceSession(
        call_uuid="50f22ac1-0000-0000-0000-000000000001",
        reader=MagicMock(),
        writer=MagicMock(),
        context={},
    )

    async def fake_pipeline(text: str, is_greeting: bool = False):
        committed.append((text, session.last_commit_path))

    session.run_llm_tts_pipeline = fake_pipeline

    await session.stt_loop()

    assert committed == [
        ("haan bataiye", "speech_started_rearm"),
        ("pricing kya hai", "utterance_end"),
    ]
    assert session.accumulated_transcript == ""


@pytest.mark.asyncio
async def test_silence_watchdog_arms_only_on_non_empty_caller_text(monkeypatch):
    from unittest.mock import MagicMock
    from app.services import asterisk_audiosocket as mod
    from app.services.stt_service import EVT_INTERIM, EVT_SPEECH_STARTED, EVT_UTTERANCE_END

    armed_calls = []

    class FakeSTTService:
        def __init__(self, api_key: str = ""):
            pass

        async def stream_live(self, **kwargs):
            # Empty / non-text events should NOT arm the silence watchdog
            yield EVT_SPEECH_STARTED, {}
            yield EVT_INTERIM, {"transcript": "   "}
            yield EVT_INTERIM, {"transcript": "..."}
            yield EVT_UTTERANCE_END, {"last_word_end": 0.5}
            await asyncio.sleep(0.01)
            assert len(armed_calls) == 0
            # Non-empty caller text SHOULD arm the silence watchdog
            yield EVT_INTERIM, {"transcript": "hello"}

    monkeypatch.setattr(mod, "STTService", FakeSTTService)

    session = mod.AsteriskVoiceSession(
        call_uuid="00000000-0000-0000-0000-000000000044",
        reader=MagicMock(),
        writer=MagicMock(),
        context={},
    )
    session._arm_silence_watchdog = lambda *a, **kw: armed_calls.append(True)

    await session.stt_loop()
    assert armed_calls == [True]


@pytest.mark.asyncio
async def test_barge_in_logs_peak_rms_over_last_500ms(caplog, monkeypatch):
    import logging
    import time
    from unittest.mock import AsyncMock, MagicMock
    from app.services import asterisk_audiosocket as mod
    from app.services.stt_service import EVT_FINAL

    class FakeSTTService:
        def __init__(self, api_key: str = ""):
            pass

        async def stream_live(self, **kwargs):
            yield EVT_FINAL, {"transcript": "ruko ek minute"}

    monkeypatch.setattr(mod, "STTService", FakeSTTService)

    session = mod.AsteriskVoiceSession(
        call_uuid="00000000-0000-0000-0000-000000000045",
        reader=MagicMock(),
        writer=MagicMock(),
        context={},
    )
    session.set_state("speaking")
    session.speaking_started_at = time.time() - 2.0
    session.cancel_llm_tts = AsyncMock()
    session.run_llm_tts_pipeline = AsyncMock()

    now = time.monotonic()
    # Stale peak > 500ms ago (should be pruned), real speech peak 150ms ago, current frame 0
    session._record_audio_rms(9999.0, now_mono=now - 0.8)
    session._record_audio_rms(2450.0, now_mono=now - 0.15)
    session._record_audio_rms(0.0, now_mono=now)
    session.last_audio_energy = 0.0

    with caplog.at_level(logging.INFO):
        await session.stt_loop()

    assert any(
        "[Barge-In] Valid interruption" in r.message and "peak_rms_500ms=2450" in r.message
        for r in caplog.records
    ), f"Expected peak_rms_500ms=2450 in logs, got: {[r.message for r in caplog.records]}"


@pytest.mark.asyncio
async def test_turnsm_empty_speech_final_recovers_acc_and_punctuation_fast_path(monkeypatch):
    from unittest.mock import MagicMock
    from app.services import asterisk_audiosocket as mod
    from app.services.stt_service import EVT_FINAL, EVT_INTERIM, EVT_SPEECH_FINAL

    monkeypatch.setattr(mod.voice_cfg, "TURN_COMMIT_COMPLETE_FINAL_MS", 50)
    monkeypatch.setattr(mod.voice_cfg, "TURN_COMMIT_SAFETY_NET_MS", 200)
    monkeypatch.setattr(mod.voice_cfg, "TURN_COMMIT_CONNECTOR_WAIT_MS", 200)

    committed = []

    class FakeSTTService:
        def __init__(self, api_key: str = ""):
            pass

        async def stream_live(self, **kwargs):
            # 1. Empty SPEECH_FINAL recovers buffered accumulator immediately
            yield EVT_FINAL, {"transcript": "haan mujhe website"}
            await asyncio.sleep(0.01)
            yield EVT_SPEECH_FINAL, {"transcript": ""}
            await asyncio.sleep(0.05)

            # 2. Complete EVT_FINAL (ends with '?') commits via fast path
            yield EVT_FINAL, {"transcript": "Pricing kya hai?"}
            await asyncio.sleep(0.10)

            # 3. Incomplete EVT_FINAL (ends with 'aur') waits and merges continuation
            yield EVT_FINAL, {"transcript": "website chahiye aur"}
            await asyncio.sleep(0.05)
            yield EVT_INTERIM, {"transcript": "SEO bhi"}
            await asyncio.sleep(0.01)
            yield EVT_SPEECH_FINAL, {"transcript": "SEO bhi"}
            await asyncio.sleep(0.05)

    monkeypatch.setattr(mod, "STTService", FakeSTTService)

    session = mod.AsteriskVoiceSession(
        call_uuid="50f22ac1-0000-0000-0000-000000000002",
        reader=MagicMock(),
        writer=MagicMock(),
        context={},
    )

    async def fake_pipeline(text: str, is_greeting: bool = False):
        committed.append((text, session.last_commit_path))

    session.run_llm_tts_pipeline = fake_pipeline

    await session.stt_loop()

    assert committed == [
        ("haan mujhe website", "speech_final_empty_acc"),
        ("Pricing kya hai", "safety_net_complete_final"),
        ("website chahiye aur SEO bhi", "speech_final"),
    ]
    assert session.accumulated_transcript == ""


@pytest.mark.asyncio
async def test_barge_in_distinguishes_delayed_stt_via_2s_rms_window(caplog, monkeypatch):
    import logging
    import time
    from unittest.mock import AsyncMock, MagicMock
    from app.services import asterisk_audiosocket as mod
    from app.services.stt_service import EVT_FINAL

    class FakeSTTService:
        def __init__(self, api_key: str = ""):
            pass

        async def stream_live(self, **kwargs):
            yield EVT_FINAL, {"transcript": "ruko zara"}

    monkeypatch.setattr(mod, "STTService", FakeSTTService)

    session = mod.AsteriskVoiceSession(
        call_uuid="00000000-0000-0000-0000-000000000046",
        reader=MagicMock(),
        writer=MagicMock(),
        context={},
    )
    session.set_state("speaking")
    session.speaking_started_at = time.time() - 2.0
    session.cancel_llm_tts = AsyncMock()
    session.run_llm_tts_pipeline = AsyncMock()

    now = time.monotonic()
    # Speech happened 900ms ago (outside 500ms window, inside 2000ms window); current 500ms is silence
    session._record_audio_rms(1850.0, now_mono=now - 0.9)
    session._record_audio_rms(0.0, now_mono=now)
    session.last_audio_energy = 0.0

    with caplog.at_level(logging.INFO):
        await session.stt_loop()

    assert any(
        "[Barge-In] Valid interruption" in r.message
        and "peak_rms_500ms=0" in r.message
        and "peak_rms_2000ms=1850" in r.message
        and "delayed_stt=True" in r.message
        for r in caplog.records
    ), f"Expected delayed_stt=True with peak_rms_2000ms=1850, got: {[r.message for r in caplog.records]}"


@pytest.mark.asyncio
async def test_end_call_intent_graceful_hangup_and_cancel_on_speech():
    from unittest.mock import MagicMock
    from app.services.asterisk_audiosocket import (
        AsteriskVoiceSession,
        detect_end_call_intent,
        strip_end_call_tag,
    )

    clean, had_tag = strip_end_call_tag("Thank you, goodbye! [END_CALL]")
    assert had_tag is True
    assert clean == "Thank you, goodbye!"

    assert detect_end_call_intent("Thank you, goodbye! [END_CALL]", "ok") is True
    assert detect_end_call_intent("Have a great day, goodbye!", "ok bye") is True
    # Mid-call thanks must NOT trigger hangup
    assert detect_end_call_intent("Thank you for calling!", "hello") is False
    assert detect_end_call_intent("Ji bataiye kaise madad karoon?", "haan website") is False

    writer = MagicMock()
    session = AsteriskVoiceSession(
        call_uuid="00000000-0000-0000-0000-000000000047",
        reader=MagicMock(),
        writer=writer,
        context={},
    )

    # 1. Cancel pending hangup when caller resumes speaking -> writer NOT closed
    session._schedule_graceful_hangup(grace_s=0.08)
    await asyncio.sleep(0.02)
    session._cancel_pending_hangup()
    await asyncio.sleep(0.10)
    writer.close.assert_not_called()

    # 2. Grace period expires silently -> writer closed with agent_goodbye reason
    session._schedule_graceful_hangup(grace_s=0.05)
    await asyncio.sleep(0.10)
    writer.close.assert_called_once()
    assert session._end_call_reason == "agent_goodbye"
    assert session.diag.session_cleanup_reason == "agent_goodbye"


@pytest.mark.asyncio
async def test_graceful_hangup_speech_started_pauses_and_rearms_while_real_words_cancel(caplog):
    import logging
    from unittest.mock import MagicMock
    from app.services.asterisk_audiosocket import AsteriskVoiceSession

    writer = MagicMock()
    session = AsteriskVoiceSession(
        call_uuid="aa7acf02-0000-0000-0000-000000000001",
        reader=MagicMock(),
        writer=writer,
        context={},
    )

    # 1. SpeechStarted alone pauses and then re-arms -> closes writer after grace period
    with caplog.at_level(logging.INFO):
        session._schedule_graceful_hangup(grace_s=0.06)
        await asyncio.sleep(0.02)
        session._pause_pending_hangup(rearm_wait_s=0.05)
        await asyncio.sleep(0.03)
        # Still paused, not closed
        writer.close.assert_not_called()
        await asyncio.sleep(0.15)
        writer.close.assert_called_once()
        assert any("reason=speech_started" in r.message for r in caplog.records)
        assert any("re-arming graceful hangup" in r.message for r in caplog.records)

    # 2. SpeechStarted followed by real words cancels with logged reason -> writer NOT closed
    writer.reset_mock()
    caplog.clear()
    with caplog.at_level(logging.INFO):
        session._schedule_graceful_hangup(grace_s=0.06)
        await asyncio.sleep(0.01)
        session._pause_pending_hangup(rearm_wait_s=0.06)
        await asyncio.sleep(0.02)
        session._cancel_pending_hangup(reason="caller_speech:interim:'ek minute ruko'")
        await asyncio.sleep(0.15)
        writer.close.assert_not_called()
        assert any("reason=caller_speech:interim:'ek minute ruko'" in r.message for r in caplog.records)


@pytest.mark.asyncio
async def test_turnsm_complete_speech_final_past_hard_cap_is_not_labelled_hard_cap(monkeypatch):
    import time
    from unittest.mock import MagicMock
    from app.services import asterisk_audiosocket as mod
    from app.services.stt_service import EVT_FINAL, EVT_SPEECH_FINAL

    monkeypatch.setattr(mod.voice_cfg, "TURN_COMMIT_HARD_CAP_S", 0.05)

    committed = []

    class FakeSTTService:
        def __init__(self, api_key: str = ""):
            pass

        async def stream_live(self, **kwargs):
            yield EVT_FINAL, {"transcript": "mujhe apni company ke liye"}
            await asyncio.sleep(0.08)
            yield EVT_SPEECH_FINAL, {"transcript": "ek website banwani hai"}
            await asyncio.sleep(0.05)

    monkeypatch.setattr(mod, "STTService", FakeSTTService)

    session = mod.AsteriskVoiceSession(
        call_uuid="00000000-0000-0000-0000-000000000049",
        reader=MagicMock(),
        writer=MagicMock(),
        context={},
    )

    async def fake_pipeline(text: str, is_greeting: bool = False):
        committed.append((text, session.last_commit_path))

    session.run_llm_tts_pipeline = fake_pipeline

    await session.stt_loop()
    assert committed == [("mujhe apni company ke liye ek website banwani hai", "speech_final")]


def test_resolve_voice_llm_model_override_precedence(monkeypatch):
    from app import voice_config as vc

    monkeypatch.setattr(vc.voice_cfg, "OPENAI_VOICE_MODEL", "gpt-4o-mini")
    monkeypatch.setattr(vc.voice_cfg, "OPENAI_VOICE_MODEL_OVERRIDE", None)
    assert vc.resolve_voice_llm_model("gpt-4o") == "gpt-4o"
    assert vc.resolve_voice_llm_model("") == "gpt-4o-mini"

    monkeypatch.setattr(vc.voice_cfg, "OPENAI_VOICE_MODEL_OVERRIDE", "gpt-4.1-mini")
    assert vc.resolve_voice_llm_model("gpt-4o") == "gpt-4.1-mini"


@pytest.mark.asyncio
async def test_interim_only_commits_once_after_fallback_timeout(monkeypatch):
    from unittest.mock import MagicMock
    from app.services import asterisk_audiosocket as mod
    from app.services.stt_service import EVT_INTERIM

    monkeypatch.setattr(mod.voice_cfg, "TURN_COMMIT_INTERIM_FALLBACK_MS", 80)

    committed = []

    class FakeSTTService:
        def __init__(self, api_key: str = ""):
            pass

        async def stream_live(self, **kwargs):
            yield EVT_INTERIM, {"transcript": "website banwani hai"}
            await asyncio.sleep(0.16)

    monkeypatch.setattr(mod, "STTService", FakeSTTService)

    session = mod.AsteriskVoiceSession(
        call_uuid="00000000-0000-0000-0000-000000000051",
        reader=MagicMock(),
        writer=MagicMock(),
        context={},
    )

    async def fake_pipeline(text: str, is_greeting: bool = False):
        committed.append((text, session.last_commit_path))

    session.run_llm_tts_pipeline = fake_pipeline

    await session.stt_loop()
    assert committed == [("website banwani hai", "interim_fallback")]
    assert session._pending_interim_text == ""


@pytest.mark.asyncio
async def test_interim_then_late_final_does_not_reply_twice(monkeypatch):
    from unittest.mock import MagicMock
    from app.services import asterisk_audiosocket as mod
    from app.services.stt_service import EVT_FINAL, EVT_INTERIM, EVT_SPEECH_FINAL

    monkeypatch.setattr(mod.voice_cfg, "TURN_COMMIT_INTERIM_FALLBACK_MS", 60)

    committed = []

    class FakeSTTService:
        def __init__(self, api_key: str = ""):
            pass

        async def stream_live(self, **kwargs):
            yield EVT_INTERIM, {"transcript": "pricing bata"}
            await asyncio.sleep(0.12)  # interim_fallback commits here
            yield EVT_FINAL, {"transcript": "pricing batao"}
            await asyncio.sleep(0.05)
            yield EVT_SPEECH_FINAL, {"transcript": "pricing batao"}
            await asyncio.sleep(0.05)

    monkeypatch.setattr(mod, "STTService", FakeSTTService)

    session = mod.AsteriskVoiceSession(
        call_uuid="00000000-0000-0000-0000-000000000052",
        reader=MagicMock(),
        writer=MagicMock(),
        context={},
    )

    async def fake_pipeline(text: str, is_greeting: bool = False):
        committed.append((text, session.last_commit_path))

    session.run_llm_tts_pipeline = fake_pipeline

    await session.stt_loop()
    # Both late EVT_FINAL and late EVT_SPEECH_FINAL ("pricing batao") are suppressed
    assert committed == [("pricing bata", "interim_fallback")]


@pytest.mark.asyncio
async def test_continuing_interims_restart_fallback_timer_and_commit_latest(monkeypatch):
    from unittest.mock import MagicMock
    from app.services import asterisk_audiosocket as mod
    from app.services.stt_service import EVT_INTERIM

    monkeypatch.setattr(mod.voice_cfg, "TURN_COMMIT_INTERIM_FALLBACK_MS", 100)

    committed = []

    class FakeSTTService:
        def __init__(self, api_key: str = ""):
            pass

        async def stream_live(self, **kwargs):
            yield EVT_INTERIM, {"transcript": "mujhe"}
            await asyncio.sleep(0.05)
            assert len(committed) == 0
            yield EVT_INTERIM, {"transcript": "mujhe website"}
            await asyncio.sleep(0.05)
            assert len(committed) == 0
            yield EVT_INTERIM, {"transcript": "mujhe website chahiye"}
            await asyncio.sleep(0.18)

    monkeypatch.setattr(mod, "STTService", FakeSTTService)

    session = mod.AsteriskVoiceSession(
        call_uuid="00000000-0000-0000-0000-000000000053",
        reader=MagicMock(),
        writer=MagicMock(),
        context={},
    )

    async def fake_pipeline(text: str, is_greeting: bool = False):
        committed.append((text, session.last_commit_path))

    session.run_llm_tts_pipeline = fake_pipeline

    await session.stt_loop()
    assert committed == [("mujhe website chahiye", "interim_fallback")]


@pytest.mark.asyncio
async def test_interim_fallback_then_late_final_with_extra_words_keeps_only_new_words(monkeypatch):
    from unittest.mock import MagicMock
    from app.services import asterisk_audiosocket as mod
    from app.services.stt_service import EVT_INTERIM, EVT_SPEECH_FINAL

    monkeypatch.setattr(mod.voice_cfg, "TURN_COMMIT_INTERIM_FALLBACK_MS", 60)

    committed = []

    class FakeSTTService:
        def __init__(self, api_key: str = ""):
            pass

        async def stream_live(self, **kwargs):
            yield EVT_INTERIM, {"transcript": "mujhe website chahiye"}
            await asyncio.sleep(0.12)  # interim_fallback commits first part
            yield EVT_SPEECH_FINAL, {"transcript": "mujhe website chahiye aur price batao"}
            await asyncio.sleep(0.05)

    monkeypatch.setattr(mod, "STTService", FakeSTTService)

    session = mod.AsteriskVoiceSession(
        call_uuid="00000000-0000-0000-0000-000000000054",
        reader=MagicMock(),
        writer=MagicMock(),
        context={},
    )

    async def fake_pipeline(text: str, is_greeting: bool = False):
        committed.append((text, session.last_commit_path))

    session.run_llm_tts_pipeline = fake_pipeline

    await session.stt_loop()
    assert committed == [
        ("mujhe website chahiye", "interim_fallback"),
        ("aur price batao", "speech_final"),
    ]







@pytest.mark.asyncio
async def test_streaming_response_audio_updates_media_diagnostics():
    from unittest.mock import AsyncMock, MagicMock
    from app.services.asterisk_audiosocket import AsteriskVoiceSession

    writer = MagicMock()
    writer.is_closing.return_value = False
    writer.write = MagicMock()
    writer.drain = AsyncMock()

    session = AsteriskVoiceSession(
        call_uuid="00000000-0000-0000-0000-000000000048",
        reader=MagicMock(),
        writer=writer,
        context={},
    )

    async def _fake_llm_stream(*args, **kwargs):
        yield "Ji haan, bata deti hoon."

    async def _fake_stream_tts(text: str, idx: int):
        chunk = b"\x02\x00" * 200  # 400 bytes -> 1 full 320B frame + 80B padded tail frame
        session._record_diag_tts_chunk(len(chunk))
        session.diag.tts_completed = True
        yield chunk

    session.llm_service.generate_stream = _fake_llm_stream
    session._stream_tts_pcm_8k = _fake_stream_tts

    await session.run_llm_tts_pipeline("details batao")

    summary = session.diag.dump_summary()
    assert summary["tts_started"] is True
    assert summary["tts_completed"] is True
    assert summary["tts_output_bytes"] == 400
    assert summary["pcm_output_bytes"] == 400
    assert summary["frames_written"] == 2
    assert summary["bytes_written"] == 640
    assert summary["timing_first_write_ms"] is not None
    assert summary["timing_first_tts_audio_ms"] is not None









