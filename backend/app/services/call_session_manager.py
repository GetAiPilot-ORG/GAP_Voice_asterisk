import logging
from datetime import datetime, timezone
from typing import Dict, Any, Optional, Callable
from app.db.client import get_supabase_client, fetch_agent_with_context
import asyncio

logger = logging.getLogger(__name__)

class CallSessionManager:
    _instance = None

    def __new__(cls, *args, **kwargs):
        if not cls._instance:
            cls._instance = super(CallSessionManager, cls).__new__(cls, *args, **kwargs)
            cls._instance._init()
        return cls._instance

    def _init(self):
        self.active_calls = {}
        self.cleanup_callbacks = {}
        self.uniqueid_to_call_uuid = {}

    def link_uniqueid(self, asterisk_uniqueid: str, call_uuid: str) -> None:
        """Map Asterisk channel uniqueid to canonical RFC 4122 call_uuid."""
        if asterisk_uniqueid and call_uuid:
            self.uniqueid_to_call_uuid[asterisk_uniqueid] = call_uuid

    def resolve_call_uuid(self, identifier: str) -> Optional[str]:
        """Resolve either a canonical call_uuid or an Asterisk channel uniqueid to the call_uuid."""
        if not identifier:
            return None
        if identifier in self.active_calls:
            return identifier
        if identifier in self.uniqueid_to_call_uuid:
            return self.uniqueid_to_call_uuid[identifier]
        return identifier

    def register_inbound_asterisk_call(
        self,
        call_uuid: str,
        caller_id: str,
        dialed_number: str,
        workspace_id: str,
        agent_id: str,
        phone_number_id: str,
        asterisk_uniqueid: Optional[str] = None,
        direction: str = "inbound",
    ) -> Dict[str, Any]:
        logger.info(f"[CallSessionManager] Registering call {call_uuid} (direction={direction}, uniqueid={asterisk_uniqueid}) for agent {agent_id}")
        context = {
            "call_uuid": call_uuid,
            "asterisk_uniqueid": asterisk_uniqueid,
            "caller_id": caller_id,
            "dialed_number": dialed_number,
            "workspace_id": workspace_id,
            "agent_id": agent_id,
            "phone_number_id": phone_number_id,
            "provider": "asterisk",
            "direction": direction,
            "status": "created",
            "created_at": datetime.now(timezone.utc).isoformat(),
            "started_at": None,
            "ended_at": None,
            "agent_config": {},
            "cost_cents": 0
        }
        self.active_calls[call_uuid] = context
        if asterisk_uniqueid:
            self.uniqueid_to_call_uuid[asterisk_uniqueid] = call_uuid
        return context

    async def get_call_context(self, identifier: str) -> Optional[Dict[str, Any]]:
        call_uuid = self.resolve_call_uuid(identifier) or identifier
        context = self.active_calls.get(call_uuid)
        if not context:
            try:
                db = get_supabase_client()
                def _query():
                    # Query by call_uuid primary key or metadata asterisk_uniqueid
                    res = db.table("calls").select("*").eq("call_uuid", call_uuid).execute()
                    if not res.data:
                        res = db.table("calls").select("*").eq("id", call_uuid).execute()
                    return res
                res = await asyncio.to_thread(_query)
                if res.data:
                    row = res.data[0]
                    context = self.register_inbound_asterisk_call(
                        call_uuid=row.get("call_uuid") or row.get("id"),
                        caller_id=row.get("caller_id") or row.get("caller_phone_number") or "",
                        dialed_number=row.get("dialed_number") or "",
                        workspace_id=row.get("workspace_id"),
                        agent_id=row.get("agent_id"),
                        phone_number_id=row.get("did_number_id") or row.get("phone_number_id"),
                        asterisk_uniqueid=row.get("metadata", {}).get("asterisk_uniqueid") if isinstance(row.get("metadata"), dict) else None,
                        direction=row.get("direction") or "outbound"
                    )
                    context["status"] = row.get("status")
            except Exception as e:
                logger.error(f"[CallSessionManager] DB recovery lookup failed for {call_uuid}: {e}")
                return None

        if context:
            if not context.get("agent_config"):
                try:
                    db = get_supabase_client()
                    agent_id = context["agent_id"]
                    agent = await asyncio.to_thread(fetch_agent_with_context, db, agent_id)
                    if agent:
                        kb_meta = agent.get("kb_metadata") or {}
                        lang = agent.get("language") or "hi-IN"
                        raw_voice_id = (agent.get("voice_id") or "").strip()
                        raw_provider = (agent.get("voice_provider") or kb_meta.get("tts_provider") or "").lower()

                        # Determine if this agent uses Sarvam (Hindi/Hinglish or explicit Sarvam voice/provider)
                        is_sarvam_voice = raw_voice_id.lower() in ("shreya", "shubh", "meera", "manan", "ishita", "arjun")
                        is_hindi_lang = lang.lower().startswith("hi")

                        if is_sarvam_voice or raw_provider == "sarvam" or (is_hindi_lang and raw_provider not in ("elevenlabs", "playht")):
                            tts_provider = "sarvam"
                            voice_id = raw_voice_id if raw_voice_id else "shreya"
                        elif raw_provider == "elevenlabs":
                            tts_provider = "elevenlabs"
                            voice_id = raw_voice_id or "21m00Tcm4TlvDq8ikWAM"
                        else:
                            tts_provider = raw_provider or "deepgram"
                            voice_id = raw_voice_id or "aura-asteria-en"

                        context["agent_config"] = {
                            "name": agent.get("name"),
                            "model": agent.get("model") or "gpt-4o-mini",
                            "language": lang,
                            "voice_id": voice_id,
                            "tts_provider": tts_provider,
                            "first_message": agent.get("first_message") or agent.get("greeting") or "",
                            "greeting": agent.get("greeting") or agent.get("first_message") or "",
                            "agent_system_prompt": agent.get("agent_system_prompt") or "",
                            "system_prompt": agent.get("system_prompt") or "",
                            "knowledge_base": agent.get("knowledge_base") or "",
                            "voice_gender": kb_meta.get("voice_gender") or "female",
                            "voice_speed": agent.get("voice_speed") or 1.0,
                        }
                        logger.info(f"[CallSessionManager] Loaded agent config for call {call_uuid}: provider={tts_provider}, voice={voice_id}, lang={lang}")
                except Exception as e:
                    logger.error(f"[CallSessionManager] Failed to load agent details for call {call_uuid}: {e}")
            return context
        return None

    def start_audio_session(self, identifier: str) -> bool:
        call_uuid = self.resolve_call_uuid(identifier) or identifier
        context = self.active_calls.get(call_uuid)
        if not context:
            return False
        context["status"] = "in_progress"
        context["started_at"] = datetime.now(timezone.utc).isoformat()
        logger.info(f"[CallSessionManager] Audio session started for {call_uuid}")

        db = get_supabase_client()
        def _update():
            try:
                db.table("calls").update({
                    "status": "in_progress",
                    "started_at": context["started_at"]
                }).eq("call_uuid", call_uuid).execute()
            except Exception as e:
                logger.error(f"[CallSessionManager] DB status update error for {call_uuid}: {e}")

        self._dispatch_bg(_update)
        return True

    @staticmethod
    def _dispatch_bg(fn) -> None:
        """Run a sync helper off the asyncio event loop when a loop is running."""
        try:
            loop = asyncio.get_running_loop()
            loop.create_task(asyncio.to_thread(fn))
        except RuntimeError:
            import threading
            threading.Thread(target=fn, daemon=True).start()

    def end_call(self, identifier: str, reason: str = "hangup") -> bool:
        call_uuid = self.resolve_call_uuid(identifier) or identifier
        context = self.active_calls.get(call_uuid)
        if not context:
            # Still attempt to release reservation off the event loop even if context was cleaned up
            def _release_only():
                try:
                    from app.services.call_admission_control import release_call_reservation
                    release_call_reservation(call_uuid)
                except Exception:
                    pass
            self._dispatch_bg(_release_only)
            return False

        # Idempotency check: avoid duplicate finalization, billing calculation, or counter updates
        if context.get("status") == "completed":
            logger.info(f"[CallSessionManager] Call {call_uuid} is already finalized (status=completed). Skipping duplicate end_call.")
            return True

        context["status"] = "completed"
        context["ended_at"] = datetime.now(timezone.utc).isoformat()
        context["end_reason"] = reason

        duration = 0
        if context.get("started_at"):
            try:
                start_dt = datetime.fromisoformat(context["started_at"].replace("Z", "+00:00"))
                end_dt = datetime.fromisoformat(context["ended_at"].replace("Z", "+00:00"))
                duration = int((end_dt - start_dt).total_seconds())
            except Exception as e:
                logger.error(f"[CallSessionManager] Error calculating duration for {call_uuid}: {e}")

        context["duration_seconds"] = duration
        logger.info(f"[CallSessionManager] Call {call_uuid} ended. Reason: {reason}, Duration: {duration}s")

        db = get_supabase_client()
        
        # Calculate estimated cost if cost_calculator is present (or default to 0.0)
        cost_data = None
        estimated_cost = 0.0
        try:
            from app.services.cost_calculator import calculate_provider_costs
            from app.core.config import settings
            cost_data = calculate_provider_costs(
                duration_seconds=duration,
                stt_provider="deepgram",
                tts_provider=context.get("agent_config", {}).get("tts_provider") or "deepgram",
                tts_characters=duration * 3, # Estimate 3 chars per second
                llm_model=context.get("agent_config", {}).get("model") or "gpt-4-turbo",
                llm_input_tokens=duration * 4, # Estimate 4 tokens per second input
                llm_output_tokens=duration * 2, # Estimate 2 tokens per second output
                usd_to_inr=settings.usd_to_inr,
                credit_value_inr=settings.credit_value_inr
            )
            estimated_cost = float(cost_data.get("credits_used") or 0.0)
        except Exception as calc_err:
            logger.warning(f"Could not calculate call usage cost: {calc_err}")

        def _update():
            try:
                from app.services.call_admission_control import release_call_reservation
                try:
                    release_call_reservation(call_uuid)
                except Exception as rel_err:
                    logger.error(f"[CallSessionManager] Failed to release call reservation: {rel_err}")

                # Map terminal call status accurately
                terminal_status = "completed"
                if reason in ("no_answer", "busy", "user_busy"):
                    terminal_status = "no_answer" if "no_answer" in reason else "busy"
                elif reason in ("call_rejected", "rejected", "failed", "cancelled", "did_inactive", "agent_not_found"):
                    terminal_status = "failed"

                # Update call row in DB
                db.table("calls").update({
                    "status": terminal_status,
                    "ended_at": context["ended_at"],
                    "duration_seconds": duration,
                    "actual_duration": duration,
                    "hangup_reason": reason,
                    "estimated_cost": estimated_cost
                }).eq("call_uuid", call_uuid).execute()

                # Save cost breakdown in call_usage table using valid schema columns
                if cost_data:
                    stt_sec = float(cost_data.get("stt_audio_seconds") or duration or 0.0)
                    usage_payload = {
                        "call_id": call_uuid,
                        "workspace_id": context.get("workspace_id"),
                        "agent_id": context.get("agent_id"),
                        "duration_seconds": int(cost_data.get("duration_seconds") or duration or 0),
                        "stt_minutes": round(stt_sec / 60.0, 4),
                        "stt_cost_inr": cost_data.get("stt_cost_inr", 0.0),
                        "tts_characters": int(cost_data.get("tts_characters") or 0),
                        "tts_cost_inr": cost_data.get("tts_cost_inr", 0.0),
                        "llm_input_tokens": int(cost_data.get("llm_input_tokens") or 0),
                        "llm_output_tokens": int(cost_data.get("llm_output_tokens") or 0),
                        "llm_cost_inr": cost_data.get("llm_cost_inr", 0.0),
                        "telephony_cost_inr": cost_data.get("telephony_cost_inr", 0.0),
                        "total_cost_inr": cost_data.get("total_cost_inr", 0.0),
                        "cost_status": "final",
                        "cost_finalized_at": datetime.now(timezone.utc).isoformat(),
                    }
                    try:
                        db.table("call_usage").upsert(usage_payload, on_conflict="call_id").execute()
                    except Exception as usage_err:
                        err_body = getattr(usage_err, "message", None) or str(usage_err)
                        logger.warning(f"[CallSessionManager] call_usage upsert failed for {call_uuid}: {err_body}")
                        # Fallback if call_id lacks a UNIQUE constraint in call_usage
                        try:
                            existing_u = db.table("call_usage").select("id").eq("call_id", call_uuid).limit(1).execute()
                            if existing_u.data:
                                db.table("call_usage").update(usage_payload).eq("id", existing_u.data[0]["id"]).execute()
                            else:
                                db.table("call_usage").insert(usage_payload).execute()
                        except Exception as fallback_err:
                            logger.error(f"[CallSessionManager] call_usage fallback failed for {call_uuid}: {fallback_err}")

                # Update workspace monthly usage counter
                workspace_id = context.get("workspace_id")
                if workspace_id and duration > 0:
                    current_month = datetime.now(timezone.utc).strftime("%Y-%m")
                    used_seconds = duration
                    used_minutes = round(duration / 60.0, 4)

                    # Fetch current monthly usage row
                    usage_res = db.table("workspace_usage_counters").select("*").eq("workspace_id", workspace_id).eq("billing_month", current_month).execute()
                    if usage_res.data:
                        row = usage_res.data[0]
                        new_seconds = int(row.get("used_seconds") or 0) + used_seconds
                        new_minutes = float(row.get("used_minutes") or 0.0) + used_minutes
                        new_cost = float(row.get("estimated_cost") or 0.0) + estimated_cost
                        db.table("workspace_usage_counters").update({
                            "used_seconds": new_seconds,
                            "used_minutes": new_minutes,
                            "estimated_cost": new_cost,
                            "updated_at": datetime.now(timezone.utc).isoformat()
                        }).eq("id", row["id"]).execute()
                    else:
                        db.table("workspace_usage_counters").insert({
                            "workspace_id": workspace_id,
                            "billing_month": current_month,
                            "used_seconds": used_seconds,
                            "used_minutes": used_minutes,
                            "estimated_cost": estimated_cost,
                            "updated_at": datetime.now(timezone.utc).isoformat()
                        }).execute()
                    logger.info(f"[CallSessionManager] Updated monthly usage counter for workspace {workspace_id}")
            except Exception as e:
                logger.error(f"[CallSessionManager] DB update error on end_call {call_uuid}: {e}")

        self._dispatch_bg(_update)
        return True

    def register_cleanup_callback(self, call_uuid: str, callback: Callable[[str], None]) -> None:
        existing = self.cleanup_callbacks.get(call_uuid)
        if existing:
            def chained_callback(uuid):
                try:
                    existing(uuid)
                except Exception as e:
                    logger.error(f"[CallSessionManager] Error in existing callback for {uuid}: {e}")
                try:
                    callback(uuid)
                except Exception as e:
                    logger.error(f"[CallSessionManager] Error in chained callback for {uuid}: {e}")
            self.cleanup_callbacks[call_uuid] = chained_callback
            logger.info(f"[CallSessionManager] Chained new cleanup callback for call {call_uuid}")
        else:
            self.cleanup_callbacks[call_uuid] = callback
            logger.info(f"[CallSessionManager] Registered cleanup callback for call {call_uuid}")

    def cleanup_call(self, call_uuid: str) -> None:
        logger.info(f"[CallSessionManager] Cleaning up call {call_uuid}")
        callback = self.cleanup_callbacks.pop(call_uuid, None)
        if callback:
            try:
                callback(call_uuid)
            except Exception as e:
                logger.error(f"[CallSessionManager] Error during cleanup callback for {call_uuid}: {e}")
        self.active_calls.pop(call_uuid, None)
        logger.info(f"[CallSessionManager] Cleaned up in-memory call context for {call_uuid}")

    def cleanup_stale_calls(self, timeout_seconds: int = 120) -> None:
        """Finds calls in 'created' status that have exceeded the timeout, and cleans them up."""
        now = datetime.now(timezone.utc)
        stale_uuids = []
        for call_uuid, context in list(self.active_calls.items()):
            if context.get("status") == "created":
                created_at_str = context.get("created_at")
                if created_at_str:
                    try:
                        # Handle potential timezone offsets
                        created_at = datetime.fromisoformat(created_at_str.replace("Z", "+00:00"))
                        elapsed = (now - created_at).total_seconds()
                        if elapsed > timeout_seconds:
                            stale_uuids.append(call_uuid)
                    except Exception as e:
                        logger.error(f"[CallSessionManager] Error parsing created_at for {call_uuid}: {e}")
        
        for call_uuid in stale_uuids:
            logger.warning(f"[CallSessionManager] Call {call_uuid} was registered but never connected to AudioSocket. Cleaning up as stale (no answer).")
            # We treat this as a no_answer/failed call
            self.end_call(call_uuid, "NOANSWER")
            self.cleanup_call(call_uuid)

    def cleanup_stale_db_calls(self, db, timeout_seconds: int = 1800) -> None:
        """Finds calls in database stuck in active statuses (created, ringing, in_progress) for too long and terminates them."""
        try:
            from datetime import datetime, timezone, timedelta
            cutoff = (datetime.now(timezone.utc) - timedelta(seconds=timeout_seconds)).isoformat()
            
            # Query stuck calls
            res = db.table("calls")\
                .select("id, status")\
                .in_("status", ["created", "ringing", "in_progress"])\
                .lt("created_at", cutoff)\
                .execute()
                
            stuck_calls = res.data or []
            if not stuck_calls:
                return
                
            logger.info(f"[CallSessionManager] Found {len(stuck_calls)} stuck calls in DB. Cleaning them up...")
            
            for call in stuck_calls:
                call_id = call["id"]
                current_status = call["status"]
                # If it never got past 'created' or 'ringing', mark it as 'no_answer', else 'failed'
                target_status = "no_answer" if current_status in ["created", "ringing"] else "failed"
                
                db.table("calls").update({
                    "status": target_status,
                    "ended_at": datetime.now(timezone.utc).isoformat(),
                    "drop_reason": "stale_timeout",
                    "success": False
                }).eq("id", call_id).execute()
                
                logger.info(f"[CallSessionManager] Marked stuck call {call_id} (status: {current_status}) as {target_status}")
        except Exception as e:
            logger.error(f"[CallSessionManager] Error cleaning up stale DB calls: {e}", exc_info=True)

call_session_manager = CallSessionManager()
