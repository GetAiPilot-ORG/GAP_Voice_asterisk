from __future__ import annotations
import hashlib
from collections import OrderedDict, deque

# Global in-memory LRU cache for synthesized greetings: (agent_id, voice_id, language, text_hash) -> pcm_8k
_GREETING_CACHE: OrderedDict[tuple, bytes] = OrderedDict()
_GREETING_CACHE_MAX_SIZE = 100
_CALL_MESSAGES_HAS_LATENCY_COLS: Optional[bool] = None
import asyncio
import json
import logging
import re
import struct
import time
from datetime import datetime, timezone
from typing import Optional, Dict, Any, List, AsyncGenerator

import traceback
import websockets

from app.core.config import settings
from app.db.client import get_supabase_client
from app.services.llm_service import LLMService
from app.services.stt_service import (
    STTService,
    EVT_SPEECH_STARTED,
    EVT_INTERIM,
    EVT_FINAL,
    EVT_SPEECH_FINAL,
    EVT_UTTERANCE_END,
    EVT_ERROR
)
from app.services.tts_service import WarmTTSConnection
from app.services.sarvam_tts import WarmSarvamConnection, SarvamTTSService
from app.services.tts_router import route_tts
from app.utils.tts_sanitizer import sanitize_text_for_tts
from app.utils.audio_telephony import (
    calculate_pcm_rms,
    apply_pcm_fade_out,
    apply_pcm_fade_in,
    assert_audiosocket_format,
    mask_phone_number
)
from app.utils.audio_conversion import ensure_pcm16_mono_8khz, chunk_pcm_for_telephony
from app.voice_config import voice_cfg, resolve_voice_llm_model
from app.core.logging_config import get_structured_logger
from app.api.v1.diagnostics import diagnostics

logger = get_structured_logger("asterisk.audiosocket")


async def read_packet(reader: asyncio.StreamReader) -> tuple[int, bytes]:
    """
    Reads a framed AudioSocket packet.
    Format: 1-byte message type, 2-byte payload length (big-endian), payload bytes.
    Raises ConnectionError on incomplete reads/disconnections.
    """
    try:
        header = await reader.readexactly(3)
    except asyncio.IncompleteReadError as e:
        if not e.partial:
            raise ConnectionError("AudioSocket connection closed cleanly (EOF) before packet header")
        raise ConnectionError(f"AudioSocket EOF before packet header: {e}")

    msg_type = header[0]
    payload_len = int.from_bytes(header[1:3], byteorder='big')
    if payload_len > 0:
        try:
            payload = await reader.readexactly(payload_len)
        except asyncio.IncompleteReadError as e:
            raise ConnectionError(f"AudioSocket EOF before payload: {e}")
    else:
        payload = b''
    return msg_type, payload


def format_packet(msg_type: int, payload: bytes) -> bytes:
    """
    Formats payload into an AudioSocket framed packet.
    """
    payload_len = len(payload)
    header = bytes([msg_type]) + payload_len.to_bytes(2, byteorder='big')
    return header + payload


_CHUNKER_PROTECTED_WORDS = {
    "hai", "hoon", "ka", "ki", "ke", "ko", "se", "aur", "lekin", "because",
    "that", "to", "of", "raha", "rahi", "kyunki",
    "sakti", "sakta", "sakte", "karti", "karta", "kar", "bata", "chahiye",
}
_CHUNKER_LOOKAHEAD_WORDS = 3


def _ends_with_sentence_punc(word: str) -> bool:
    return len(word) > 0 and word[-1] in ('.', '?', '!', '\u0964')


def _ends_with_pause_punc(word: str) -> bool:
    return len(word) > 0 and word[-1] in (',', ';', ':')


def _is_protected_chunk_word(word: str) -> bool:
    return word.lower().strip(".,?!:;।") in _CHUNKER_PROTECTED_WORDS


def pop_ready_speech_chunk(words_list: list[str], is_first: bool) -> Optional[str]:
    """
    Decides whether words_list has a ready TTS chunk and returns it (mutating words_list).
    Uses a 3-word lookahead for mid-sentence splits so sentences are never split
    just 1-3 words before their ending punctuation.
    """
    num_words = len(words_list)
    if num_words == 0:
        return None

    # 1. Complete sentence ending (. ? ! ।) — release immediately (>= 4 words)
    if _ends_with_sentence_punc(words_list[-1]) and num_words >= 4:
        chunk_text = ' '.join(words_list)
        words_list.clear()
        return chunk_text

    min_pause_words = voice_cfg.TTS_CHUNK_FIRST_WORD_MIN if is_first else voice_cfg.TTS_CHUNK_WORD_MIN
    max_words = voice_cfg.TTS_CHUNK_FIRST_WORD_MAX if is_first else 18

    # 2. Only split mid-sentence once >= 3 lookahead words confirm the sentence didn't just end
    if num_words - _CHUNKER_LOOKAHEAD_WORDS <= 0:
        return None

    search_end = num_words - _CHUNKER_LOOKAHEAD_WORDS
    split_idx: Optional[int] = None

    # Prefer a pause punctuation boundary once min_pause_words is reached
    for idx in range(min_pause_words - 1, search_end):
        w = words_list[idx]
        if _ends_with_pause_punc(w) and not _is_protected_chunk_word(w):
            split_idx = idx
            break

    # Otherwise split at max_words (if not a protected trailing word)
    if split_idx is None and search_end >= max_words:
        candidate = max_words - 1
        while candidate < search_end and _is_protected_chunk_word(words_list[candidate]):
            candidate += 1
        if candidate < search_end:
            split_idx = candidate

    if split_idx is not None:
        chunk_text = ' '.join(words_list[:split_idx + 1])
        del words_list[:split_idx + 1]
        return chunk_text

    return None


def pop_first_chunk_on_timeout(words_list: list[str], force: bool = False) -> Optional[str]:
    """
    Releases a safe prefix on first-chunk timeout without chopping right before
    the final 1-2 words (e.g. 'bata sakti / ho?').
    Prefers a pause punctuation boundary; otherwise requires >= 8 words and a
    non-protected trailing word unless force=True.
    """
    num_words = len(words_list)
    if num_words == 0:
        return None

    if _ends_with_sentence_punc(words_list[-1]) and num_words >= 4:
        chunk_text = ' '.join(words_list)
        words_list.clear()
        return chunk_text

    # Prefer splitting at an internal pause punctuation (, ; :) if >= min words
    for idx in range(voice_cfg.TTS_CHUNK_FIRST_WORD_MIN - 1, num_words - 1):
        if _ends_with_pause_punc(words_list[idx]) and not _is_protected_chunk_word(words_list[idx]):
            chunk_text = ' '.join(words_list[:idx + 1])
            del words_list[:idx + 1]
            return chunk_text

    if not force:
        if num_words < 8 or _is_protected_chunk_word(words_list[-1]):
            return None

    chunk_text = ' '.join(words_list)
    words_list.clear()
    return chunk_text


def _pad_pcm_frame_320(chunk: bytes) -> bytes:
    """Ensure a 20ms AudioSocket PCM frame is 2-byte aligned and zero-padded to 320 bytes."""
    if len(chunk) % 2 != 0:
        chunk = chunk[:-1]
    if len(chunk) < 320:
        chunk = chunk + b'\x00' * (320 - len(chunk))
    return chunk


_END_CALL_TAG_RE = re.compile(r'\[END_CALL\]', re.IGNORECASE)
_END_CALL_TAG_CANONICAL = "[END_CALL]"

_ASSISTANT_GOODBYE_PHRASES = (
    "goodbye",
    "bye",
    "alvida",
    "have a great day",
    "have a nice day",
    "aapka din shubh",
    "take care",
)

_CALLER_CLOSE_PHRASES = (
    "bye",
    "goodbye",
    "alvida",
    "no thanks",
    "no thank you",
    "nahi bas",
    "bas itna",
    "nothing else",
    "that's all",
    "thats all",
    "aur kuch nahi",
    "ok bye",
    "theek hai bye",
)


def strip_end_call_tag(text: str) -> tuple[str, bool]:
    """Strip any structured [END_CALL] marker from text and return (clean_text, had_tag)."""
    if not text:
        return "", False
    cleaned, count = _END_CALL_TAG_RE.subn("", text)
    if count > 0:
        cleaned = re.sub(r'\s+', ' ', cleaned).strip()
    return cleaned, count > 0


def detect_end_call_intent(assistant_text: str, user_text: str = "") -> bool:
    """
    Detect structured end-call intent safely:
    1. True if assistant emitted explicit [END_CALL] tag.
    2. Conservative fallback: True only if BOTH assistant has a farewell phrase
       AND caller expressed a clear close/goodbye.
    """
    cleaned_assistant, had_tag = strip_end_call_tag(assistant_text or "")
    if had_tag:
        return True
    a_low = cleaned_assistant.lower()
    u_low = (user_text or "").lower()
    assistant_says_bye = any(re.search(rf'\b{re.escape(p)}\b', a_low) for p in _ASSISTANT_GOODBYE_PHRASES)
    caller_closes = any(re.search(rf'\b{re.escape(p)}\b', u_low) for p in _CALLER_CLOSE_PHRASES)
    return assistant_says_bye and caller_closes


class CallMediaDiagnostics:
    """Per-call structured diagnostics for telephony AudioSocket media path verification."""
    def __init__(self, call_uuid: str):
        self.call_uuid = call_uuid
        self.t_start = time.monotonic()
        self.asterisk_uniqueid: Optional[str] = None
        self.direction: str = "unknown"
        self.session_found: bool = False
        self.tenant_resolved: bool = False
        self.agent_resolved: bool = False
        self.socket_connected: bool = True
        self.uuid_packet_received: bool = False
        self.greeting_triggered: bool = False
        self.tts_started: bool = False
        self.tts_completed: bool = False
        self.tts_output_bytes: int = 0
        self.pcm_output_bytes: int = 0
        self.audiosocket_frames_written: int = 0
        self.audiosocket_bytes_written: int = 0
        self.audiosocket_frames_received: int = 0
        self.last_successful_write_time: float = 0.0
        self.socket_close_reason: str = "in_progress"
        self.session_cleanup_reason: str = "in_progress"

        # Timings (ms relative to connection start)
        self.t_greeting_start_ms: Optional[float] = None
        self.t_first_tts_audio_ms: Optional[float] = None
        self.t_first_audiosocket_write_ms: Optional[float] = None
        self.t_first_caller_pcm_ms: Optional[float] = None

    def dump_summary(self) -> dict:
        duration_s = round(time.monotonic() - self.t_start, 3)
        return {
            "call_uuid": self.call_uuid,
            "asterisk_uniqueid": self.asterisk_uniqueid,
            "direction": self.direction,
            "duration_s": duration_s,
            "session_found": self.session_found,
            "tenant_resolved": self.tenant_resolved,
            "agent_resolved": self.agent_resolved,
            "socket_connected": self.socket_connected,
            "uuid_packet_received": self.uuid_packet_received,
            "greeting_triggered": self.greeting_triggered,
            "tts_started": self.tts_started,
            "tts_completed": self.tts_completed,
            "tts_output_bytes": self.tts_output_bytes,
            "pcm_output_bytes": self.pcm_output_bytes,
            "frames_written": self.audiosocket_frames_written,
            "bytes_written": self.audiosocket_bytes_written,
            "frames_received": self.audiosocket_frames_received,
            "last_write_ms": round((self.last_successful_write_time - self.t_start) * 1000, 1) if self.last_successful_write_time else None,
            "timing_greeting_start_ms": round(self.t_greeting_start_ms, 1) if self.t_greeting_start_ms else None,
            "timing_first_tts_audio_ms": round(self.t_first_tts_audio_ms, 1) if self.t_first_tts_audio_ms else None,
            "timing_first_write_ms": round(self.t_first_audiosocket_write_ms, 1) if self.t_first_audiosocket_write_ms else None,
            "timing_first_caller_pcm_ms": round(self.t_first_caller_pcm_ms, 1) if self.t_first_caller_pcm_ms else None,
            "socket_close_reason": self.socket_close_reason,
            "session_cleanup_reason": self.session_cleanup_reason
        }


class AsteriskVoiceSession:
    """
    Handles a single active call session over raw TCP AudioSocket.
    Integrates with STT, LLM, and TTS pipelines.
    """

    BACKCHANNELS = {
        "haan", "hanji", "haanji", "hmm", "hm", "ok", "okay", "theek", "theek hai",
        "achha", "achha ji", "sahi", "sahi hai", "yes", "yeah", "yep", "right",
        "हाँ", "हाँजी", "हूँ", "ठीक", "अच्छा"
    }

    TRAILING_CONNECTORS = {
        "का", "की", "के", "में", "से", "और", "या", "तो", "लेकिन", "कि", "भी", "पर", "क्योंकि", "मतलब", "अगर",
        "aur", "ya", "ki", "ka", "ke", "ko", "se", "me", "mein", "par", "lekin", "to", "kyunki", "matlab", "agar",
        "and", "or", "of", "for", "with", "because", "but", "if"
    }

    @classmethod
    def _evaluate_turn_completion(cls, transcript: str):
        clean_text = re.sub(r'[^\w\s\u0900-\u097F]', '', transcript).strip()
        words = clean_text.split()
        if not words:
            return "empty", 0.0
        last_w = words[-1].lower()
        ends_punc = len(transcript) > 0 and transcript[-1] in ('.', '?', '!', '।')
        if last_w in cls.TRAILING_CONNECTORS:
            return "incomplete", voice_cfg.TURN_COMMIT_CONNECTOR_WAIT_MS / 1000.0
        elif ends_punc:
            return "complete", 0.0
        return "standard", 0.0

    def _schedule_commit(self, wait_s: float, commit_path: str = "unknown") -> None:
        """
        Schedules a turn commit after wait_s seconds.
        Cancels any existing commit task. At commit time, reads accumulated_transcript,
        clears accumulator, sets turn_state='COMMITTED', records commit timestamp,
        cancels LLM/TTS if running, and launches run_llm_tts_pipeline.
        """
        if self.turn_commit_task and not self.turn_commit_task.done():
            self.turn_commit_task.cancel()
            self.turn_commit_task = None

        async def _commit_job():
            try:
                if wait_s > 0:
                    await asyncio.sleep(wait_s)
                text = self.accumulated_transcript.strip()
                if not text:
                    logger.debug("[TurnSM] Scheduled commit fired but accumulated transcript is empty")
                    return
                self.turn_state = 'COMMITTED'
                self.accumulated_transcript = ""
                self.first_final_time = 0.0
                self.turn_commit_timestamp = time.time()
                self.t_commit_mono = time.monotonic()
                self.last_commit_path = commit_path
                logger.info(f"[TurnSM] Turn COMMITTED via {commit_path} (after {int(wait_s*1000)}ms wait): '{text}'")
                await self.cancel_llm_tts()
                self.llm_tts_task = asyncio.create_task(
                    self.run_llm_tts_pipeline(text)
                )
            except asyncio.CancelledError:
                pass
            except Exception as e:
                logger.error(f"[TurnSM] Error in _commit_job: {e}", exc_info=True)

        self.turn_commit_task = asyncio.create_task(_commit_job())

    @staticmethod
    def _normalize_for_dedupe(text: str) -> str:
        return re.sub(r'\s+', ' ', (text or "").strip().lower())

    @classmethod
    def _combine_acc_and_interim(cls, acc: str, interim: str) -> str:
        acc_clean = (acc or "").strip()
        int_clean = (interim or "").strip()
        if not acc_clean:
            return int_clean
        if not int_clean:
            return acc_clean
        if int_clean.lower().startswith(acc_clean.lower()):
            return int_clean
        return f"{acc_clean} {int_clean}"

    def _cancel_interim_commit(self, clear_text: bool = True) -> None:
        if self._interim_commit_task and not self._interim_commit_task.done():
            self._interim_commit_task.cancel()
        self._interim_commit_task = None
        if clear_text:
            self._pending_interim_text = ""

    def _schedule_interim_commit(self, wait_s: Optional[float] = None) -> None:
        """Restart the fallback timer for the latest interim text."""
        self._cancel_interim_commit(clear_text=False)
        delay_s = voice_cfg.TURN_COMMIT_INTERIM_FALLBACK_MS / 1000.0 if wait_s is None else wait_s

        async def _interim_commit_job():
            try:
                if delay_s > 0:
                    await asyncio.sleep(delay_s)
                if self.is_speaking():
                    logger.debug("[TurnSM] Skipping interim_fallback commit because agent is speaking")
                    return
                interim_text = self._pending_interim_text.strip()
                if not interim_text:
                    return
                text = self._combine_acc_and_interim(self.accumulated_transcript, interim_text)
                if not text:
                    return
                # Cancel any competing commit timer and clear buffers before awaiting
                if self.turn_commit_task and not self.turn_commit_task.done():
                    self.turn_commit_task.cancel()
                    self.turn_commit_task = None
                self._pending_interim_text = ""
                self.accumulated_transcript = ""
                self.first_final_time = 0.0
                self.turn_state = 'COMMITTED'
                self.turn_commit_timestamp = time.time()
                self.t_commit_mono = time.monotonic()
                self.last_commit_path = "interim_fallback"
                self._last_interim_committed_text = self._normalize_for_dedupe(text)
                self._last_interim_committed_mono = self.t_commit_mono
                logger.info(
                    f"[TurnSM] Turn COMMITTED via interim_fallback (after {int(delay_s*1000)}ms wait): '{text}'"
                )
                await self.cancel_llm_tts()
                self.llm_tts_task = asyncio.create_task(
                    self.run_llm_tts_pipeline(text)
                )
            except asyncio.CancelledError:
                pass
            except Exception as e:
                logger.error(f"[TurnSM] Error in _interim_commit_job: {e}", exc_info=True)

        self._interim_commit_task = asyncio.create_task(_interim_commit_job())

    def _strip_interim_committed_overlap(self, clean_text: str, window_s: float = 5.0) -> Optional[str]:
        """
        Compare a late final/speech_final against the last interim_fallback commit.
        - True duplicate -> return None (suppress duplicate reply).
        - Already-committed prefix + new words -> return ONLY the new suffix words.
        - Unrelated text -> return clean_text unchanged.
        """
        if not self._last_interim_committed_text or self._last_interim_committed_mono <= 0.0:
            return clean_text
        if (time.monotonic() - self._last_interim_committed_mono) > window_s:
            self._last_interim_committed_text = ""
            self._last_interim_committed_mono = 0.0
            return clean_text
        cand = self._normalize_for_dedupe(clean_text)
        last = self._last_interim_committed_text
        if not cand:
            return None
        if cand == last or last.startswith(cand):
            return None
        # Handle late final extending only the final character(s) of the same utterance (e.g. "bata" -> "batao")
        cand_words = cand.split()
        last_words = last.split()
        if len(cand_words) == len(last_words) and cand_words[:-1] == last_words[:-1]:
            if cand_words[-1].startswith(last_words[-1]) or last_words[-1].startswith(cand_words[-1]):
                return None
        # Word-boundary prefix match: keep only the new extra words that were NOT in the interim commit
        if len(cand_words) > len(last_words) and cand_words[:len(last_words)] == last_words:
            orig_words = clean_text.split()
            suffix = " ".join(orig_words[len(last_words):]).strip()
            self._last_interim_committed_text = ""
            self._last_interim_committed_mono = 0.0
            return suffix or None
        # Genuinely different utterance arrived -> clear interim dedupe state
        self._last_interim_committed_text = ""
        self._last_interim_committed_mono = 0.0
        return clean_text

    def _record_diag_frame_written(self, nbytes: int) -> None:
        """Record an outgoing AudioSocket PCM frame in per-call media diagnostics."""
        if not self.diag:
            return
        now_mono = time.monotonic()
        self.diag.audiosocket_frames_written += 1
        self.diag.audiosocket_bytes_written += nbytes
        self.diag.last_successful_write_time = now_mono
        if self.diag.t_first_audiosocket_write_ms is None:
            self.diag.t_first_audiosocket_write_ms = (now_mono - self.diag.t_start) * 1000

    def _record_diag_tts_chunk(self, nbytes: int) -> None:
        """Accumulate synthesized TTS / PCM bytes in per-call media diagnostics."""
        if not self.diag:
            return
        self.diag.tts_started = True
        self.diag.tts_output_bytes += nbytes
        self.diag.pcm_output_bytes += nbytes
        if self.diag.t_first_tts_audio_ms is None and nbytes > 0:
            self.diag.t_first_tts_audio_ms = (time.monotonic() - self.diag.t_start) * 1000

    def _record_audio_rms(self, rms: float, now_mono: Optional[float] = None) -> None:
        """Record an incoming frame's RMS and retain the last 2000ms for delayed STT diagnostics."""
        now = now_mono if now_mono is not None else time.monotonic()
        self._rms_history.append((now, rms))
        cutoff = now - 2.0
        while self._rms_history and self._rms_history[0][0] < cutoff:
            self._rms_history.popleft()

    def _peak_recent_rms(self, window_s: float = 0.5, now_mono: Optional[float] = None) -> float:
        """Return peak incoming RMS over the last window_s seconds without evicting the 2s history."""
        now = now_mono if now_mono is not None else time.monotonic()
        prune_cutoff = now - 2.0
        while self._rms_history and self._rms_history[0][0] < prune_cutoff:
            self._rms_history.popleft()
        if not self._rms_history:
            return self.last_audio_energy
        cutoff = now - window_s
        return max((r for ts, r in self._rms_history if ts >= cutoff), default=0.0)

    def _arm_silence_watchdog(self, now_mono: Optional[float] = None) -> None:
        """Arm or extend the 3s post-speech silence watchdog without per-frame task churn."""
        self._silence_caller_spoke_mono = now_mono if now_mono is not None else time.monotonic()
        if self._silence_watchdog_task is None or self._silence_watchdog_task.done():
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                return
            self._silence_watchdog_task = loop.create_task(self._silence_watchdog_loop())

    def _disarm_silence_watchdog(self) -> None:
        """Cancel the silence watchdog once reply audio starts or session cleans up."""
        self._silence_caller_spoke_mono = 0.0
        if self._silence_watchdog_task and not self._silence_watchdog_task.done():
            self._silence_watchdog_task.cancel()
        self._silence_watchdog_task = None

    async def _silence_watchdog_loop(self) -> None:
        """Warn if caller spoke and no reply audio starts within _silence_timeout_s."""
        try:
            while self._silence_caller_spoke_mono > 0.0:
                deadline = self._silence_caller_spoke_mono + self._silence_timeout_s
                remaining = deadline - time.monotonic()
                if remaining > 0:
                    await asyncio.sleep(remaining)
                    continue
                if self.is_speaking():
                    self._silence_caller_spoke_mono = 0.0
                    return
                elapsed = time.monotonic() - self._silence_caller_spoke_mono
                logger.warning(
                    f"[SILENCE] Caller spoke {elapsed:.2f}s ago and no reply audio started "
                    f"(turn_state={self.turn_state}, state={self._state}, "
                    f"acc='{self.accumulated_transcript[:40]}')"
                )
                self._silence_caller_spoke_mono = 0.0
                return
        except asyncio.CancelledError:
            return

    def _schedule_graceful_hangup(self, grace_s: Optional[float] = None) -> None:
        """Schedule hangup after goodbye audio finishes and caller stays silent for grace_s."""
        self._cancel_pending_hangup(reason="reschedule")
        wait_s = voice_cfg.END_CALL_GRACE_PERIOD_S if grace_s is None else grace_s
        self._pending_hangup_grace_s = wait_s
        self._pending_hangup_paused = False
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        logger.info(f"[EndCall] Scheduling graceful hangup in {wait_s:.2f}s for call {self.call_uuid}")
        self._pending_hangup_task = loop.create_task(self._graceful_hangup_job(wait_s))

    def _pause_pending_hangup(self, rearm_wait_s: Optional[float] = None) -> None:
        """Pause a pending hangup on SpeechStarted; re-arm if no real words arrive."""
        has_active_task = self._pending_hangup_task is not None and not self._pending_hangup_task.done()
        if not has_active_task and not self._pending_hangup_paused:
            return
        if has_active_task:
            self._pending_hangup_task.cancel()
            self._pending_hangup_task = None
        self._pending_hangup_paused = True
        if self._hangup_pause_rearm_task and not self._hangup_pause_rearm_task.done():
            self._hangup_pause_rearm_task.cancel()
        wait_s = (
            voice_cfg.TURN_COMMIT_SPEECH_STARTED_REARM_MS / 1000.0
            if rearm_wait_s is None
            else rearm_wait_s
        )
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        logger.info(
            f"[EndCall] Paused pending graceful hangup (reason=speech_started) for call {self.call_uuid}; "
            f"re-arming in {wait_s:.2f}s if no real words arrive"
        )
        self._hangup_pause_rearm_task = loop.create_task(self._hangup_pause_rearm_job(wait_s))

    async def _hangup_pause_rearm_job(self, wait_s: float) -> None:
        try:
            if wait_s > 0:
                await asyncio.sleep(wait_s)
            if not self._pending_hangup_paused:
                return
            if self.is_speaking() or self.accumulated_transcript.strip():
                self._cancel_pending_hangup(reason="caller_resumed_during_pause")
                return
            logger.info(
                f"[EndCall] No real words after SpeechStarted pause; re-arming graceful hangup "
                f"in {self._pending_hangup_grace_s:.2f}s for call {self.call_uuid}"
            )
            self._schedule_graceful_hangup(self._pending_hangup_grace_s)
        except asyncio.CancelledError:
            return

    def _cancel_pending_hangup(self, reason: str = "unspecified") -> None:
        """Cancel a pending post-goodbye hangup if the caller resumes speaking."""
        cancelled_any = False
        if self._pending_hangup_task and not self._pending_hangup_task.done():
            self._pending_hangup_task.cancel()
            cancelled_any = True
        if self._hangup_pause_rearm_task and not self._hangup_pause_rearm_task.done():
            self._hangup_pause_rearm_task.cancel()
            cancelled_any = True
        if self._pending_hangup_paused:
            cancelled_any = True
        self._pending_hangup_task = None
        self._hangup_pause_rearm_task = None
        self._pending_hangup_paused = False
        if cancelled_any and reason != "reschedule":
            logger.info(f"[EndCall] Cancelled pending graceful hangup for call {self.call_uuid} (reason={reason})")

    async def _graceful_hangup_job(self, grace_s: float) -> None:
        try:
            if grace_s > 0:
                await asyncio.sleep(grace_s)
            if self.is_speaking() or self.accumulated_transcript.strip():
                logger.info(f"[EndCall] Skipping hangup: call resumed (speaking={self.is_speaking()})")
                return
            logger.info(f"[EndCall] Goodbye completed and caller silent for {grace_s:.2f}s; closing call {self.call_uuid}")
            self._end_call_reason = "agent_goodbye"
            if self.diag:
                self.diag.session_cleanup_reason = "agent_goodbye"
            try:
                self.writer.close()
            except Exception:
                pass
        except asyncio.CancelledError:
            return

    def __init__(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        call_uuid: str,
        context: dict,
        diag: Optional[CallMediaDiagnostics] = None,
    ) -> None:
        self.reader = reader
        self.writer = writer
        self.call_uuid = call_uuid
        self.context = context
        self.diag = diag or CallMediaDiagnostics(call_uuid)
        self.diag.asterisk_uniqueid = context.get('asterisk_uniqueid')
        self.diag.direction = context.get('direction', 'inbound')
        self.diag.session_found = bool(context)
        self.diag.tenant_resolved = bool(context.get('workspace_id'))
        self.diag.agent_resolved = bool(context.get('agent_id'))
        self.config = context.get('agent_config') or {}
        self.audio_queue = asyncio.Queue(maxsize=400)
        self.messages = []
        self.llm_tts_task = None
        self.tts_tasks = []
        self.tts_conn = None
        self.sarvam_tts_conn = None
        self.barge_in_event = asyncio.Event()
        self._state = 'idle'
        self.speaking_started_at = 0.0
        self.message_sequence = 0
        self.stt_task = None
        self.greeting_active = False     # True while initial greeting is playing
        self.greeting_protected = False  # True during initial greeting playback to guard against barge-in
        self.generation_id = 0           # Incremented on turn start/barge-in to invalidate stale audio
        self.last_audio_energy = 0.0     # Running RMS energy of incoming PCM frames
        self._rms_history = deque()      # (monotonic_ts, rms) over last 500ms for barge-in logging
        self.turn_state = 'LISTENING'    # State machine: LISTENING -> POSSIBLE_END -> COMMITTED
        self.accumulated_transcript = ""
        self.turn_commit_task = None
        self._pending_interim_text = ""
        self._interim_commit_task = None
        self._last_interim_committed_text = ""
        self._last_interim_committed_mono = 0.0
        self.first_final_time = 0.0
        self.turn_commit_timestamp = 0.0
        self.t_speech_final = 0.0
        self.t_last_caller_speech = 0.0
        self._silence_watchdog_task = None
        self._silence_caller_spoke_mono = 0.0
        self._silence_timeout_s = 3.0
        self._pending_hangup_task: Optional[asyncio.Task] = None
        self._pending_hangup_grace_s: float = voice_cfg.END_CALL_GRACE_PERIOD_S
        self._pending_hangup_paused: bool = False
        self._hangup_pause_rearm_task: Optional[asyncio.Task] = None
        self._end_call_reason: Optional[str] = None
        self.t_speech_final_mono = 0.0
        self.t_commit_mono = 0.0
        self.t_tts_first_byte_mono = 0.0
        self.t_first_frame_mono = 0.0
        self.tts_first_byte_time = 0.0
        self.first_audio_frame_time = 0.0
        self.last_commit_path = "unknown"
        self.llm_service = LLMService(openai_key=settings.openai_api_key)
        # Serialises all writer.write()+drain() calls across pipeline tasks.
        # Prevents interleaved packets if a new pipeline starts while an old
        # drain() is still in flight after barge-in cancellation.
        self._writer_lock = asyncio.Lock()

        import inspect
        filepath = inspect.getfile(inspect.currentframe())
        logger.info(
            f"[Startup Check] asterisk_audiosocket.py running from: {filepath}\n"
            f"  DISABLE_STREAMING_TTS={settings.DISABLE_STREAMING_TTS}\n"
            f"  STREAMING_TTS_MODE={settings.STREAMING_TTS_MODE}\n"
            f"  TTS_PREBUFFER_MS={settings.TTS_PREBUFFER_MS}\n"
            f"  MIN_AUDIO_CHUNKS_BEFORE_PLAYBACK={settings.MIN_AUDIO_CHUNKS_BEFORE_PLAYBACK}"
        )

    def is_speaking(self) -> bool:
        return self._state == 'speaking'

    def set_state(self, state: str) -> None:
        self._state = state

    def close_from_manager(self, call_uuid: str) -> None:
        """
        Callback triggered by CallSessionManager to close the session from outside.
        """
        logger.info(f'[AsteriskVoiceSession] close_from_manager called for {call_uuid}')
        try:
            self.writer.close()
        except Exception:
            pass

    async def _send_test_beep(self, freq_hz: float = 440.0, duration_s: float = 10.0, sample_rate: int = 8000) -> None:
        """
        Send a sine wave tone through AudioSocket to verify packet framing works.
        If caller hears this beep, AudioSocket write path is correct.
        If caller hears nothing, the problem is at the Asterisk AudioSocket app layer.
        """
        import math
        import struct
        num_samples = int(sample_rate * duration_s)
        amplitude = 16000  # 16-bit range is -32768..32767
        pcm_samples = bytearray()
        for i in range(num_samples):
            sample = int(amplitude * math.sin(2 * math.pi * freq_hz * i / sample_rate))
            pcm_samples.extend(struct.pack('<h', sample))  # little-endian signed 16-bit

        pcm_bytes = bytes(pcm_samples)
        logger.info(f'[TestBeep] Sending {freq_hz}Hz sine for {duration_s}s: {len(pcm_bytes)} bytes PCM')
        await self._send_pcm_8k_to_audiosocket(pcm_bytes)

    async def pre_warm_connections(self) -> None:
        """
        Pre-warms the connections to Deepgram/Sarvam TTS servers.
        """
        voice_id = self.config.get('voice_id') or 'aura-asteria-en'
        tts_provider = self.config.get('tts_provider') or 'deepgram'
        language = self.config.get('language') or 'hi-IN'

        routed_provider = route_tts('', tts_provider, language, voice_id)
        if routed_provider == 'sarvam':
            from app.api.v1.voice_ws import _map_sarvam_speaker
            speaker = _map_sarvam_speaker(voice_id, self.config.get('voice_gender'))
            speed = float(self.config.get('voice_speed') or 0.95)
            speed = max(0.5, min(2.0, speed))
            self.sarvam_tts_conn = WarmSarvamConnection(
                api_key=settings.sarvam_api_key or '',
                speaker=speaker,
                language='hi-IN',
                output_audio_codec='pcm_8k',  # Fix B: must match _synthesize_to_pcm_8k (8kHz direct)
                pace=speed
            )
            logger.info('[AsteriskVoiceSession] Pre-warming Sarvam TTS WS for telephony (8kHz direct)...')
            asyncio.create_task(self.sarvam_tts_conn.connect())
            return
        else:
            from app.api.v1.voice_ws import _resolve_deepgram_voice
            dg_voice = _resolve_deepgram_voice(voice_id, self.config.get('voice_gender'))
            self.tts_conn = WarmTTSConnection(
                api_key=settings.deepgram_api_key or '',
                voice_id=dg_voice,
                encoding='linear16',
                sample_rate=8000
            )
            logger.info('[AsteriskVoiceSession] Pre-warming Deepgram TTS WS for telephony (8kHz)...')
            asyncio.create_task(self.tts_conn.connect())
            return

    async def cancel_llm_tts(self) -> None:
        """
        Cancels any ongoing LLM or TTS tasks (Interruption/Barge-in).
        """
        self.generation_id += 1  # Invalidate all in-flight workers, buffers, and audio
        logger.info(f'[AsteriskVoiceSession] Cancelling response tasks for call {self.call_uuid} (gen={self.generation_id})')
        if self.llm_tts_task and not self.llm_tts_task.done():
            self.llm_tts_task.cancel()
            try:
                await self.llm_tts_task
            except asyncio.CancelledError:
                pass
            except Exception as e:
                logger.error(f'[Pipeline] Error awaiting cancelled task: {e}')

        for task in self.tts_tasks:
            if not task.done():
                task.cancel()

        self.tts_tasks = []

        if self.tts_conn:
            await self.tts_conn.cancel()

        if self.sarvam_tts_conn:
            self.sarvam_tts_conn.ensure_connected_soon()

        # Lock barrier: if the cancelled task was mid write+drain when it got
        # the CancelledError, that write+drain holds _writer_lock. Acquiring
        # and immediately releasing here blocks until that lock is fully
        # released — guaranteeing the socket buffer has settled before the
        # caller spins up a new pipeline task that writes fresh frames.
        async with self._writer_lock:
            pass

        self.barge_in_event.clear()
        self._state = 'idle'
        self.speaking_started_at = 0.0

    def _build_system_prompt(self) -> str:
        base = (self.config.get('agent_system_prompt') or self.config.get('system_prompt') or 'You are a helpful voice assistant.').strip()
        kb = (self.config.get('knowledge_base') or '').strip()
        voice_id = self.config.get('voice_id')
        voice_gender = self.config.get('voice_gender')

        from app.utils.post_processor import detect_voice_gender
        if voice_gender:
            gender = voice_gender.lower()
        else:
            gender = detect_voice_gender(voice_id)

        # Determine language (Hinglish/English vs pure Hindi)
        language = (self.config.get('language') or 'en-US').lower()
        is_hindi = language.startswith('hi') or (self.config.get('tts_provider') == 'sarvam')

        from app.api.v1.voice_ws import _get_male_persona_block, _get_female_persona_block
        if '--- Voice Agent Persona ---' in base:
            parts = base.split('--- Voice Agent Persona ---')
            header = parts[0].strip()
            persona_block = _get_male_persona_block() if gender == 'male' else _get_female_persona_block()
            base = f"{header}\n\n{persona_block}"
        else:
            # Fallback override if the block is not structured
            if is_hindi:
                if gender == 'male':
                    base += "\n\nOVERRIDE: You are a male Indian voice assistant. Speak in natural Hinglish (mix of Hindi and English), using male grammar: 'kar sakta hoon', 'samajh gaya', 'bata deta hoon'. Do NOT use female phrases or pure formal Hindi."
                else:
                    base += "\n\nOVERRIDE: You are a female Indian voice assistant. Speak in natural Hinglish (mix of Hindi and English), using female grammar: 'kar sakti hoon', 'samajh gayi', 'bata deti hoon'. Do NOT use male phrases or pure formal Hindi."
            else:
                if gender == 'male':
                    base += "\n\nOVERRIDE: You are a male Indian voice assistant. Use male Hinglish grammar rules: 'sakta hoon', 'gaya', 'leta hoon', 'deta hoon'. Do NOT use female phrases."
                else:
                    base += "\n\nOVERRIDE: You are a female Indian voice assistant. Use female Hinglish grammar rules: 'sakti hoon', 'gayi', 'leti hoon', 'deti hoon'. Do NOT use male phrases."

        # Strict phone/voice rules: maximum 20 words per reply, first sentence under 12 words
        anti_repeat_rule = (
            "Never repeat a question you already asked or re-ask details (such as the caller's name, "
            "business, or requirement) already given or asked in the conversation history; always move the conversation forward. "
        )
        if is_hindi:
            voice_prefix = (
                "You are a real-time voice assistant on a phone call. You MUST speak in natural, conversational Hinglish "
                "(everyday spoken Hindi mixed with common English words like website, ads, plan, price, demo, call — NOT pure/formal Hindi). "
                "Maximum 20 words per reply. First sentence under 12 words. One idea per reply. "
                + anti_repeat_rule +
                "Never read lists or full price tables unless the caller asks; summarize and offer details. "
                "Keep replies brief, direct, and conversational. "
                "When the caller clearly says goodbye or confirms they need nothing else, give a brief warm goodbye and append [END_CALL] at the very end."
            )
        else:
            voice_prefix = (
                "You are a real-time voice assistant on a phone call. You MUST answer in short Hinglish. "
                "Maximum 20 words per reply. First sentence under 12 words. One idea per reply. "
                + anti_repeat_rule +
                "Never read lists or full price tables unless the caller asks; summarize and offer details. "
                "Use natural spoken language. Never generate paragraphs for voice calls. "
                "Keep replies brief, direct, and conversational. "
                "When the caller clearly says goodbye or confirms they need nothing else, give a brief warm goodbye and append [END_CALL] at the very end."
            )

        full = f"{voice_prefix}\n\n{base}"
        if kb:
            full += f"\n\nKnowledge base:\n{kb}"
        return full

    async def trigger_initial_greeting(self) -> None:
        """
        Plays pre-synthesized greeting PCM immediately from cache if available,
        starting speech in <50ms without waiting for LLM or TTS.
        Falls back to pipeline on cache miss and populates cache.
        """
        if getattr(self, "greeting_played", False) or getattr(self, "greeting_active", False):
            logger.info(f'[AsteriskVoiceSession] Greeting already played/active for call {self.call_uuid}, skipping duplicate trigger')
            return

        logger.info(f'[AsteriskVoiceSession] Triggering initial greeting for call {self.call_uuid}')
        if self.diag:
            self.diag.greeting_triggered = True
            self.diag.t_greeting_start_ms = (time.monotonic() - self.diag.t_start) * 1000
        agent_id = self.config.get('agent_id') or self.context.get('agent_id') or 'default'
        voice_id = self.config.get('voice_id') or 'default'
        language = (self.config.get('language') or 'hi-IN').lower()

        # Fixed greeting text if configured on agent, otherwise default standard greeting
        greeting_text = (self.config.get('first_message') or self.config.get('greeting') or '').strip()
        if not greeting_text:
            if language.startswith('hi'):
                greeting_text = "Namaste! MetaBull Universe mein aapka swagat hai. Main aapki kya madad kar sakti hoon?"
            else:
                greeting_text = "Hello! Welcome to MetaBull Universe. How can I assist you today?"

        text_hash = hashlib.sha256(greeting_text.encode('utf-8')).hexdigest()[:16]
        cache_key = (agent_id, voice_id, language, text_hash)

        if cache_key in _GREETING_CACHE:
            pcm_8k = _GREETING_CACHE[cache_key]
            _GREETING_CACHE.move_to_end(cache_key)
            logger.info(f"[Greeting] Cache HIT for key {cache_key} ({len(pcm_8k)} bytes) - starting instant playback")
            self.llm_tts_task = asyncio.create_task(self._play_cached_greeting(pcm_8k, greeting_text))
        else:
            logger.info(f"[Greeting] Cache MISS for key {cache_key} - synthesizing and caching")
            async def _synth_and_cache():
                try:
                    pcm_8k = await self._synthesize_to_pcm_8k(greeting_text, 0)
                    if pcm_8k:
                        _GREETING_CACHE[cache_key] = pcm_8k
                        if len(_GREETING_CACHE) > _GREETING_CACHE_MAX_SIZE:
                            _GREETING_CACHE.popitem(last=False)
                        logger.info(f"[Greeting] Cached {len(pcm_8k)} bytes for {cache_key}")
                        await self._play_cached_greeting(pcm_8k, greeting_text)
                    else:
                        await self.run_llm_tts_pipeline('', is_greeting=True)
                except Exception as e:
                    logger.error(f"[Greeting] Synthesis fallback error: {e}")
                    await self.run_llm_tts_pipeline('', is_greeting=True)

            self.llm_tts_task = asyncio.create_task(_synth_and_cache())

    async def _play_cached_greeting(self, pcm_8k: bytes, greeting_text: str) -> None:
        """Plays raw 8kHz PCM directly through the AudioSocket writer with absolute deadline pacing."""
        self.generation_id += 1
        current_gen = self.generation_id
        self.set_state('speaking')
        self.speaking_started_at = time.time()
        self.greeting_active = True
        self.greeting_protected = True

        offset = 0
        total_bytes = len(pcm_8k)
        if self.diag:
            self.diag.pcm_output_bytes = total_bytes
        next_send_time = time.monotonic()
        logger.info(f"[Greeting] Playing cached greeting ({total_bytes} bytes, ~{int(total_bytes/16)}ms) for call {self.call_uuid}")

        try:
            while offset < total_bytes and not self.barge_in_event.is_set():
                if self.generation_id != current_gen:
                    break
                chunk = _pad_pcm_frame_320(pcm_8k[offset:offset+320])
                offset += 320

                if self.writer.is_closing():
                    if self.diag:
                        self.diag.socket_close_reason = "writer_closing_during_greeting"
                    break

                packet = bytes([0x10]) + len(chunk).to_bytes(2, "big") + chunk
                async with self._writer_lock:
                    self.writer.write(packet)
                    if self.diag:
                        self.diag.audiosocket_frames_written += 1
                        self.diag.audiosocket_bytes_written += len(chunk)
                        self.diag.last_successful_write_time = time.monotonic()
                        if self.diag.t_first_audiosocket_write_ms is None:
                            self.diag.t_first_audiosocket_write_ms = (time.monotonic() - self.diag.t_start) * 1000

                    if offset % (320 * 10) == 0 or offset >= total_bytes:
                        try:
                            await self.writer.drain()
                        except Exception as e:
                            logger.error(f"[Greeting] Drain error: {e}")
                            if self.diag:
                                self.diag.socket_close_reason = f"drain_error_{e}"
                            break

                next_send_time += 0.020
                now = time.monotonic()
                behind = now - next_send_time
                if behind > 0.100:
                    next_send_time = now
                elif behind < 0:
                    await asyncio.sleep(-behind)

            self.messages.append({'role': 'assistant', 'content': greeting_text})
        finally:
            self.greeting_active = False
            self.greeting_protected = False
            self.greeting_played = True
            self.set_state('idle')
            logger.info(f"[Greeting] Initial greeting finished for call {self.call_uuid}")

    async def send_audio(self, audio_data: bytes, pcm_already_8khz: bool = False) -> None:
        """
        Normalizes and streams audio bytes back to Asterisk via TCP AudioSocket.
        Input may be raw PCM at any sample rate - always resampled to 8kHz 16-bit mono.
        If pcm_already_8khz=True, skip conversion (data already at 8kHz 16-bit mono).
        """
        if not audio_data:
            return

        start_time = time.time()

        # --- Diagnostic: log raw chunk info ---
        raw_len = len(audio_data)
        first_bytes_hex = audio_data[:32].hex()
        is_wav = audio_data.startswith(b'RIFF') and b'WAVE' in audio_data[:16]
        is_mp3 = audio_data.startswith(b'\xff\xfb') or audio_data.startswith(b'ID3')
        detected_fmt = 'wav' if is_wav else ('mp3' if is_mp3 else 'pcm')
        logger.info(
            f'[Audio] raw input: fmt={detected_fmt}, bytes={raw_len}, '
            f'already_8khz={pcm_already_8khz}, first32={first_bytes_hex}'
        )

        # --- Convert to 8kHz 16-bit mono PCM ---
        if pcm_already_8khz:
            pcm_8k = audio_data
        else:
            pcm_8k = ensure_pcm16_mono_8khz(audio_data)
        if not pcm_8k:
            logger.error('[Audio] ensure_pcm16_mono_8khz returned empty bytes - dropping chunk')
            return

        logger.info(f'[Audio] converted pcm: bytes={len(pcm_8k)}, rate=8000, mono=True, sample_width=2')
        await self._send_pcm_8k_to_audiosocket(pcm_8k)

    async def _send_pcm_8k_to_audiosocket(self, pcm_bytes: bytes) -> None:
        """
        Sends raw 8kHz 16-bit mono little-endian PCM bytes over AudioSocket.
        Splits into 320-byte chunks (20ms payload) and builds packet format:
        1 byte packet type (0x10), 2 bytes payload length (big-endian), payload PCM.
        Paces transmission using asyncio.sleep(0.02) to match real-time playback.
        """
        if not pcm_bytes:
            return

        if self.diag:
            self.diag.pcm_output_bytes += len(pcm_bytes)

        start_time = time.time()
        chunks = chunk_pcm_for_telephony(pcm_bytes, chunk_size=320)
        chunk_num = 0
        offset = 0
        write_errors = 0
        total_chunks = len(chunks)

        for chunk in chunks:
            if self.writer.is_closing():
                logger.info(f'[AudioSocket] Writer closed mid-playback at chunk {chunk_num}')
                if self.diag:
                    self.diag.socket_close_reason = "writer_closing_during_playback"
                break
            packet = bytes([0x10]) + len(chunk).to_bytes(2, "big") + chunk
            async with self._writer_lock:
                self.writer.write(packet)
                if self.diag:
                    self.diag.audiosocket_frames_written += 1
                    self.diag.audiosocket_bytes_written += len(chunk)
                    self.diag.last_successful_write_time = time.monotonic()
                    if self.diag.t_first_audiosocket_write_ms is None:
                        self.diag.t_first_audiosocket_write_ms = (time.monotonic() - self.diag.t_start) * 1000

                if chunk_num % 10 == 0 or chunk_num == total_chunks - 1:
                    try:
                        await self.writer.drain()
                    except Exception as e:
                        write_errors += 1
                        logger.error(f'[AudioSocket] Drain error at chunk {chunk_num}: {e}')
                        if self.diag:
                            self.diag.socket_close_reason = f"drain_error_{e}"
                        break
            
            chunk_num += 1
            if logger.isEnabledFor(logging.DEBUG):
                logger.debug(
                    f'[AudioSocket] sending chunk {chunk_num} payload={len(chunk)} '
                    f'packet={len(packet)}'
                )
            offset += len(chunk)
            await asyncio.sleep(0.02)

        duration_ms = int((time.time() - start_time) * 1000)
        logger.info(f'[AudioSocket] playback send complete: total_pcm_bytes={offset}, chunks={chunk_num}')

        diagnostics.record_audio_send(
            status='success' if write_errors == 0 else 'error',
            chunks_sent=chunk_num,
            bytes_sent=offset,
            duration_ms=duration_ms
        )
        diagnostics.update_session_state(
            self.call_uuid,
            state=self._state,
            audio_sent=offset
        )

    async def _get_tts_conn(self, provider: str):
        """
        Lazily creates and connects the warm TTS connection for the given provider.
        Shared between streaming generator, pre-warm, and fallback synthesis.
        """
        if provider == 'sarvam':
            if self.sarvam_tts_conn is None:
                from app.api.v1.voice_ws import _map_sarvam_speaker
                speaker = _map_sarvam_speaker(self.config.get('voice_id'), self.config.get('voice_gender'))
                speed = float(self.config.get('voice_speed') or 0.95)
                speed = max(0.5, min(2.0, speed))
                self.sarvam_tts_conn = WarmSarvamConnection(
                    api_key=settings.sarvam_api_key or '',
                    speaker=speaker,
                    language='hi-IN',
                    output_audio_codec='pcm_8k',
                    pace=speed
                )
                logger.info('[TTS] Sarvam WS created at 8kHz (lazy init, no resample needed)')
                await self.sarvam_tts_conn.connect()
            elif self.sarvam_tts_conn._ws is None or self.sarvam_tts_conn._ws.state != websockets.State.OPEN:
                await self.sarvam_tts_conn.connect()
            return self.sarvam_tts_conn
        else:
            if self.tts_conn is None:
                from app.api.v1.voice_ws import _resolve_deepgram_voice
                dg_voice = _resolve_deepgram_voice(self.config.get('voice_id'), self.config.get('voice_gender'))
                self.tts_conn = WarmTTSConnection(
                    api_key=settings.deepgram_api_key or '',
                    voice_id=dg_voice,
                    encoding='linear16',
                    sample_rate=8000
                )
                logger.info('[TTS] Deepgram WS created (lazy init)')
                await self.tts_conn.connect()
            elif self.tts_conn._ws is None or self.tts_conn._ws.state != websockets.State.OPEN:
                await self.tts_conn.connect()
            return self.tts_conn

    async def _synthesize_sarvam_rest_pcm_8k(self, text: str) -> bytes:
        """Synthesize 8kHz PCM via Sarvam REST using the session's configured Sarvam voice and pace."""
        from app.api.v1.voice_ws import _map_sarvam_speaker
        speaker = _map_sarvam_speaker(self.config.get('voice_id'), self.config.get('voice_gender'))
        speed = float(self.config.get('voice_speed') or 0.95)
        speed = max(0.5, min(2.0, speed))
        rest_svc = SarvamTTSService(api_key=settings.sarvam_api_key or '')
        try:
            return await rest_svc.convert_text_to_speech(
                text=text,
                speaker=speaker,
                language=self.config.get('language') or 'hi-IN',
                output_audio_codec='pcm_8k',
                pace=speed,
                allow_deepgram_fallback=False,
                timeout_s=5.0,
            )
        finally:
            await rest_svc.close()

    async def _stream_tts_pcm_8k(self, text: str, idx: int) -> AsyncGenerator[bytes, None]:
        """
        Yields raw 8kHz 16-bit mono PCM chunks as they arrive from the TTS provider.
        Strips WAV/RIFF headers from any chunk beginning with b'RIFF'.
        Records time to first TTS byte.
        """
        from app.utils.post_processor import apply_hinglish_post_processing
        v_gender = self.config.get('voice_gender') or self.config.get('voice_id') or 'female'
        text = apply_hinglish_post_processing(text, v_gender)

        routed_provider = route_tts(
            text,
            self.config.get('tts_provider'),
            self.config.get('language'),
            self.config.get('voice_id')
        )
        logger.info(f'[TTS Stream] chunk #{idx} provider={routed_provider} text="{text[:60]}"')
        start_t = time.time()
        first_byte_yielded = False
        bytes_yielded = 0

        try:
            conn = await self._get_tts_conn(routed_provider)
            async for chunk in conn.speak(text):
                if not chunk:
                    continue
                # Strip WAV/RIFF header if chunk starts with RIFF
                if chunk.startswith(b'RIFF') and b'WAVE' in chunk[:16]:
                    logger.info('[TTS Stream] Chunk starts with RIFF - stripping WAV header')
                    data_idx = chunk.find(b'data')
                    chunk = chunk[data_idx + 8:] if data_idx != -1 else chunk[44:]
                    if not chunk:
                        continue

                if not first_byte_yielded:
                    first_byte_yielded = True
                    ttfb_ms = int((time.time() - start_t) * 1000)
                    if not self.tts_first_byte_time:
                        self.tts_first_byte_time = time.time()
                    if not self.t_tts_first_byte_mono:
                        self.t_tts_first_byte_mono = time.monotonic()
                    logger.info(f'[TTS Stream] Chunk #{idx} TTFB (first byte): {ttfb_ms}ms')

                bytes_yielded += len(chunk)
                self._record_diag_tts_chunk(len(chunk))
                yield chunk
            if self.diag and bytes_yielded > 0:
                self.diag.tts_completed = True
            duration_ms = int((time.time() - start_t) * 1000)
            logger.info(f'[TTS Stream] Chunk #{idx} completed in {duration_ms}ms (yielded {bytes_yielded} bytes)')
            diagnostics.record_tts_generation(
                status='success', provider=routed_provider,
                duration_ms=duration_ms, output_bytes=bytes_yielded, text=text
            )
        except Exception as e:
            if routed_provider == 'sarvam':
                if first_byte_yielded or bytes_yielded > 0:
                    logger.warning(
                        f'[TTS Stream] Sarvam WS failed mid-sentence after {bytes_yielded} bytes ({e}); '
                        f'skipping REST fallback to avoid repeating audio'
                    )
                    diagnostics.record_tts_generation(
                        status='error', provider=routed_provider,
                        duration_ms=int((time.time() - start_t) * 1000),
                        output_bytes=bytes_yielded, text=text, error_message=str(e)
                    )
                    raise
                logger.warning(f'[TTS Stream] Sarvam WS failed ({e}), retrying via Sarvam REST with same voice')
                try:
                    rest_pcm = await self._synthesize_sarvam_rest_pcm_8k(text)
                    if rest_pcm:
                        if not first_byte_yielded:
                            first_byte_yielded = True
                            ttfb_ms = int((time.time() - start_t) * 1000)
                            if not self.tts_first_byte_time:
                                self.tts_first_byte_time = time.time()
                            if not self.t_tts_first_byte_mono:
                                self.t_tts_first_byte_mono = time.monotonic()
                            logger.info(f'[TTS Stream] Chunk #{idx} Sarvam REST fallback TTFB: {ttfb_ms}ms')
                        bytes_yielded += len(rest_pcm)
                        self._record_diag_tts_chunk(len(rest_pcm))
                        if self.diag:
                            self.diag.tts_completed = True
                        yield rest_pcm
                        duration_ms = int((time.time() - start_t) * 1000)
                        diagnostics.record_tts_generation(
                            status='success', provider=routed_provider,
                            duration_ms=duration_ms, output_bytes=bytes_yielded, text=text
                        )
                        return
                    raise RuntimeError("Sarvam REST returned empty PCM")
                except Exception as rest_err:
                    logger.error(f'[TTS Stream] Sarvam REST fallback also failed: {rest_err}')
                    diagnostics.record_tts_generation(
                        status='error', provider=routed_provider,
                        duration_ms=int((time.time() - start_t) * 1000),
                        output_bytes=bytes_yielded, text=text, error_message=str(rest_err)
                    )
                    raise
            logger.error(f'[TTS Stream] Chunk #{idx} error: {e}', exc_info=True)
            diagnostics.record_tts_generation(
                status='error', provider=routed_provider,
                duration_ms=int((time.time() - start_t) * 1000),
                output_bytes=bytes_yielded, text=text, error_message=str(e)
            )
            raise

    async def _synthesize_to_pcm_8k(self, text: str, chunk_idx: int) -> bytes:
        """
        Synthesize text to 8kHz 16-bit mono PCM using whichever TTS provider
        is configured. Returns empty bytes on failure.
        """
        routed_provider = 'unknown'
        start = time.time()
        try:
            from app.utils.post_processor import apply_hinglish_post_processing
            v_gender = self.config.get('voice_gender') or self.config.get('voice_id') or 'female'
            text = apply_hinglish_post_processing(text, v_gender)

            routed_provider = route_tts(
                text,
                self.config.get('tts_provider'),
                self.config.get('language'),
                self.config.get('voice_id')
            )
            logger.info(f'[TTS] chunk #{chunk_idx} provider={routed_provider}')

            pcm_8k = b''
            if routed_provider == 'sarvam':
                try:
                    conn = await self._get_tts_conn('sarvam')
                    logger.info(f'[TTS] Sarvam speak() -> "{text[:80]}"')
                    raw_chunks: list[bytes] = []
                    async for audio_chunk in conn.speak(text):
                        if audio_chunk:
                            raw_chunks.append(audio_chunk)

                    if raw_chunks:
                        pcm_8k = b''.join(raw_chunks)
                        # Strip WAV header if Sarvam returned WAV instead of raw PCM
                        if pcm_8k.startswith(b'RIFF') and b'WAVE' in pcm_8k[:16]:
                            logger.info('[TTS] Sarvam returned WAV - stripping RIFF header')
                            data_idx = pcm_8k.find(b'data')
                            pcm_8k = pcm_8k[data_idx + 8:] if data_idx != -1 else pcm_8k[44:]
                        logger.info(f'[TTS] Sarvam raw 8kHz: bytes={len(pcm_8k)}')
                    else:
                        logger.warning(f'[TTS] Sarvam WS returned zero bytes for chunk #{chunk_idx}, retrying via Sarvam REST')
                except Exception as sarvam_err:
                    logger.warning(f'[TTS] Sarvam WS synthesis failed ({sarvam_err}), retrying via Sarvam REST with same voice')
                    pcm_8k = b''

                if not pcm_8k:
                    pcm_8k = await self._synthesize_sarvam_rest_pcm_8k(text)

            if routed_provider != 'sarvam' and not pcm_8k:
                # Deepgram streams 8kHz 16-bit linear PCM directly
                try:
                    conn = await self._get_tts_conn('deepgram')
                    logger.info(f'[TTS] Deepgram speak() -> "{text[:80]}"')
                    dg_chunks: list[bytes] = []
                    async for audio_chunk in conn.speak(text):
                        if audio_chunk:
                            dg_chunks.append(audio_chunk)

                    pcm_8k = b''.join(dg_chunks)
                    logger.info(f'[TTS] Deepgram raw: bytes={len(pcm_8k)}')
                except Exception as dg_err:
                    logger.error(f'[TTS] Deepgram synthesis failed: {dg_err}')
                    return b''

            ms = int((time.time() - start) * 1000)
            if self.diag:
                self.diag.tts_completed = True
                self._record_diag_tts_chunk(len(pcm_8k))
            logger.info(
                f'[TTS] chunk #{chunk_idx} synthesized in {ms}ms, pcm_8k_bytes={len(pcm_8k)}, '
                f'rate=8000, mono=True, sample_width=2'
            )
            diagnostics.record_tts_generation(
                status='success', provider=routed_provider,
                duration_ms=ms, output_bytes=len(pcm_8k), text=text
            )
            return pcm_8k

        except Exception as e:
            logger.error(
                f'[TTS] chunk #{chunk_idx} FAILED: {type(e).__name__}: {e}\n{traceback.format_exc()}'
            )
            diagnostics.record_tts_generation(
                status='error', provider=routed_provider,
                duration_ms=int((time.time() - start) * 1000),
                output_bytes=0, text=text, error_message=str(e)
            )
            return b''

    async def run_llm_tts_pipeline(self, transcript: str, is_greeting: bool = False) -> None:
        """
        Processes the AI pipeline: LLM stream -> TTS -> PCM resample -> AudioSocket.
        """
        self.generation_id += 1
        current_gen = self.generation_id
        pipeline_start = time.time()
        t_pipeline_mono = time.monotonic()
        t_eos_mono = getattr(self, 't_last_caller_speech', 0.0)
        t_sf_mono = getattr(self, 't_speech_final_mono', 0.0)
        t_commit_mono = getattr(self, 't_commit_mono', 0.0) or t_pipeline_mono
        commit_path = "greeting" if is_greeting else getattr(self, 'last_commit_path', 'unknown')
        self.t_last_caller_speech = 0.0
        self.t_speech_final = 0.0
        self.t_speech_final_mono = 0.0
        self.t_tts_first_byte_mono = 0.0
        self.t_first_frame_mono = 0.0
        self.tts_first_byte_time = 0.0
        self.first_audio_frame_time = 0.0
        t_llm_first_token_mono = 0.0
        pipeline_type = 'greeting' if is_greeting else 'response'
        logger.info(f'[Pipeline] STARTED {pipeline_type.upper()} for call {self.call_uuid} (gen={current_gen})')

        self.set_state('processing')
        self.barge_in_event.clear()
        if is_greeting:
            self.greeting_active = True
            self.greeting_protected = True

        if not is_greeting and transcript.strip():
            user_seq = self.message_sequence + 1
            assistant_seq = self.message_sequence + 2
            self.message_sequence = assistant_seq
        else:
            user_seq = None
            assistant_seq = self.message_sequence + 1
            self.message_sequence = assistant_seq

        if not is_greeting and transcript.strip():
            self.messages.append({'role': 'user', 'content': transcript})
            logger.info(f'[Pipeline] User transcript: "{transcript[:120]}"')
            if user_seq:
                try:
                    def _insert_user_msg(seq: int):
                        db = get_supabase_client()
                        db.table('call_messages').insert({
                            'call_id': self.call_uuid,
                            'role': 'user',
                            'content': transcript,
                            'sequence_number': seq,
                            'started_at': datetime.now(timezone.utc).isoformat()
                        }).execute()
                    asyncio.create_task(asyncio.to_thread(_insert_user_msg, user_seq))
                except Exception as e:
                    logger.error(f'Failed to log user message: {e}')

        if is_greeting:
            language = self.config.get('language') or 'hi-IN'
            prompt_instruction = 'Generate a short, friendly, conversational welcome greeting for the caller to start the call.'
            if language.lower().startswith('hi'):
                prompt_instruction += ' Speak in Roman Hinglish (mix of Hindi/English).'
            else:
                prompt_instruction += ' Speak in English.'
            compressed_history = [{'role': 'user', 'content': prompt_instruction}]
            logger.info(f'[Pipeline] Greeting prompt language: {language}')
        else:
            history_limit = max(10, int(getattr(settings, 'max_message_history_size', 50) or 50))
            compressed_history = self.messages[-history_limit:]

        # --- If diagnostic beep mode is ON, bypass TTS entirely ---
        if settings.asterisk_test_beep_on_connect:
            logger.info('[Pipeline] ASTERISK_TEST_BEEP=true - bypassing TTS, sending 440Hz sine')
            await self._send_test_beep()
            self.set_state('idle')
            if is_greeting:
                self.greeting_active = False
                self.greeting_protected = False
            return

        pipeline_started_at_iso = datetime.now(timezone.utc).isoformat()

        def _insert_assist_msg(
            seq: int,
            response_text: str,
            model_name: str,
            started_at_iso: str,
            llm_first_token_ms: Optional[int] = None,
            tts_first_byte_ms: Optional[int] = None,
            first_audio_ms: Optional[int] = None,
            total_playback_ms: Optional[int] = None
        ):
            """DB write - runs in a thread, records start time at pipeline trigger and turn latency metrics."""
            global _CALL_MESSAGES_HAS_LATENCY_COLS
            try:
                db = get_supabase_client()
                base_payload = {
                    'call_id': self.call_uuid,
                    'role': 'assistant',
                    'content': response_text,
                    'sequence_number': seq,
                    'started_at': started_at_iso,
                    'model_used': model_name
                }
                if total_playback_ms is not None:
                    base_payload['duration_ms'] = total_playback_ms

                if _CALL_MESSAGES_HAS_LATENCY_COLS is False:
                    db.table('call_messages').insert(base_payload).execute()
                    return

                payload = dict(base_payload)
                if llm_first_token_ms is not None:
                    payload['llm_first_token_ms'] = llm_first_token_ms
                if tts_first_byte_ms is not None:
                    payload['tts_first_byte_ms'] = tts_first_byte_ms
                if first_audio_ms is not None:
                    payload['first_audio_ms'] = first_audio_ms
                if total_playback_ms is not None:
                    payload['total_playback_ms'] = total_playback_ms

                try:
                    db.table('call_messages').insert(payload).execute()
                except Exception as col_err:
                    err_body = getattr(col_err, 'message', None) or str(col_err)
                    if payload != base_payload:
                        logger.warning(
                            f'[Pipeline] call_messages insert returned error ({err_body}); '
                            f'falling back to base payload without optional latency columns'
                        )
                        if 'PGRST204' in err_body or 'column' in err_body.lower():
                            _CALL_MESSAGES_HAS_LATENCY_COLS = False
                        db.table('call_messages').insert(base_payload).execute()
                    else:
                        raise
            except Exception as db_err:
                logger.error(f'[Pipeline] Failed to persist assistant message: {db_err}')

        def ends_with_punctuation(w: str) -> bool:
            return len(w) > 0 and w[-1] in ('.', '!', '?', '\u0964')

        # ----------------------------------------------------------------
        # Collect ALL text chunks from LLM first, then synthesize in order.
        # This eliminates the queue race condition where stream_finished_event
        # could fire before playback_worker has registered chunk_queues[0].
        # ----------------------------------------------------------------
        llm = self.llm_service
        model = resolve_voice_llm_model(self.config.get('model'))
        logger.info(f'[Pipeline] OpenAI request -> model={model}, max_tokens={voice_cfg.OPENAI_MAX_OUTPUT_TOKENS}')

        assistant_appended = False
        full_response = ''
        try:
            first_token_logged = False
            llm_first_token_time = None

            if settings.DISABLE_STREAMING_TTS:
                logger.info(f'[Pipeline] MODE_USED=FULL_RESPONSE_TTS for call {self.call_uuid}')
                llm_stream = llm.generate_stream(
                    system_prompt=self._build_system_prompt(),
                    messages=compressed_history,
                    model=model,
                    temperature=0.7,
                    max_tokens=voice_cfg.OPENAI_MAX_OUTPUT_TOKENS
                )
                async for token in llm_stream:
                    if self.barge_in_event.is_set():
                        logger.info(f'[Pipeline] Barge-in during LLM stream for call {self.call_uuid}')
                        break
                    if not first_token_logged:
                        first_token_logged = True
                        llm_first_token_time = time.time()
                        t_llm_first_token_mono = time.monotonic()
                        logger.info(f'[Pipeline] LLM First Token Time: {int((llm_first_token_time - pipeline_start) * 1000)}ms')
                    full_response += token

                if not self.barge_in_event.is_set():
                    tts_call_count = 0
                    tts_call_count += 1
                    if tts_call_count > 1:
                        raise AssertionError('DISABLE_STREAMING_TTS is True but more than one TTS call happened!')

                    logger.info(f'[Pipeline] calling TTS: FULL_TEXT_LENGTH={len(full_response)}')
                    pcm_8k = await self._synthesize_to_pcm_8k(full_response, 0)
                    pcm_bytes = len(pcm_8k)
                    duration_ms = int(pcm_bytes / 16)

                    logger.info(
                        f'[Pipeline] TTS complete:\n'
                        f'  FULL_TEXT_LENGTH={len(full_response)}\n'
                        f'  TTS_CALL_COUNT={tts_call_count}\n'
                        f'  FULL_PCM_BYTES={pcm_bytes}\n'
                        f'  FULL_AUDIO_DURATION_MS={duration_ms}'
                    )

                    if getattr(settings, 'SAVE_DEBUG_WAV', False):
                        def _dump_wav_async(data: bytes):
                            import wave
                            try:
                                with wave.open('debug_full_response.wav', 'wb') as wav_file:
                                    wav_file.setnchannels(1)
                                    wav_file.setsampwidth(2)
                                    wav_file.setframerate(8000)
                                    wav_file.writeframes(data)
                                logger.info('[Pipeline] Saved WAV to debug_full_response.wav')
                            except Exception as wav_err:
                                logger.error(f'Failed to save WAV: {wav_err}')
                        asyncio.create_task(asyncio.to_thread(_dump_wav_async, pcm_8k))

                    offset = 0
                    frame_count = 0
                    underflow_count = 0

                    logger.info(f'[Pipeline] Playback Start [Playback Buffer Size: {pcm_bytes} bytes ({duration_ms}ms)]')
                    playback_start_t = time.time()
                    logger.info(f'[Pipeline] Playback Start: {int((playback_start_t - pipeline_start) * 1000)}ms')

                    # Absolute-deadline pacing: each frame must be sent at a fixed
                    # 20ms interval. Using monotonic clock avoids drift caused by
                    # the non-zero time that writer.drain() takes on each iteration.
                    next_send_time = time.monotonic()

                    while offset < pcm_bytes and not self.barge_in_event.is_set():
                        chunk = _pad_pcm_frame_320(pcm_8k[offset:offset+320])
                        offset += 320
                        frame_count += 1

                        if self._state != 'speaking':
                            self.set_state('speaking')
                            self.speaking_started_at = time.time()
                            logger.info(f'[Pipeline] Speaking started for call {self.call_uuid}')

                        if self.writer.is_closing():
                            logger.info(f'[AudioSocket] Writer closed mid-playback')
                            break

                        if frame_count == 1:
                            self.first_audio_frame_time = time.time()
                            self.t_first_frame_mono = time.monotonic()
                            self._disarm_silence_watchdog()

                        packet = bytes([0x10]) + len(chunk).to_bytes(2, 'big') + chunk
                        async with self._writer_lock:
                            self.writer.write(packet)
                            self._record_diag_frame_written(len(chunk))
                            if frame_count % 10 == 0 or offset >= pcm_bytes:
                                try:
                                    await self.writer.drain()
                                except Exception as e:
                                    logger.error(f'[AudioSocket] Drain error in flat playback: {e}')
                                    break

                        next_send_time += 0.02
                        remaining = next_send_time - time.monotonic()
                        if remaining > 0:
                            await asyncio.sleep(remaining)
                        else:
                            # We've fallen behind (drain took longer than 20ms).
                            # Resync deadline to now rather than burst-sending frames.
                            next_send_time = time.monotonic()

                    logger.info(
                        f'[Pipeline] Playback finished:\n'
                        f'  PLAYBACK_FRAME_COUNT={frame_count}\n'
                        f'  UNDERFLOW_COUNT={underflow_count}'
                    )

                self.set_state('idle')
                should_end_call = (not is_greeting) and detect_end_call_intent(full_response, transcript)
                full_response, _ = strip_end_call_tag(full_response)
                self.messages.append({'role': 'assistant', 'content': full_response})
                if should_end_call and not self.barge_in_event.is_set() and self.generation_id == current_gen:
                    self._schedule_graceful_hangup()
                elapsed = int((time.time() - pipeline_start) * 1000)
                logger.info(f'[Pipeline] COMPLETED {pipeline_type.upper()} in {elapsed}ms for call {self.call_uuid}')

                commit_delay_ms = int((t_commit_mono - t_sf_mono) * 1000) if (t_sf_mono > 0 and t_commit_mono >= t_sf_mono) else 0
                llm_tok_ms = int((llm_first_token_time - pipeline_start) * 1000) if llm_first_token_time else None
                first_sent_ms = int((first_sentence_ready_time - pipeline_start) * 1000) if first_sentence_ready_time else None
                tts_byte_ms = int((getattr(self, 'tts_first_byte_time', 0.0) - pipeline_start) * 1000) if getattr(self, 'tts_first_byte_time', 0.0) > 0 else None
                first_aud_ms = int((getattr(self, 'first_audio_frame_time', 0.0) - pipeline_start) * 1000) if getattr(self, 'first_audio_frame_time', 0.0) > 0 else None
                playback_dur_ms = int((time.time() - getattr(self, 'first_audio_frame_time', pipeline_start)) * 1000)

                def _delta_ms(t_end: float, t_start: float) -> Optional[int]:
                    return int((t_end - t_start) * 1000) if (t_end > 0 and t_start > 0 and t_end >= t_start) else None

                latency_turn = {
                    "event": "latency_turn",
                    "call_uuid": self.call_uuid,
                    "turn_id": assistant_seq,
                    "commit_path": commit_path,
                    "commit_delay_ms": commit_delay_ms,
                    "eos_to_speech_final_ms": _delta_ms(t_sf_mono, t_eos_mono),
                    "eos_to_commit_ms": _delta_ms(t_commit_mono, t_eos_mono),
                    "speech_final_to_commit_ms": _delta_ms(t_commit_mono, t_sf_mono),
                    "commit_to_llm_first_token_ms": _delta_ms(t_llm_first_token_mono, t_commit_mono),
                    "commit_to_tts_first_byte_ms": _delta_ms(self.t_tts_first_byte_mono, t_commit_mono),
                    "commit_to_first_frame_ms": _delta_ms(self.t_first_frame_mono, t_commit_mono),
                    "eos_to_first_frame_ms": _delta_ms(self.t_first_frame_mono, t_eos_mono),
                    "llm_first_token_ms": llm_tok_ms,
                    "first_sentence_ms": first_sent_ms,
                    "tts_first_byte_ms": tts_byte_ms,
                    "first_audio_ms": first_aud_ms,
                    "playback_ms": playback_dur_ms,
                    "total_turn_ms": elapsed
                }
                logger.info(f"[LatencyTurn] {json.dumps(latency_turn)}")
                try:
                    asyncio.create_task(
                        asyncio.to_thread(_insert_assist_msg, assistant_seq, full_response, model, pipeline_started_at_iso, llm_tok_ms if "llm_tok_ms" in locals() else None, tts_byte_ms if "tts_byte_ms" in locals() else None, first_aud_ms if "first_aud_ms" in locals() else None, playback_dur_ms if "playback_dur_ms" in locals() else None)
                    )
                except Exception as e:
                    logger.error(f'Failed to schedule assistant message DB write: {e}')
                return

            else:
                logger.info(f'[Pipeline] MODE_USED=STREAMING_TTS for call {self.call_uuid}')
                token_queue = asyncio.Queue()
                sentence_queue = asyncio.Queue()
                tts_done = asyncio.Event()

                # Shared State Variables
                full_response = ''
                first_token_logged = False
                llm_first_token_time = None
                first_sentence_ready_time = None
                is_first_chunk = True
                max_built_idx = -1
                sentences_tts_finished = 0

                playback_buffer = bytearray()
                playback_offset = 0

                # 1. LLM Reader Task
                async def llm_reader():
                    nonlocal first_token_logged, full_response, llm_first_token_time, t_llm_first_token_mono
                    tag_buf = ""
                    try:
                        llm_stream = llm.generate_stream(
                            system_prompt=self._build_system_prompt(),
                            messages=compressed_history,
                            model=model,
                            temperature=0.7,
                            max_tokens=voice_cfg.OPENAI_MAX_OUTPUT_TOKENS
                        )
                        async for token in llm_stream:
                            if self.barge_in_event.is_set():
                                logger.info(f'[Pipeline] Barge-in during LLM stream for call {self.call_uuid}')
                                break
                            if not first_token_logged:
                                first_token_logged = True
                                llm_first_token_time = time.time()
                                t_llm_first_token_mono = time.monotonic()
                                logger.info(f'[Pipeline] LLM First Token Time: {int((llm_first_token_time - pipeline_start) * 1000)}ms')

                            full_response += token
                            # Buffer potential split [END_CALL] tokens so the tag is never spoken aloud
                            combined = tag_buf + token
                            if _END_CALL_TAG_CANONICAL in combined.upper():
                                before, _, after = combined.partition("[")
                                if before:
                                    await token_queue.put(before)
                                cleaned_after, _ = strip_end_call_tag("[" + after)
                                if cleaned_after:
                                    await token_queue.put(cleaned_after)
                                tag_buf = ""
                            elif "[" in combined:
                                idx_br = combined.rfind("[")
                                tail = combined[idx_br:]
                                if _END_CALL_TAG_CANONICAL.startswith(tail.upper()):
                                    if idx_br > 0:
                                        await token_queue.put(combined[:idx_br])
                                    tag_buf = tail
                                else:
                                    await token_queue.put(combined)
                                    tag_buf = ""
                            else:
                                await token_queue.put(combined)
                                tag_buf = ""
                        if tag_buf:
                            cleaned_tail, _ = strip_end_call_tag(tag_buf)
                            if cleaned_tail:
                                await token_queue.put(cleaned_tail)
                    finally:
                        await token_queue.put(None)

                # 2. Sentence Builder Task
                async def speech_chunker():
                    nonlocal is_first_chunk, max_built_idx, first_sentence_ready_time
                    words_list = []
                    token_buffer = ""
                    sentence_idx = 0
                    first_token_arrival = None
                    timeout_extensions = 0

                    try:
                        while True:
                            # Apply TTS_CHUNK_TIMEOUT_MS for the FIRST chunk only
                            timeout = None
                            if is_first_chunk and first_token_arrival and len(words_list) >= 3:
                                elapsed_since_first = time.time() - first_token_arrival
                                target_s = (voice_cfg.TTS_CHUNK_TIMEOUT_MS / 1000.0) + (timeout_extensions * 0.15)
                                remaining = target_s - elapsed_since_first
                                timeout = max(0.01, remaining)

                            try:
                                if timeout is not None:
                                    token = await asyncio.wait_for(token_queue.get(), timeout=timeout)
                                else:
                                    token = await token_queue.get()
                            except asyncio.TimeoutError:
                                # Timeout triggered for first chunk: avoid splitting mid-phrase (e.g. "bata sakti / ho?")
                                if words_list and is_first_chunk:
                                    force_release = timeout_extensions >= 2
                                    chunk_text = pop_first_chunk_on_timeout(words_list, force=force_release)
                                    if chunk_text:
                                        if not first_sentence_ready_time:
                                            first_sentence_ready_time = time.time()
                                        logger.info(f"[Pipeline] First chunk timeout release ({len(chunk_text.split())} words): '{chunk_text}'")
                                        await sentence_queue.put((sentence_idx, chunk_text))
                                        max_built_idx = sentence_idx
                                        sentence_idx += 1
                                        is_first_chunk = False
                                    else:
                                        timeout_extensions += 1
                                continue

                            if token is None:
                                break

                            if first_token_arrival is None:
                                first_token_arrival = time.time()

                            token_buffer += token
                            temp_words = token_buffer.split()
                            if not token.endswith(' ') and temp_words:
                                completed_words = temp_words[:-1]
                                token_buffer = temp_words[-1]
                            else:
                                completed_words = temp_words
                                token_buffer = ''

                            for word in completed_words:
                                words_list.append(word)

                                chunk_text = pop_ready_speech_chunk(words_list, is_first_chunk)
                                if chunk_text:
                                    if not first_sentence_ready_time:
                                        first_sentence_ready_time = time.time()
                                    logger.info(f"[Pipeline] Sentence {sentence_idx} Ready: '{chunk_text[:50]}'")

                                    await sentence_queue.put((sentence_idx, chunk_text))
                                    max_built_idx = sentence_idx

                                    sentence_idx += 1
                                    is_first_chunk = False

                        if token_buffer.strip():
                            words_list.append(token_buffer.strip())

                        if words_list:
                            chunk_text = ' '.join(words_list)
                            if chunk_text.strip():
                                if not first_sentence_ready_time:
                                    first_sentence_ready_time = time.time()
                                logger.info(f"[Pipeline] Sentence {sentence_idx} Ready (Flush): '{chunk_text[:50]}'")
                                await sentence_queue.put((sentence_idx, chunk_text))
                                max_built_idx = sentence_idx
                                sentence_idx += 1
                    finally:
                        await sentence_queue.put(None)

                # 3. Single TTS Worker Task
                async def tts_worker():
                    nonlocal sentences_tts_finished
                    try:
                        while True:
                            item = await sentence_queue.get()
                            if item is None:
                                break

                            idx, text = item
                            if self.generation_id != current_gen or self.barge_in_event.is_set():
                                continue

                            clean_text = sanitize_text_for_tts(text)
                            if not clean_text:
                                continue

                            # High Water Mark buffering protection (> 3s audio buffered = 48000 bytes)
                            while len(playback_buffer) - playback_offset > 48000 and not self.barge_in_event.is_set() and self.generation_id == current_gen:
                                await asyncio.sleep(0.05)

                            if self.generation_id != current_gen or self.barge_in_event.is_set():
                                continue

                            try:
                                pcm_remainder = b""
                                async for pcm_chunk in self._stream_tts_pcm_8k(clean_text, idx):
                                    if self.generation_id != current_gen or self.barge_in_event.is_set():
                                        logger.info(f"[Pipeline] Aborting TTS stream chunk #{idx} due to gen mismatch or barge-in")
                                        break
                                    if pcm_remainder:
                                        pcm_chunk = pcm_remainder + pcm_chunk
                                        pcm_remainder = b""
                                    # Keep 16-bit PCM (2-byte) sample alignment to prevent byte-shift crackling
                                    if len(pcm_chunk) % 2 != 0:
                                        pcm_remainder = pcm_chunk[-1:]
                                        pcm_chunk = pcm_chunk[:-1]
                                    if pcm_chunk:
                                        playback_buffer.extend(pcm_chunk)
                                sentences_tts_finished += 1
                            except Exception as tts_err:
                                logger.error(f"[Pipeline] TTS error on sentence #{idx} ('{clean_text[:30]}'): {tts_err}")
                                continue
                    finally:
                        tts_done.set()

                # 4. Playback Task
                async def playback_worker():
                    nonlocal playback_offset, playback_buffer

                    # 200ms fast-start prebuffer (voice_cfg.TTS_PREBUFFER_MS)
                    prebuffer_bytes = int(8000 * 2 * (voice_cfg.TTS_PREBUFFER_MS / 1000.0))

                    # Prebuffer phase
                    while not self.barge_in_event.is_set() and self.generation_id == current_gen:
                        buffered_available = len(playback_buffer) - playback_offset
                        if buffered_available >= prebuffer_bytes or tts_done.is_set():
                            logger.info(f"[Pipeline] Playback Start [Buffer: {buffered_available} bytes (~{int(buffered_available/16)}ms)]")
                            break
                        await asyncio.sleep(0.01)

                    next_deadline = time.monotonic()
                    consecutive_underflows = 0
                    total_silence_injected = 0
                    frame_count = 0
                    was_in_underflow = False
                    first_frame_logged = False
                    last_sample = 0

                    while not self.barge_in_event.is_set() and self.generation_id == current_gen:
                        buffered_available = len(playback_buffer) - playback_offset

                        if buffered_available < 320:
                            if tts_done.is_set():
                                if buffered_available > 0:
                                    # Pad and play the final partial frame cleanly instead of truncating
                                    tail = bytes(playback_buffer[playback_offset:])
                                    playback_offset = len(playback_buffer)
                                    if len(tail) % 2 != 0:
                                        tail = tail[:-1]
                                    chunk = tail + b'\x00' * (320 - len(tail))
                                    if not self.writer.is_closing():
                                        packet = bytes([0x10]) + len(chunk).to_bytes(2, "big") + chunk
                                        async with self._writer_lock:
                                            self.writer.write(packet)
                                            self._record_diag_frame_written(len(chunk))
                                            await self.writer.drain()
                                logger.info(f"[Pipeline] Playback complete for call {self.call_uuid}")
                                break

                            consecutive_underflows += 1
                            total_silence_injected += 1
                            was_in_underflow = True

                            # Comfort silence (up to 20 frames = 400ms max per turn)
                            if total_silence_injected <= 20:
                                if consecutive_underflows == 1 and last_sample != 0:
                                    # Smoothly ramp down from last_sample to 0 over 40 samples (5ms) to prevent click/khad-khad
                                    ramp_samples = [
                                        int(last_sample * (1.0 - (i / 40.0))) if i < 40 else 0
                                        for i in range(160)
                                    ]
                                    chunk = struct.pack("<160h", *ramp_samples)
                                    last_sample = 0
                                else:
                                    chunk = b'\x00' * 320
                            else:
                                # Hard cap reached: wait for buffer to replenish
                                await asyncio.sleep(0.01)
                                next_deadline = time.monotonic()
                                continue
                        else:
                            consecutive_underflows = 0
                            chunk = bytes(playback_buffer[playback_offset:playback_offset+320])
                            playback_offset += 320

                            # Apply 5ms fade-in if resuming from silence to eliminate clicks
                            if was_in_underflow:
                                chunk = apply_pcm_fade_in(chunk, fade_samples=40)
                                was_in_underflow = False
                            last_sample = struct.unpack_from("<h", chunk, 318)[0]

                        if self._state != 'speaking':
                            self.set_state('speaking')
                            self.speaking_started_at = time.time()
                            logger.info(f'[Pipeline] Speaking started for call {self.call_uuid}')

                        if not first_frame_logged:
                            first_frame_logged = True
                            self.first_audio_frame_time = time.time()
                            self.t_first_frame_mono = time.monotonic()
                            self._disarm_silence_watchdog()
                            first_audio_ms = int((self.first_audio_frame_time - pipeline_start) * 1000)
                            logger.info(f"[Pipeline] First audio frame played at {first_audio_ms}ms for call {self.call_uuid}")

                        if self.writer.is_closing():
                            logger.info(f'[AudioSocket] Writer closed mid-playback')
                            break

                        packet = bytes([0x10]) + len(chunk).to_bytes(2, "big") + chunk
                        async with self._writer_lock:
                            self.writer.write(packet)
                            self._record_diag_frame_written(len(chunk))

                        frame_count += 1
                        if frame_count % 10 == 0:
                            try:
                                await self.writer.drain()
                            except Exception as e:
                                logger.error(f'[AudioSocket] Drain error in playback_pacer: {e}')
                                break

                        # Periodically trim playback_buffer to avoid unbounded growth
                        if playback_offset > 65536:
                            del playback_buffer[:playback_offset]
                            playback_offset = 0

                        # Absolute-deadline pacing with desync recovery
                        next_deadline += 0.020
                        now = time.monotonic()
                        behind = now - next_deadline
                        if behind > 0.025:
                            # More than ~1 frame behind deadline: resync clock to avoid burst-dumping frames
                            next_deadline = now
                        elif behind < 0:
                            await asyncio.sleep(-behind)

                # 5. Pipeline Visualization Task (opt-in)
                async def pipeline_visualizer():
                    nonlocal playback_offset, playback_buffer
                    start_viz = time.time()
                    while not self.barge_in_event.is_set() and not playback_task.done():
                        await asyncio.sleep(0.2)
                        elapsed = time.time() - start_viz
                        buf_bytes = len(playback_buffer) - playback_offset
                        buf_ms = int(buf_bytes / 16)
                        logger.info(
                            f"\n--- Pipeline Visualization ({elapsed:.1f}s) ---\n"
                            f"LLM (Tokens):       {len(full_response):<4}\n"
                            f"TTS Finished:       {sentences_tts_finished:<4}\n"
                            f"Playback Buffer:    {buf_ms:<4}ms\n"
                            f"Playback Offset:    {playback_offset:<4} bytes\n"
                            f"----------------------------------------"
                        )

                # Start concurrent workers
                reader_task = asyncio.create_task(llm_reader())
                chunker_task = asyncio.create_task(speech_chunker())
                tts_task = asyncio.create_task(tts_worker())
                playback_task = asyncio.create_task(playback_worker())
                visualizer_task = None
                if getattr(settings, 'PIPELINE_VISUALIZER_ENABLED', False):
                    visualizer_task = asyncio.create_task(pipeline_visualizer())

                self.tts_tasks = [reader_task, chunker_task, tts_task, playback_task]
                if visualizer_task:
                    self.tts_tasks.append(visualizer_task)

                try:
                    await asyncio.gather(reader_task, chunker_task, tts_task, playback_task)
                except Exception as e:
                    logger.error(f"[Pipeline] Exception in streaming pipeline tasks: {e}", exc_info=True)
                finally:
                    tts_done.set()
                    if visualizer_task and not visualizer_task.done():
                        visualizer_task.cancel()
                    for t in self.tts_tasks:
                        if not t.done():
                            t.cancel()
                    self.tts_tasks = []

                self.set_state('idle')
                should_end_call = (not is_greeting) and detect_end_call_intent(full_response, transcript)
                full_response, _ = strip_end_call_tag(full_response)
                self.messages.append({'role': 'assistant', 'content': full_response})
                if should_end_call and not self.barge_in_event.is_set() and self.generation_id == current_gen:
                    self._schedule_graceful_hangup()
                elapsed = int((time.time() - pipeline_start) * 1000)
                logger.info(f'[Pipeline] COMPLETED {pipeline_type.upper()} in {elapsed}ms for call {self.call_uuid}')

                commit_delay_ms = int((t_commit_mono - t_sf_mono) * 1000) if (t_sf_mono > 0 and t_commit_mono >= t_sf_mono) else 0
                llm_tok_ms = int((llm_first_token_time - pipeline_start) * 1000) if llm_first_token_time else None
                first_sent_ms = int((first_sentence_ready_time - pipeline_start) * 1000) if first_sentence_ready_time else None
                tts_byte_ms = int((getattr(self, 'tts_first_byte_time', 0.0) - pipeline_start) * 1000) if getattr(self, 'tts_first_byte_time', 0.0) > 0 else None
                first_aud_ms = int((getattr(self, 'first_audio_frame_time', 0.0) - pipeline_start) * 1000) if getattr(self, 'first_audio_frame_time', 0.0) > 0 else None
                playback_dur_ms = int((time.time() - getattr(self, 'first_audio_frame_time', pipeline_start)) * 1000)

                def _delta_ms(t_end: float, t_start: float) -> Optional[int]:
                    return int((t_end - t_start) * 1000) if (t_end > 0 and t_start > 0 and t_end >= t_start) else None

                latency_turn = {
                    "event": "latency_turn",
                    "call_uuid": self.call_uuid,
                    "turn_id": assistant_seq,
                    "commit_path": commit_path,
                    "commit_delay_ms": commit_delay_ms,
                    "eos_to_speech_final_ms": _delta_ms(t_sf_mono, t_eos_mono),
                    "eos_to_commit_ms": _delta_ms(t_commit_mono, t_eos_mono),
                    "speech_final_to_commit_ms": _delta_ms(t_commit_mono, t_sf_mono),
                    "commit_to_llm_first_token_ms": _delta_ms(t_llm_first_token_mono, t_commit_mono),
                    "commit_to_tts_first_byte_ms": _delta_ms(self.t_tts_first_byte_mono, t_commit_mono),
                    "commit_to_first_frame_ms": _delta_ms(self.t_first_frame_mono, t_commit_mono),
                    "eos_to_first_frame_ms": _delta_ms(self.t_first_frame_mono, t_eos_mono),
                    "llm_first_token_ms": llm_tok_ms,
                    "first_sentence_ms": first_sent_ms,
                    "tts_first_byte_ms": tts_byte_ms,
                    "first_audio_ms": first_aud_ms,
                    "playback_ms": playback_dur_ms,
                    "total_turn_ms": elapsed
                }
                logger.info(f"[LatencyTurn] {json.dumps(latency_turn)}")

                turn_timeline = {
                    "event": "turn_timeline",
                    "call_uuid": self.call_uuid,
                    "turn_id": assistant_seq,
                    "pipeline_type": pipeline_type,
                    "generation_id": current_gen,
                    "llm_first_token_ms": int((llm_first_token_time - pipeline_start) * 1000) if llm_first_token_time else None,
                    "total_turn_elapsed_ms": elapsed,
                    "model": model,
                    "sentences_synthesized": sentences_tts_finished
                }
                logger.info(f"[TurnTimeline] {json.dumps(turn_timeline)}")

                # Clean up all spawned worker tasks
                for t in self.tts_tasks:
                    if not t.done():
                        t.cancel()
                self.tts_tasks = []

                try:
                    asyncio.create_task(
                        asyncio.to_thread(_insert_assist_msg, assistant_seq, full_response, model, pipeline_started_at_iso, llm_tok_ms if "llm_tok_ms" in locals() else None, tts_byte_ms if "tts_byte_ms" in locals() else None, first_aud_ms if "first_aud_ms" in locals() else None, playback_dur_ms if "playback_dur_ms" in locals() else None)
                    )
                except Exception as e:
                    logger.error(f'Failed to schedule assistant message DB write: {e}')

        except asyncio.CancelledError:
            logger.info(f'[Pipeline] Cancelled ({pipeline_type}) for call {self.call_uuid}')
            if not assistant_appended and full_response.strip():
                self.messages.append({'role': 'assistant', 'content': full_response})
                assistant_appended = True
        except Exception as e:
            logger.error(
                f'[Pipeline] EXCEPTION in {pipeline_type} for call {self.call_uuid}: '
                f'{type(e).__name__}: {e}\n{traceback.format_exc()}'
            )
        finally:
            self.barge_in_event.clear()
            self.set_state('idle')
            if is_greeting:
                self.greeting_active = False
                self.greeting_protected = False
                logger.info(f'[Pipeline] Greeting protection lifted for call {self.call_uuid}')

    async def stt_loop(self) -> None:
        """
        Background listener task streaming incoming raw AudioSocket PCM to Deepgram STT.
        """
        stt = STTService(api_key=settings.deepgram_api_key or '')
        language = self.config.get('language') or 'hi-IN'

        try:
            async for event_type, payload in stt.stream_live(
                audio_queue=self.audio_queue,
                language=language,
                endpointing=voice_cfg.STT_ENDPOINTING_MS,
                model=voice_cfg.STT_MODEL,
                encoding='linear16',
                sample_rate='8000',
                utterance_end_ms=voice_cfg.STT_UTTERANCE_END_MS,
            ):
                if event_type == EVT_SPEECH_STARTED:
                    self._pause_pending_hangup()
                    if self.turn_commit_task and not self.turn_commit_task.done():
                        self.turn_commit_task.cancel()
                        self.turn_commit_task = None
                        logger.info(f"[TurnSM] Speech started, cancelled pending commit timer")
                    self.turn_state = 'LISTENING'
                    if not self.is_speaking() and self.accumulated_transcript.strip():
                        rearm_wait = voice_cfg.TURN_COMMIT_SPEECH_STARTED_REARM_MS / 1000.0
                        logger.info(
                            f"[TurnSM] Re-arming commit in {int(rearm_wait*1000)}ms for buffered acc "
                            f"in case no new words arrive"
                        )
                        self._schedule_commit(rearm_wait, commit_path="speech_started_rearm")
                    continue

                elif event_type in (EVT_INTERIM, EVT_FINAL, EVT_SPEECH_FINAL):
                    transcript = payload.get('transcript', '').strip()
                    clean_text = re.sub(r'[^\w\s\u0900-\u097F]', '', transcript).strip() if transcript else ""
                    if not clean_text:
                        if (
                            event_type == EVT_SPEECH_FINAL
                            and not self.is_speaking()
                            and self.accumulated_transcript.strip()
                        ):
                            logger.info("[TurnSM] Empty transcript on SPEECH_FINAL with non-empty accumulator -> immediate commit")
                            self._schedule_commit(0.0, commit_path="speech_final_empty_acc")
                        continue

                    logger.info(f"[STT] Event {event_type}: '{transcript}' (speaking={self.is_speaking()}, greeting_active={self.greeting_active})")
                    self._cancel_pending_hangup(reason=f"caller_speech:{event_type}:'{transcript[:40]}'")
                    if not self.is_speaking():
                        self._arm_silence_watchdog()

                    # 1. BARGE-IN (When bot is actively speaking)
                    if self.is_speaking():
                        if not clean_text:
                            continue

                        # Guard initial greeting for its full duration against line clicks, noise, and echo
                        if getattr(self, "greeting_protected", False) or getattr(self, "greeting_active", False):
                            elapsed_speaking = time.time() - self.speaking_started_at
                            logger.debug(
                                f'[Barge-In] Greeting protected (full duration, elapsed={elapsed_speaking:.2f}s), '
                                f'suppressing audio: "{transcript}"'
                            )
                            continue

                        words = clean_text.split()

                        # A. Backchannel check: if caller is merely acknowledging, do not interrupt
                        is_backchannel = len(words) <= 2 and all(w.lower() in self.BACKCHANNELS for w in words)
                        if is_backchannel:
                            logger.info(f'[Barge-In] Suppressed backchannel acknowledgment during speech: "{transcript}"')
                            continue

                        elapsed_speaking = time.time() - self.speaking_started_at
                        incoming_rms = self.last_audio_energy
                        peak_rms_500ms = self._peak_recent_rms(0.5)
                        peak_rms_2000ms = self._peak_recent_rms(2.0)
                        delayed_stt = peak_rms_500ms == 0.0 and peak_rms_2000ms >= 350.0

                        # B. Echo guard (0 to 400ms): only interrupt on high-energy speech
                        if elapsed_speaking < 0.4:
                            if incoming_rms < 16000.0 or len(words) < 2:
                                logger.debug(
                                    f'[Barge-In] Echo guard suppressed audio (elapsed={elapsed_speaking:.2f}s, '
                                    f'rms={incoming_rms:.0f}, peak_rms_500ms={peak_rms_500ms:.0f}, '
                                    f'peak_rms_2000ms={peak_rms_2000ms:.0f})'
                                )
                                continue
                            else:
                                logger.info(
                                    f'[Barge-In] Early high-energy speech override inside echo guard '
                                    f'(rms={incoming_rms:.0f}, peak_rms_500ms={peak_rms_500ms:.0f}, '
                                    f'peak_rms_2000ms={peak_rms_2000ms:.0f})'
                                )

                        # C. Interruption validation (preserve valid delayed STT interruptions)
                        PRIORITY_INTERRUPT = {
                            "stop", "ruko", "suno", "wait", "nahi", "no", "hello", "arre", "ek", "minute"
                        }
                        is_priority = any(w.lower() in PRIORITY_INTERRUPT for w in words)

                        if is_priority or len(words) >= 2 or incoming_rms > 14000.0:
                            logger.info(
                                f'[Barge-In] Valid interruption ({len(words)} words, rms={incoming_rms:.0f}, '
                                f'peak_rms_500ms={peak_rms_500ms:.0f}, peak_rms_2000ms={peak_rms_2000ms:.0f}, '
                                f'delayed_stt={delayed_stt}, elapsed={elapsed_speaking:.1f}s): "{transcript}"'
                            )
                            self.barge_in_event.set()
                            await self.cancel_llm_tts()
                            if self.turn_commit_task and not self.turn_commit_task.done():
                                self.turn_commit_task.cancel()
                                self.turn_commit_task = None
                            if event_type == EVT_SPEECH_FINAL:
                                logger.info(f'[Barge-In] Final speech turn during interruption: "{transcript}"')
                                self.t_speech_final = time.time()
                                self.t_speech_final_mono = time.monotonic()
                                self.t_commit_mono = time.monotonic()
                                self.last_commit_path = "barge_in_final"
                                self.accumulated_transcript = ""
                                self.first_final_time = 0.0
                                self.llm_tts_task = asyncio.create_task(
                                    self.run_llm_tts_pipeline(clean_text)
                                )
                            elif event_type == EVT_FINAL:
                                logger.info(f'[Barge-In] Interim-final speech during interruption, scheduling safety-net commit: "{transcript}"')
                                self.accumulated_transcript = clean_text
                                self.first_final_time = time.time()
                                safety_wait = voice_cfg.TURN_COMMIT_SAFETY_NET_MS / 1000.0
                                self._schedule_commit(safety_wait, commit_path="barge_in_final")
                        continue

                    # 2. TURN DETECTION STATE MACHINE (When bot is listening / idle)
                    if event_type == EVT_INTERIM:
                        # Cancel pending commit because caller is still actively uttering words
                        if self.turn_commit_task and not self.turn_commit_task.done():
                            self.turn_commit_task.cancel()
                            self.turn_commit_task = None
                            logger.info(f"[TurnSM] User speech resumed during pause, commit cancelled. Interim: '{transcript}'")
                        self.turn_state = 'LISTENING'
                        self._pending_interim_text = clean_text
                        self._schedule_interim_commit()

                    elif event_type in (EVT_SPEECH_FINAL, EVT_FINAL):
                        # Any real final supersedes the pending interim fallback timer
                        self._cancel_interim_commit(clear_text=True)

                        if event_type == EVT_SPEECH_FINAL:
                            self.t_speech_final = time.time()
                            self.t_speech_final_mono = time.monotonic()

                        # If transcript is empty:
                        if not clean_text:
                            if event_type == EVT_SPEECH_FINAL and self.accumulated_transcript.strip():
                                logger.info("[TurnSM] Empty transcript on SPEECH_FINAL with non-empty accumulator -> immediate commit")
                                self._schedule_commit(0.0, commit_path="speech_final_empty_acc")
                            continue

                        # Suppress true duplicate late final/speech_final, or strip already-committed prefix
                        if not self.accumulated_transcript.strip() and self._last_interim_committed_text:
                            resolved_text = self._strip_interim_committed_overlap(clean_text)
                            if resolved_text is None:
                                logger.info(
                                    f"[TurnSM] Suppressing duplicate late {event_type} after interim_fallback commit: '{clean_text}'"
                                )
                                continue
                            if resolved_text != clean_text:
                                logger.info(
                                    f"[TurnSM] Stripped already-committed interim prefix from late {event_type}: "
                                    f"'{clean_text}' -> '{resolved_text}'"
                                )
                                clean_text = resolved_text

                        self.turn_state = 'POSSIBLE_END'
                        if self.accumulated_transcript:
                            self.accumulated_transcript += " " + clean_text
                        else:
                            self.accumulated_transcript = clean_text
                            self.first_final_time = time.time()

                        # Hard cap: max TURN_COMMIT_HARD_CAP_S wait after first final
                        hard_cap_s = voice_cfg.TURN_COMMIT_HARD_CAP_S
                        hard_cap_hit = (time.time() - self.first_final_time) >= hard_cap_s
                        if event_type == EVT_SPEECH_FINAL:
                            acc_words = self.accumulated_transcript.split()
                            last_w = acc_words[-1].lower() if acc_words else ""
                            if last_w in self.TRAILING_CONNECTORS:
                                if hard_cap_hit:
                                    logger.info(f"[TurnSM] Hard cap ({hard_cap_s:.1f}s) reached on trailing connector '{last_w}' -> immediate commit")
                                    self._schedule_commit(0.0, commit_path="hard_cap_1_0s")
                                else:
                                    wait_s = voice_cfg.TURN_COMMIT_CONNECTOR_WAIT_MS / 1000.0
                                    logger.info(f"[TurnSM] Trailing connector '{last_w}' on SPEECH_FINAL, pausing {int(wait_s*1000)}ms")
                                    self._schedule_commit(wait_s, commit_path="speech_final_connector")
                            else:
                                logger.info("[TurnSM] SPEECH_FINAL on complete utterance -> immediate commit")
                                self._schedule_commit(0.0, commit_path="speech_final")
                        elif hard_cap_hit:
                            logger.info(f"[TurnSM] Hard cap ({hard_cap_s:.1f}s) reached since first final -> immediate commit")
                            self._schedule_commit(0.0, commit_path="hard_cap_1_0s")
                        elif event_type == EVT_FINAL:
                            completion, _ = self._evaluate_turn_completion(transcript)
                            if completion == "complete":
                                safety_wait = voice_cfg.TURN_COMMIT_COMPLETE_FINAL_MS / 1000.0
                                commit_path = "safety_net_complete_final"
                            elif completion == "incomplete":
                                safety_wait = max(
                                    voice_cfg.TURN_COMMIT_SAFETY_NET_MS,
                                    voice_cfg.TURN_COMMIT_CONNECTOR_WAIT_MS,
                                ) / 1000.0
                                commit_path = "safety_net_incomplete_final"
                            else:
                                safety_wait = voice_cfg.TURN_COMMIT_SAFETY_NET_MS / 1000.0
                                commit_path = "safety_net_final"
                            logger.info(
                                f"[TurnSM] EVT_FINAL ({completion}) received, scheduling {commit_path} "
                                f"commit in {int(safety_wait*1000)}ms"
                            )
                            self._schedule_commit(safety_wait, commit_path=commit_path)

                elif event_type == EVT_UTTERANCE_END:
                    if not self.is_speaking() and self.accumulated_transcript.strip():
                        logger.info("[TurnSM] EVT_UTTERANCE_END with non-empty accumulator -> immediate commit")
                        self._schedule_commit(0.0, commit_path="utterance_end")

                elif event_type == EVT_ERROR:
                    logger.error(f'[STT error] {payload}')
                    diagnostics.add_error("warning", "stt", f"STT error event: {payload}")

        except asyncio.CancelledError:
            return
        except Exception as e:
            logger.error(f'[STT loop exception] {e}', exc_info=True)
            return
        finally:
            logger.info('[stt_loop] Telephony STT loop exited')

    async def run(self) -> None:
        """
        Main runner executing the socket read loop.
        """
        await self.pre_warm_connections()

        # Diagnostic: bypass TTS entirely if ASTERISK_TEST_BEEP_ON_CONNECT=true
        # This sends a 440Hz sine wave to verify AudioSocket framing works independently
        if settings.asterisk_test_beep_on_connect:
            logger.info('[AudioSocket] TEST BEEP mode - sending 440Hz tone, skipping greeting')
            await self._send_test_beep()
        else:
            await self.trigger_initial_greeting()

        self.stt_task = asyncio.create_task(self.stt_loop())

        try:
            while True:
                msg_type, payload = await read_packet(self.reader)
                if msg_type == 0:
                    logger.audiosocket_connection_closed("hangup")
                    if self.diag:
                        self.diag.socket_close_reason = "remote_hangup_msg0"
                    break
                elif msg_type == 255:
                    logger.error(f'[AudioSocket] Error packet received ({msg_type}) for {self.call_uuid}: {payload}')
                    diagnostics.add_error("error", "audiosocket", f"AudioSocket error packet received: {payload}")
                    if self.diag:
                        self.diag.socket_close_reason = f"error_packet_255_{payload.hex() if payload else ''}"
                    break
                elif msg_type == 3:
                    # DTMF digit from caller/Asterisk
                    digit = payload.decode('ascii', errors='ignore') if payload else ''
                    logger.info(f'[AudioSocket] DTMF received for {self.call_uuid}: {digit}')
                    continue
                elif msg_type in (2, 4):
                    # Silence / Keepalive / Unassigned
                    continue
                elif msg_type in (16, 1):
                    if len(payload) > 0 and msg_type == 16:
                        self.last_audio_energy = calculate_pcm_rms(payload)
                        self._record_audio_rms(self.last_audio_energy)
                        if self.last_audio_energy >= 350.0:
                            self.t_last_caller_speech = time.monotonic()
                        if self.stt_task is None or self.stt_task.done():
                            logger.warning('[AudioSocket] STT task was done/dead - restarting')
                            self.stt_task = asyncio.create_task(self.stt_loop())
                        try:
                            self.audio_queue.put_nowait(payload)
                            self._packet_count = getattr(self, '_packet_count', 0) + 1
                            if self.diag:
                                self.diag.audiosocket_frames_received += 1
                                if self.diag.t_first_caller_pcm_ms is None:
                                    self.diag.t_first_caller_pcm_ms = (time.monotonic() - self.diag.t_start) * 1000
                            if self._packet_count == 1:
                                logger.info(f'[AudioSocket] First audio frame received from Asterisk: {len(payload)} bytes, rms={self.last_audio_energy:.0f}')
                            elif self._packet_count % 100 == 0:
                                logger.info(f'[AudioSocket] Audio flowing: {self._packet_count} packets received from Asterisk, rms={self.last_audio_energy:.0f}')
                            # Update diagnostics once per second (every 50 packets) to reduce event-loop overhead
                            if self._packet_count % 50 == 0:
                                diagnostics.update_session_state(
                                    self.call_uuid,
                                    state=self._state,
                                    audio_received=len(payload) * 50
                                )
                        except asyncio.QueueFull:
                            pass
                else:
                    logger.warning(f'[AudioSocket] Unknown packet type {msg_type}')
        except (asyncio.IncompleteReadError, ConnectionError, BrokenPipeError, ConnectionResetError) as e:
            logger.audiosocket_connection_closed(f"eof: {e}")
        except Exception as e:
            logger.audiosocket_connection_error(e, "read_loop")
            diagnostics.add_error("error", "audiosocket", f"Read loop error: {str(e)}")
        finally:
            await self.cleanup()

    async def cleanup(self) -> None:
        """
        Shutdown hooks clearing active connections and background pipeline tasks.
        """
        logger.info(f'[AsteriskVoiceSession] Performing cleanup for call {self.call_uuid}')
        self._cancel_pending_hangup(reason="cleanup")
        self._cancel_interim_commit(clear_text=True)
        self._disarm_silence_watchdog()
        if self.stt_task and not self.stt_task.done():
            self.stt_task.cancel()
        await self.cancel_llm_tts()
        if self.tts_conn:
            await self.tts_conn.close()
        if self.sarvam_tts_conn:
            await self.sarvam_tts_conn.close()
        try:
            self.audio_queue.put_nowait(None)
        except Exception:
            pass


class AsteriskAudioSocketServer:
    """
    Asynchronous TCP server accepting Asterisk AudioSocket connections.
    """

    def __init__(self, host: str = '127.0.0.1', port: int = 9092) -> None:
        self.host = host
        self.port = port
        self.server = None
        self.active_connections = {}

    async def start(self) -> None:
        self.server = await asyncio.start_server(
            self.handle_connection,
            self.host,
            self.port
        )
        logger.info(f'Asterisk AudioSocket server listening on {self.host}:{self.port}')

    async def handle_connection(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        peer = writer.get_extra_info('peername')
        logger.set_context(session_uuid="unknown")
        logger.audiosocket_connection_accepted(peer[0], peer[1])
        call_uuid = None
        session = None
        diag = None
        try:
            logger.uuid_read_started()
            msg_type, payload = await read_packet(reader)
            try:
                import uuid
                if len(payload) == 16:
                    call_uuid = str(uuid.UUID(bytes=payload))
                else:
                    call_uuid = payload.decode('utf-8').strip()
            except Exception:
                logger.uuid_invalid(len(payload))
                writer.close()
                await writer.wait_closed()
                return

            if not call_uuid or len(call_uuid) < 3:
                logger.uuid_invalid(len(call_uuid))
                writer.close()
                await writer.wait_closed()
                return

            diag = CallMediaDiagnostics(call_uuid)
            diag.uuid_packet_received = True
            logger.uuid_received(call_uuid)
            logger.set_context(session_uuid=call_uuid)
            
            from app.services.call_session_manager import call_session_manager
            context = await call_session_manager.get_call_context(call_uuid)
            if not context:
                logger.agent_not_found(call_uuid)
                diag.session_found = False
                diag.socket_close_reason = "agent_not_found_in_session_manager"
                logger.info(f"[MEDIA_DIAGNOSTICS] Summary for {call_uuid}: {json.dumps(diag.dump_summary())}")
                diagnostics.add_error("error", "audiosocket", f"Failed to find registered call details for {call_uuid}")
                writer.close()
                await writer.wait_closed()
                return

            diag.session_found = True
            direction = context.get("direction", "inbound")
            caller = context.get("caller_id") or ""
            callee = context.get("dialed_number") or ""
            agent_id = context.get("agent_id") or ""
            
            masked_caller = mask_phone_number(caller)
            masked_callee = mask_phone_number(callee)
            logger.set_context(session_uuid=call_uuid, caller=masked_caller)
            logger.call_direction_detected(direction)
            logger.caller_info(masked_caller, masked_callee, agent_id)
            
            diagnostics.record_session_start(
                session_uuid=call_uuid,
                direction=direction,
                caller=caller,
                callee=callee,
                agent_id=agent_id
            )

            session = AsteriskVoiceSession(reader, writer, call_uuid, context, diag=diag)
            call_session_manager.register_cleanup_callback(call_uuid, session.close_from_manager)
            call_session_manager.start_audio_session(call_uuid)
            self.active_connections[call_uuid] = asyncio.current_task()
            
            from app.services.call_admission_control import run_live_call_monitor
            async def hangup_callback(reason: str):
                logger.warning(f"[AudioSocket] Hangup triggered by monitor for call {call_uuid}: reason={reason}")
                if diag:
                    diag.session_cleanup_reason = f"cac_monitor_{reason}"
                def _mark_failed():
                    db = get_supabase_client()
                    db.table("calls").update({
                        "hangup_reason": reason,
                        "status": "failed"
                    }).eq("call_uuid", call_uuid).execute()

                try:
                    await asyncio.to_thread(_mark_failed)
                except Exception as e:
                    logger.error(f"[AudioSocket] Failed to update hangup reason in DB: {e}")
                session.close_from_manager(call_uuid)

            monitor_task = asyncio.create_task(run_live_call_monitor(call_uuid, hangup_callback))
            try:
                try:
                    await session.run()
                finally:
                    monitor_task.cancel()
            except asyncio.CancelledError:
                if diag:
                    diag.socket_close_reason = "cancelled_error"
                logger.audiosocket_connection_closed("cancelled")
            except (asyncio.IncompleteReadError, ConnectionError, BrokenPipeError, ConnectionResetError) as e:
                if diag:
                    diag.socket_close_reason = f"client_disconnect_{type(e).__name__}"
                logger.info(f"[AudioSocket] Client disconnected normally during session: {e}")
            except Exception as e:
                if diag:
                    diag.socket_close_reason = f"exception_{type(e).__name__}_{e}"
                logger.audiosocket_connection_error(e, "session_run")
                diagnostics.add_error("error", "audiosocket", f"Session run error: {str(e)}")

        except (asyncio.IncompleteReadError, ConnectionError, BrokenPipeError, ConnectionResetError) as e:
            if diag:
                diag.socket_close_reason = f"handshake_disconnect_{type(e).__name__}"
            if "closed cleanly" in str(e):
                logger.info(f"[AudioSocket] Port probe or clean disconnect during handshake: {e}")
            else:
                logger.info(f"[AudioSocket] Client disconnected normally during handshake: {e}")
        except Exception as e:
            if diag:
                diag.socket_close_reason = f"handshake_error_{type(e).__name__}_{e}"
            logger.error(f"[AudioSocket] Unexpected error in handle_connection: {e}", exc_info=True)
            diagnostics.add_error("error", "audiosocket", f"Unexpected connection error: {str(e)}")
        finally:
            if diag:
                logger.info(f"[MEDIA_DIAGNOSTICS] Summary for {call_uuid}: {json.dumps(diag.dump_summary())}")
            if call_uuid:
                self.active_connections.pop(call_uuid, None)
                from app.services.call_session_manager import call_session_manager
                end_reason = getattr(session, '_end_call_reason', None) or 'hangup' if 'session' in locals() and session else 'hangup'
                call_session_manager.end_call(call_uuid, end_reason)
                call_session_manager.cleanup_call(call_uuid)
                diagnostics.record_session_end(call_uuid, "call_ended")
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:
                pass
            logger.audiosocket_connection_closed("finished")

    async def stop(self) -> None:
        """
        Gracefully shuts down the TCP server and closes concurrent call loops.
        """
        if self.server:
            self.server.close()
            await self.server.wait_closed()
            logger.info('Asterisk AudioSocket server stopped successfully.')

        for call_uuid, task in list(self.active_connections.items()):
            if not task.done():
                task.cancel()

        self.active_connections.clear()


# Global helper functions referenced in app/main.py

_audiosocket_server: Optional[AsteriskAudioSocketServer] = None


def _capture_thread_stack(thread_id: int) -> str:
    """Return formatted stack trace for the given thread ID."""
    import sys
    frame = sys._current_frames().get(thread_id)
    if frame is None:
        return "<frame unavailable>"
    return "".join(traceback.format_stack(frame))


def _is_idle_selector_stack(stack_str: str) -> bool:
    """Return True if the innermost frame is waiting inside the OS/asyncio/uvloop selector."""
    lines = [ln.strip() for ln in stack_str.strip().splitlines() if ln.strip()]
    if not lines:
        return False
    tail = "\n".join(lines[-4:])
    idle_markers = (
        "selectors.py",
        "epoll.poll",
        "kqueue.control",
        "select.select",
        "self._selector.select(",
        "IocpProactor",
        "uvloop/loop.pyx",
    )
    return any(marker in tail for marker in idle_markers)


async def _monitor_event_loop_lag():
    import threading
    main_thread_id = threading.get_ident()
    last_tick = time.monotonic()
    stop_event = threading.Event()
    dumped_current_stall = False

    def _watchdog():
        nonlocal dumped_current_stall
        while not stop_event.wait(0.020):
            blocked_ms = (time.monotonic() - last_tick) * 1000.0
            if blocked_ms > 40.0 and not dumped_current_stall:
                stack_str = _capture_thread_stack(main_thread_id)
                if _is_idle_selector_stack(stack_str):
                    continue
                dumped_current_stall = True
                active_count = len(_audiosocket_server.active_connections) if _audiosocket_server else 0
                logger.warning(
                    f"[EventLoopBlock] Main event loop blocked for {blocked_ms:.1f}ms "
                    f"(Active calls: {active_count})\n{stack_str}"
                )

    watchdog_thread = threading.Thread(target=_watchdog, name="event-loop-watchdog", daemon=True)
    watchdog_thread.start()

    try:
        while True:
            t0 = time.monotonic()
            last_tick = t0
            dumped_current_stall = False
            await asyncio.sleep(0.020)
            actual = time.monotonic() - t0
            lag_ms = (actual - 0.020) * 1000
            if lag_ms > 40.0:
                active_count = len(_audiosocket_server.active_connections) if _audiosocket_server else 0
                logger.warning(f"[EventLoopLag] High asyncio loop lag: {lag_ms:.1f}ms (Active calls: {active_count})")
    except asyncio.CancelledError:
        pass
    finally:
        stop_event.set()

async def start_audiosocket_server(host: str, port: int) -> None:
    global _audiosocket_server
    _audiosocket_server = AsteriskAudioSocketServer(host, port)
    await _audiosocket_server.start()
    asyncio.create_task(_monitor_event_loop_lag())

async def stop_audiosocket_server() -> None:
    global _audiosocket_server
    if _audiosocket_server:
        await _audiosocket_server.stop()
        _audiosocket_server = None

def get_audiosocket_stats() -> dict:
    global _audiosocket_server
    if _audiosocket_server:
        return {
            "status": "running",
            "host": _audiosocket_server.host,
            "port": _audiosocket_server.port,
            "active_connections_count": len(_audiosocket_server.active_connections),
            "active_connections": list(_audiosocket_server.active_connections.keys())
        }
    return {"status": "stopped"}
