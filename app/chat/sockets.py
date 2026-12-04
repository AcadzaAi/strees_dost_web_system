"""Live chat over Socket.IO, namespace /chat (the stress test's default namespace is untouched).

Connect with auth: {"token": "<Acadza token>"}. The phone then joins a room per group it is in
plus its own user room.

App → server (all reply through the ack callback):
  send      {groupId, clientId, text, replyToSeq?}   → {ok, message} | {ok: false, error, message}
  read      {groupId, seq}
  delivered {groupId, seq}
  typing    {groupId, typing}
  viewing   {groupId | null}     the chat on screen: no notifications for it
  react     {groupId, seq, emoji}    emoji "" takes my reaction back
  alive     {}                       answers {ok}: the connection still works
  presence  {groupId}                direct chat: {online, lastSeen} of the other person
Server → app:
  message, message_deleted, message_edited, reaction, presence, receipts, typing, group_added, group_removed, group_updated
"""
from __future__ import annotations

import logging

from flask import request
from flask_socketio import ConnectionRefusedError, emit, join_room

from ..extensions import socketio
from . import presence, service, verify
from .auth import AuthError, verify_token
from .service import NS, ChatError

log = logging.getLogger(__name__)

_users: dict[str, object] = {}       # sid -> ChatUser
_devices: dict[str, str] = {}        # sid -> phone (device id)


def drop_other_phones(user_id: str, device: str) -> None:
    """The student verified another phone: this one is switched off at once."""
    for sid, u in list(_users.items()):
        if getattr(u, "id", None) == user_id and _devices.get(sid) != device:
            try:
                socketio.server.disconnect(sid, namespace=NS)
            except Exception:  # noqa: BLE001
                log.exception("chat: could not disconnect %s", sid)


def _user():
    u = _users.get(request.sid)
    if u is None:
        raise ChatError("unauthorized", "Not signed in.", 401)
    closed = verify.closed_message()
    if closed is not None:                 # chat switched off while this phone was connected
        raise ChatError("closed", closed, 503)
    return u


def _drop_everyone() -> None:
    """chatConfig/service changed: every phone reconnects, and the gate decides again (closed:
    refused with the message; too old: asked to update; opened: back in)."""
    sids = list(_users.keys())
    for sid in sids:
        try:
            socketio.server.disconnect(sid, namespace=NS)
        except Exception:  # noqa: BLE001
            log.exception("chat: could not disconnect %s", sid)
    if sids:
        log.info("chat: service settings changed, %d phones reconnecting", len(sids))


from . import chatconfig as _chatconfig  # noqa: E402
_chatconfig.on_service_change(lambda: socketio.start_background_task(_drop_everyone))


def _safe(fn):
    def wrapper(data=None):
        try:
            return fn(data or {})
        except ChatError as err:
            return err.to_dict()
        except Exception:  # noqa: BLE001
            log.exception("chat socket: %s failed", fn.__name__)
            return {"ok": False, "error": "server", "message": "Something went wrong. Try again."}
    wrapper.__name__ = fn.__name__
    return wrapper


@socketio.on("connect", namespace=NS)
def on_connect(auth=None):
    token = (auth or {}).get("token") if isinstance(auth, dict) else None
    token = token or request.args.get("token") or request.headers.get("Authorization", "")
    try:
        user = verify_token(token)
    except AuthError as exc:
        raise ConnectionRefusedError({"error": "unauthorized", "reason": str(exc)})
    device = verify.clean_device((auth or {}).get("device") if isinstance(auth, dict) else request.args.get("device"))
    client = verify.client_version((auth or {}).get("client") if isinstance(auth, dict) else request.args.get("client"))
    need = verify.gate(user, device, client)
    if need is not None:
        raise ConnectionRefusedError(need.to_dict())
    _users[request.sid] = user
    _devices[request.sid] = device
    was_online = presence.is_online(user.id)
    presence.connected(request.sid, user.id)
    service.sync_auto_groups(user)
    join_room(service.user_room(user.id))
    for gid in service.group_ids_for(user.id):
        join_room(service.group_room(gid))
    emit("ready", {"userId": user.id})

    def after_connect() -> None:
        try:
            service.mark_all_delivered(user.id)        # second tick for whatever came while offline
            if not was_online:
                service.presence_changed(user.id, True)
        except Exception:  # noqa: BLE001
            log.exception("chat: after-connect work failed for %s", user.id)
    service._background(after_connect)


@socketio.on("disconnect", namespace=NS)
def on_disconnect(*_args):
    _users.pop(request.sid, None)
    _devices.pop(request.sid, None)
    user_id = presence.disconnected(request.sid)
    if user_id and not presence.is_online(user_id):
        def gone() -> None:
            try:
                service.presence_changed(user_id, False)
            except Exception:  # noqa: BLE001
                log.exception("chat: presence update failed for %s", user_id)
        service._background(gone)


@socketio.on("send", namespace=NS)
@_safe
def on_send(data):
    msg = service.send_message(_user(), str(data.get("groupId", "")), str(data.get("clientId", "")),
                               str(data.get("text", "")), data.get("replyToSeq"), origin_sid=request.sid,
                               media_in=data.get("media"), mentions_in=data.get("mentions"))
    return {"ok": True, "message": msg}


@socketio.on("edit", namespace=NS)
@_safe
def on_edit(data):
    msg = service.edit_message(_user(), str(data.get("groupId", "")), int(data.get("seq", 0)), str(data.get("text", "")))
    return {"ok": True, "message": msg}


@socketio.on("react", namespace=NS)
@_safe
def on_react(data):
    out = service.react(_user(), str(data.get("groupId", "")), int(data.get("seq", 0)), data.get("emoji"))
    return {"ok": True, **out}


@socketio.on("presence", namespace=NS)
@_safe
def on_presence(data):
    return {"ok": True, **service.peer_presence(_user(), str(data.get("groupId", "")))}


@socketio.on("alive", namespace=NS)
@_safe
def on_alive(data):
    """The app checks the connection still works after the phone slept (answers at once)."""
    return {"ok": True}


@socketio.on("read", namespace=NS)
@_safe
def on_read(data):
    return {"ok": True, "readSeq": service.mark_read(_user(), str(data.get("groupId", "")), int(data.get("seq", 0)))}


@socketio.on("delivered", namespace=NS)
@_safe
def on_delivered(data):
    service.mark_delivered(_user(), str(data.get("groupId", "")), int(data.get("seq", 0)))
    return {"ok": True}


@socketio.on("typing", namespace=NS)
@_safe
def on_typing(data):
    user = _user()
    gid = str(data.get("groupId", ""))
    m = service.membership(gid, user.id)
    name = service.display_name(m.get("role", "student"), m.get("name") or user.name, m.get("rollNo"))
    staff = m.get("role") in service.STAFF_MEMBER_ROLES or user.is_staff
    emit("typing", {"groupId": gid, "userId": user.id, "name": name, "typing": bool(data.get("typing")),
                    "role": "teacher" if staff else "student"},
         to=service.group_room(gid), skip_sid=request.sid)
    return {"ok": True}


@socketio.on("viewing", namespace=NS)
@_safe
def on_viewing(data):
    user = _user()
    gid = data.get("groupId")
    if gid:
        service.membership(str(gid), user.id)
    presence.viewing(request.sid, str(gid) if gid else None)
    return {"ok": True}
