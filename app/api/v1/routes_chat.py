from app.services.collection_pages import page_all
import asyncio
import json
import logging
from datetime import datetime, timedelta, timezone
from typing import Dict, Optional, Set

from fastapi import APIRouter, Depends, WebSocket, WebSocketDisconnect, HTTPException
from sqlalchemy import or_
from sqlalchemy.orm import Session, joinedload
from starlette.websockets import WebSocketState

from app.db.models.crew_assignment import CrewAssignment
from app.db.models.crew_profile import CrewProfile
from app.db.models.vessel_call import VesselCall
from app.db.models.chat import ChatMessage
from app.db.models.port import Port
from app.db.models.user import User
from app.db.session import get_db, SessionLocal
from app.services.chat_eligibility import NO_ACCESS, ChatAccess, chat_access
from app.services.chat_moderation import moderate_message
from app.services.moderation_logger import ModerationLogger
from app.services.moderation_policy import PolicyVerdict, Decision, Category
from app.utils.text_normalization import normalize
from app.api.v1.routes_auth import get_current_user

router = APIRouter()
logger = logging.getLogger("heyports.chat")


def _moderation_result_to_verdict(mod_result):
    """Convert ModerationResult to PolicyVerdict for logging."""
    if mod_result.rejected:
        decision = Decision.REJECT
        if mod_result.reason_code == "duplicate":
            category = Category.DUPLICATE
        elif mod_result.reason_code == "rate_limited":
            category = Category.FLOOD
        elif mod_result.reason_code == "restricted_word":
            category = Category.PROFANITY
        elif mod_result.reason_code == "contact_info":
            category = Category.CONTACT_INFO
        elif mod_result.reason_code == "payment_info":
            category = Category.PAYMENT_INFO
        elif mod_result.reason_code == "external_link":
            category = Category.EXTERNAL_LINK
        elif mod_result.reason_code == "language_violation":
            category = Category.LANGUAGE_VIOLATION
        elif mod_result.reason_code == "guidelines_violation":
            category = Category.HARASSMENT
        else:
            category = Category.CLEAN
    else:
        decision = Decision.ALLOW
        category = Category.CLEAN

    return PolicyVerdict(
        decision=decision,
        category=category,
        confidence=0.95,
        reason=mod_result.reason_code or "No reason provided",
        level=mod_result.rejected_by or "unknown"
    )

MAX_MESSAGE_LENGTH = 4000
MESSAGE_EDIT_WINDOW = timedelta(hours=1)


def _display_name(user: Optional[User]) -> str:
    if not user:
        return "Unknown User"
    return user.name or user.email


def _as_utc(value: datetime) -> datetime:
    """Normalize timestamps from both timezone-aware and legacy naive rows."""
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _edit_expires_at(message: ChatMessage) -> Optional[datetime]:
    if not message.created_at:
        return None
    return _as_utc(message.created_at) + MESSAGE_EDIT_WINDOW


def _message_is_editable(
    message: ChatMessage,
    now: Optional[datetime] = None,
) -> bool:
    expires_at = _edit_expires_at(message)
    if message.deleted_at or not expires_at:
        return False
    current_time = _as_utc(now) if now else datetime.now(timezone.utc)
    return current_time < expires_at


def _serialize_message(message: ChatMessage, access: Optional[ChatAccess] = None) -> dict:
    """Return the canonical message shape used by history and WebSockets.

    With `access`, a reply preview whose parent lies outside the viewer's
    authorized intervals is withheld (INFERRED: see chat_eligibility).
    """
    edit_expires_at = _edit_expires_at(message)
    reply = message.reply_to
    reply_payload = None
    if reply and (access is None or access.can_see(reply.created_at)):
        reply_payload = {
            "id": reply.id,
            "user_id": reply.user_id,
            "name": _display_name(reply.user),
            "message": "" if reply.deleted_at else reply.message,
            "deleted": bool(reply.deleted_at),
        }

    return {
        "id": message.id,
        "user_id": message.user_id,
        "name": _display_name(message.user),
        "role": message.user.role if message.user else "user",
        "message": "" if message.deleted_at else message.message,
        "created_at": message.created_at.isoformat() if message.created_at else None,
        "edit_expires_at": edit_expires_at.isoformat() if edit_expires_at else None,
        "edited_at": message.edited_at.isoformat() if message.edited_at else None,
        "deleted_at": message.deleted_at.isoformat() if message.deleted_at else None,
        "deleted": bool(message.deleted_at),
        "reply_to": reply_payload,
    }


def _message_query(db: Session):
    return db.query(ChatMessage).options(
        joinedload(ChatMessage.user),
        joinedload(ChatMessage.reply_to).joinedload(ChatMessage.user),
    )


def _crew_chat_enabled(db: Session) -> bool:
    from app.db.models.chat_moderation_setting import ChatModerationSetting

    setting = db.query(ChatModerationSetting).filter(ChatModerationSetting.id == 1).first()
    return setting is None or setting.crew_chat_enabled is True


class ConnectionManager:
    def __init__(self):
        self.active_connections: Dict[int, Set[WebSocket]] = {}
        self.active_users: Dict[int, Set[int]] = {}
        self.connection_auth: Dict[WebSocket, tuple[int, str]] = {}

    async def connect(self, websocket: WebSocket, port_id: int, user_id: int, token: str,
                      subprotocol: Optional[str] = None):
        await websocket.accept(subprotocol=subprotocol)
        if port_id not in self.active_connections:
            self.active_connections[port_id] = set()
            self.active_users[port_id] = set()

        self.active_connections[port_id].add(websocket)
        self.active_users[port_id].add(user_id)
        self.connection_auth[websocket] = (user_id, token)
        await self.broadcast_system_message(
            port_id,
            "user_joined",
            {"online_count": self.get_online_count(port_id)},
        )

    def disconnect(self, websocket: WebSocket, port_id: int, user_id: int):
        connections = self.active_connections.get(port_id)
        if not connections:
            return

        connections.discard(websocket)
        self.connection_auth.pop(websocket, None)
        if not any(self.connection_auth.get(item, (None,))[0] == user_id for item in connections):
            self.active_users[port_id].discard(user_id)
        if not connections:
            del self.active_connections[port_id]
            del self.active_users[port_id]

    def get_online_count(self, port_id: int) -> int:
        return len(self.active_users.get(port_id, set()))

    async def _authorized(self, websocket: WebSocket, port_id: int) -> ChatAccess:
        """Current session, role, pause and port entitlement; falsy when denied."""
        identity = self.connection_auth.get(websocket)
        if identity is None:
            return NO_ACCESS
        user_id, token = identity
        try:
            with SessionLocal() as db:
                user = get_user_from_token(token, db)
                allowed = NO_ACCESS
                if (user is not None and user.id == user_id
                        and user.role == "crew" and _crew_chat_enabled(db)):
                    allowed = chat_access(db, user, port_id)
        except Exception:
            logger.exception("Chat authorization check failed")
            allowed = NO_ACCESS
        if not allowed:
            self.disconnect(websocket, port_id, user_id)
            try:
                await websocket.close(code=1008)
            except Exception:
                pass
        return allowed

    async def broadcast_event(
        self,
        port_id: int,
        event_type: str,
        data: Optional[dict] = None,
        message: Optional[ChatMessage] = None,
    ):
        """Fan out to currently entitled sockets; a message only to recipients
        whose intervals contain it, serialized per recipient."""
        for connection in list(self.active_connections.get(port_id, set())):
            try:
                access = await self._authorized(connection, port_id)
                if not access:
                    continue
                if message is not None:
                    if not access.can_see(message.created_at):
                        continue
                    body = _serialize_message(message, access)
                else:
                    body = data
                await connection.send_text(json.dumps({"type": event_type, "data": body}))
            except WebSocketDisconnect:
                pass  # peer already gone; its own endpoint loop exits and cleans up
            except Exception:
                logger.exception("Failed to broadcast %s to port %s", event_type, port_id)

    async def broadcast_system_message(self, port_id: int, event_type: str, data: dict):
        payload = json.dumps({"type": "system", "event": event_type, "data": data})
        for connection in list(self.active_connections.get(port_id, set())):
            try:
                if await self._authorized(connection, port_id):
                    await connection.send_text(payload)
            except WebSocketDisconnect:
                pass  # peer already gone; its own endpoint loop exits and cleans up
            except Exception:
                logger.exception("Failed to broadcast system event to port %s", port_id)


manager = ConnectionManager()


@router.get("/channels")
def get_channels(db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    """List only channels this crew member can enter."""
    if current_user.role != "crew":
        raise HTTPException(status_code=403, detail="Crew access required")
    selected = db.query(CrewProfile.selected_vessel_id).filter(CrewProfile.user_id == current_user.id)
    assigned = (
        db.query(CrewAssignment.vessel_call_id)
        .join(CrewProfile, CrewProfile.id == CrewAssignment.crew_profile_id)
        .filter(CrewProfile.user_id == current_user.id, CrewAssignment.ended_at.is_(None))
    )
    candidates = db.query(VesselCall.port_id).filter(
        VesselCall.port_id.isnot(None), VesselCall.ended_at.is_(None),
        or_(VesselCall.id.in_(assigned), VesselCall.vessel_id.in_(selected)),
    ).distinct()
    eligible = [port_id for (port_id,) in candidates if chat_access(db, current_user, port_id)]
    ports = page_all(
        db.query(Port).filter(Port.is_active.is_(True), Port.id.in_(eligible)),
        collection="routes_chat.get_channels.0",
        label="Channels",
    )  # noqa: E712
    return [
        {
            "id": port.id,
            "name": port.name,
            "code": port.code,
            "online_count": manager.get_online_count(port.id),
        }
        for port in ports
    ]


@router.get("/{port_id}/messages")
def get_chat_history(
    port_id: int,
    limit: int = 50,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Fetch the latest messages for a channel, oldest first. Excludes deleted messages.

    Only while currently entitled to the port, and only messages created inside
    the caller's authorized intervals (chat_eligibility).
    """
    if current_user.role != "crew":
        raise HTTPException(status_code=403, detail="Crew access required")
    access = chat_access(db, current_user, port_id)
    if not access:
        raise HTTPException(status_code=403, detail="Not entitled to this port channel")
    messages = (
        _message_query(db)
        .filter(
            ChatMessage.port_id == port_id,
            ChatMessage.deleted_at.is_(None),
            access.created_at_filter(ChatMessage.created_at),
        )
        .order_by(ChatMessage.created_at.desc())
        .limit(min(max(limit, 1), 100))
        .all()
    )
    return [_serialize_message(message, access) for message in messages[::-1]]


@router.get("/moderation-config")
def get_moderation_config(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Get moderation config for frontend (authenticated crew only).

    Only crew members can access community chat moderation config.
    """
    if current_user.role != "crew":
        raise HTTPException(status_code=403, detail="Crew access required for community chat")

    from app.db.models.chat_moderation_setting import ChatModerationSetting
    settings = db.query(ChatModerationSetting).filter(ChatModerationSetting.id == 1).first()
    if not settings:
        settings = ChatModerationSetting(id=1)
        db.add(settings)
        db.commit()
        db.refresh(settings)
    return {
        "max_message_length": settings.max_message_length,
    }


# --- WebSocket Endpoint ---

def get_user_from_token(token: str, db: Session) -> Optional[User]:
    try:
        from app.services.auth_sessions import resolve_session
        resolved = resolve_session(db, token, "user")
        return resolved[0] if resolved else None
    except Exception:
        logger.exception("WebSocket token decode failed")
        return None


async def _send_action_error(websocket: WebSocket, message: str, code: str):
    await websocket.send_json(
        {"type": "error", "data": {"message": message, "code": code}}
    )


def _owned_message(
    db: Session,
    port_id: int,
    message_id: object,
) -> Optional[ChatMessage]:
    if not isinstance(message_id, int):
        return None
    return (
        _message_query(db)
        .filter(
            ChatMessage.id == message_id,
            ChatMessage.port_id == port_id,
        )
        .first()
    )


CHAT_AUTH_SUBPROTOCOL = "heyports.auth"


def _socket_credential(websocket: WebSocket) -> tuple[Optional[str], Optional[str]]:
    """(token, subprotocol to accept). Browsers offer the subprotocols
    ["heyports.auth", <token>] so the token stays out of the logged URL; the
    legacy ?token= query is still accepted for already-loaded clients and is
    redacted from uvicorn logs in app.main."""
    offered = websocket.scope.get("subprotocols") or []
    if len(offered) == 2 and offered[0] == CHAT_AUTH_SUBPROTOCOL:
        return offered[1], CHAT_AUTH_SUBPROTOCOL
    return websocket.query_params.get("token"), None


@router.websocket("/ws/{port_id}")
async def websocket_endpoint(
    websocket: WebSocket,
    port_id: int,
    db: Session = Depends(get_db),
):
    token, subprotocol = _socket_credential(websocket)
    user = get_user_from_token(token, db) if token else None
    if not user or user.role != "crew":
        await websocket.close(code=1008)
        return
    if not _crew_chat_enabled(db):
        await websocket.close(code=1008)
        return

    port = (
        db.query(Port)
        .filter(Port.id == port_id, Port.is_active == True)  # noqa: E712
        .first()
    )
    if not port:
        logger.error(f"🔴 PORT {port_id} NOT FOUND")
        await websocket.close(code=1008)
        return
    if not chat_access(db, user, port_id):
        await websocket.close(code=1008)
        return

    await manager.connect(websocket, port_id, user.id, token, subprotocol)
    logger.info("User %s connected to chat port %s", user.id, port_id)

    try:
        # A failed send (e.g. the join broadcast to a peer that already left) or
        # a policy close marks the socket disconnected; receive would then raise.
        while websocket.application_state == WebSocketState.CONNECTED:
            try:
                raw_data = await asyncio.wait_for(websocket.receive_text(), timeout=30)
            except asyncio.TimeoutError:
                if not await manager._authorized(websocket, port_id):
                    break
                continue
            access = await manager._authorized(websocket, port_id)
            if not access:
                break
            try:
                data = json.loads(raw_data)
            except json.JSONDecodeError:
                await _send_action_error(websocket, "Invalid message payload.", "invalid_json")
                continue

            action = data.get("type", "message.create")
            try:
                if action == "message.create":
                    text = str(data.get("message", "")).strip()
                    if not text:
                        continue
                    if len(text) > MAX_MESSAGE_LENGTH:
                        await _send_action_error(
                            websocket,
                            f"Messages can be up to {MAX_MESSAGE_LENGTH} characters.",
                            "message_too_long",
                        )
                        continue

                    reply_to_id = data.get("reply_to_id")
                    reply_to = None
                    if reply_to_id is not None:
                        reply_to = _owned_message(db, port_id, reply_to_id)
                        if not reply_to or reply_to.deleted_at or not access.can_see(reply_to.created_at):
                            await _send_action_error(
                                websocket,
                                "The message you are replying to is no longer available.",
                                "reply_unavailable",
                            )
                            continue

                    mod_result = await moderate_message(db, user.id, port_id, text)

                    if mod_result.rejected:
                        await websocket.send_json(
                            {
                                "type": "error",
                                "data": {
                                    "message": "Your message couldn't be sent because it violates our community guidelines.",
                                    "code": mod_result.code,
                                    "tier": mod_result.rejected_by,
                                },
                            }
                        )
                        normalized_text = normalize(text)
                        policy_verdict = _moderation_result_to_verdict(mod_result)
                        ModerationLogger.log_event(
                            db=db,
                            user_id=user.id,
                            port_id=port_id,
                            raw_message=text,
                            normalized_message=normalized_text,
                            policy_verdict=policy_verdict,
                            matched_term=mod_result.matched_term,
                            rejected_by=mod_result.rejected_by,
                            reason_code=mod_result.reason_code,
                            ai_route=mod_result.ai_route,
                            ai_model=mod_result.ai_model,
                            ai_latency_ms=mod_result.ai_latency_ms,
                        )
                        continue

                    new_message = ChatMessage(
                        port_id=port_id,
                        user_id=user.id,
                        message=text,
                        reply_to_id=reply_to.id if reply_to else None,
                    )
                    db.add(new_message)
                    db.commit()
                    db.refresh(new_message)

                    normalized_text = normalize(text)
                    policy_verdict = _moderation_result_to_verdict(mod_result)
                    ModerationLogger.log_event(
                        db=db,
                        user_id=user.id,
                        port_id=port_id,
                        raw_message=text,
                        normalized_message=normalized_text,
                        policy_verdict=policy_verdict,
                        matched_term=mod_result.matched_term,
                        rejected_by=mod_result.rejected_by,
                        reason_code=mod_result.reason_code,
                        ai_route=mod_result.ai_route,
                        ai_model=mod_result.ai_model,
                        ai_latency_ms=mod_result.ai_latency_ms,
                        chat_message_id=new_message.id,
                    )

                    await manager.broadcast_event(
                        port_id, "chat_message",
                        message=_message_query(db).filter(ChatMessage.id == new_message.id).one(),
                    )

                elif action == "message.edit":
                    message = _owned_message(db, port_id, data.get("message_id"))
                    if not message or message.deleted_at or not access.can_see(message.created_at):
                        await _send_action_error(
                            websocket, "This message is no longer available.", "message_not_found"
                        )
                        continue
                    if message.user_id != user.id:
                        await _send_action_error(
                            websocket, "You can only edit your own messages.", "forbidden"
                        )
                        continue
                    if not _message_is_editable(message):
                        await _send_action_error(
                            websocket,
                            "Messages can only be edited within one hour of sending.",
                            "edit_window_expired",
                        )
                        continue

                    text = str(data.get("message", "")).strip()
                    if not text:
                        await _send_action_error(
                            websocket, "A message cannot be empty.", "empty_message"
                        )
                        continue
                    if len(text) > MAX_MESSAGE_LENGTH:
                        await _send_action_error(
                            websocket,
                            f"Messages can be up to {MAX_MESSAGE_LENGTH} characters.",
                            "message_too_long",
                        )
                        continue

                    mod_result = await moderate_message(db, user.id, port_id, text)
                    if mod_result.rejected:
                        await websocket.send_json(
                            {
                                "type": "error",
                                "data": {
                                    "message": "Your edit couldn't be saved because it violates our community guidelines.",
                                    "code": mod_result.code,
                                    "tier": mod_result.rejected_by,
                                },
                            }
                        )
                        normalized_text = normalize(text)
                        policy_verdict = _moderation_result_to_verdict(mod_result)
                        ModerationLogger.log_event(
                            db=db,
                            user_id=user.id,
                            port_id=port_id,
                            raw_message=text,
                            normalized_message=normalized_text,
                            policy_verdict=policy_verdict,
                            matched_term=mod_result.matched_term,
                            rejected_by=mod_result.rejected_by,
                            reason_code=mod_result.reason_code,
                            ai_route=mod_result.ai_route,
                            ai_model=mod_result.ai_model,
                            ai_latency_ms=mod_result.ai_latency_ms,
                            chat_message_id=message.id,
                        )
                        continue

                    message.message = text
                    message.edited_at = datetime.now(timezone.utc)
                    db.commit()

                    normalized_text = normalize(text)
                    policy_verdict = _moderation_result_to_verdict(mod_result)
                    ModerationLogger.log_event(
                        db=db,
                        user_id=user.id,
                        port_id=port_id,
                        raw_message=text,
                        normalized_message=normalized_text,
                        policy_verdict=policy_verdict,
                        matched_term=mod_result.matched_term,
                        rejected_by=mod_result.rejected_by,
                        reason_code=mod_result.reason_code,
                        ai_route=mod_result.ai_route,
                        ai_model=mod_result.ai_model,
                        ai_latency_ms=mod_result.ai_latency_ms,
                        chat_message_id=message.id,
                    )

                    await manager.broadcast_event(
                        port_id, "message_updated",
                        message=_message_query(db).filter(ChatMessage.id == message.id).one(),
                    )

                elif action == "message.delete":
                    message = _owned_message(db, port_id, data.get("message_id"))
                    if not message or message.deleted_at or not access.can_see(message.created_at):
                        await _send_action_error(
                            websocket, "This message is already deleted.", "message_not_found"
                        )
                        continue
                    if message.user_id != user.id:
                        await _send_action_error(
                            websocket, "You can only delete your own messages.", "forbidden"
                        )
                        continue

                    message.message = ""
                    message.deleted_at = datetime.now(timezone.utc)
                    db.commit()
                    await manager.broadcast_event(
                        port_id, "message_deleted",
                        message=_message_query(db).filter(ChatMessage.id == message.id).one(),
                    )

                else:
                    await _send_action_error(
                        websocket, "Unsupported chat action.", "unsupported_action"
                    )
            except Exception:
                db.rollback()
                logger.exception("Chat action %s failed for user %s", action, user.id)
                await _send_action_error(
                    websocket, "The chat action could not be completed.", "action_failed"
                )
    except WebSocketDisconnect:
        pass
    finally:
        manager.disconnect(websocket, port_id, user.id)
        logger.info("User %s disconnected from chat port %s", user.id, port_id)
        await manager.broadcast_system_message(
            port_id,
            "user_left",
            {"online_count": manager.get_online_count(port_id)},
        )
