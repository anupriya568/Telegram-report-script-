import asyncio
import inspect
import logging
import os
import struct
import tempfile
import time
import wave
from typing import Any, Dict, List, Optional, Set, Tuple

from pytgcalls import PyTgCalls
from pytgcalls.types import ChatUpdate, MediaStream
from telethon import TelegramClient, events
from telethon.errors import FloodWaitError, RPCError, UserAlreadyParticipantError
from telethon.sessions import StringSession
from telethon.tl.functions.channels import GetFullChannelRequest
from telethon.tl.functions.messages import GetFullChatRequest, ImportChatInviteRequest
from telethon.tl.functions.phone import EditGroupCallParticipantRequest, GetGroupCallRequest
from telethon.tl.types import (
    Channel,
    Chat,
    GroupCall,
    GroupCallDiscarded,
    InputGroupCall,
    InputPeerUser,
    UpdateGroupCall,
    UpdateGroupCallParticipants,
)

from database import Database, extract_invite_hash, normalize_channel_chat_id
from moderation import ModerationEngine


logger = logging.getLogger("modguard.vc")

SILENT_WAV_PATH = "silent_vc.wav"
MEMBER_CACHE_TTL_SEC = 600.0


def _ensure_silent_wav(
    path: str = SILENT_WAV_PATH,
    duration_sec: int = 1,
    sample_rate: int = 8000,
) -> str:
    if os.path.exists(path) and os.path.getsize(path) > 44:
        return path

    num_samples = sample_rate * duration_sec

    with wave.open(path, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(
            struct.pack(
                "<" + "h" * num_samples,
                *([0] * num_samples),
            )
        )

    return path


def _transcribe_wav_sync(wav_path: str) -> str:
    try:
        import speech_recognition as sr

        recognizer = sr.Recognizer()

        with sr.AudioFile(wav_path) as source:
            audio_data = recognizer.record(source)

        for lang in ("en-US", "hi-IN"):
            try:
                text = str(
                    recognizer.recognize_google(
                        audio_data,
                        language=lang,
                    ) or ""
                ).strip().lower()

                if text:
                    return text

            except Exception:
                continue

        return ""

    except Exception:
        return ""


def _is_media_stream_active(
    media_obj: Any,
    flag_attr: Any = None,
    paused_flag: bool = False,
    stopped_flag: bool = False,
) -> bool:

    if paused_flag or stopped_flag:
        return False

    if flag_attr is True:
        return True

    if media_obj is None or media_obj is False:
        return False

    if isinstance(media_obj, bool):
        return media_obj

    if getattr(media_obj, "paused", False):
        return False

    if getattr(media_obj, "stopped", False):
        return False

    return True


class AssistantVCController:

    def __init__(
        self,
        api_id: int,
        api_hash: str,
        session_string: str,
        db: Database,
        moderation: ModerationEngine,
        max_retries: int = 3,
        retry_delay: int = 5,
        notify_owner_cb=None,
    ) -> None:

        self.api_id = api_id
        self.api_hash = api_hash
        self.session_string = session_string

        self.db = db
        self.moderation = moderation

        self.max_retries = max_retries
        self.retry_delay = retry_delay
        self.notify_owner_cb = notify_owner_cb

        self.client: Optional[TelegramClient] = None
        self.calls: Optional[PyTgCalls] = None
        self.assistant_id: Optional[int] = None

        self._active_joins: Dict[int, int] = {}
        self._known_calls: Dict[int, int] = {}

        self._chat_titles: Dict[int, str] = {}
        self._call_access_hashes: Dict[int, int] = {}

        self._seen_group_users: Dict[int, Set[int]] = {}
        self._group_members_cache: Dict[
            int, Tuple[Set[int], float]
        ] = {}

        self._participants_backoff_until: Dict[int, float] = {}

        self._admin_cache: Dict[
            Tuple[int, int], Tuple[bool, float]
        ] = {}

        self._settings_cache: Dict[
            int, Tuple[Dict[str, Any], float]
        ] = {}

        self._last_speaker: Dict[int, Tuple[int, float]] = {}

        self._audio_buffers: Dict[
            Tuple[int, int], bytearray
        ] = {}

        self._record_tasks: Dict[int, asyncio.Task] = {}

        self._action_cooldown: Dict[
            Tuple[int, int], float
        ] = {}

        self._join_locks: Dict[int, asyncio.Lock] = {}

        # Separate locks for VC mute requests
        self._mute_locks: Dict[
            Tuple[int, int], asyncio.Lock
        ] = {}

        self._poll_sem = asyncio.Semaphore(5)

        self._poll_task: Optional[asyncio.Task] = None

        self._bg_tasks: Set[asyncio.Task] = set()

        self._running = False

    def _spawn_bg(self, coro) -> None:
        task = asyncio.create_task(coro)

        self._bg_tasks.add(task)

        task.add_done_callback(
            self._bg_tasks.discard
        )

    async def _get_cached_settings(
        self,
        chat_id: int,
    ) -> Dict[str, Any]:

        now = time.monotonic()

        cached = self._settings_cache.get(chat_id)

        if cached and (now - cached[1]) < 15.0:
            return cached[0]

        settings = await self.db.get_group_settings(chat_id)

        self._settings_cache[chat_id] = (
            settings,
            now,
        )

        return settings

    async def _is_admin_fast(
        self,
        chat_id: int,
        user_id: int,
    ) -> bool:

        now = time.monotonic()

        key = (chat_id, user_id)

        cached = self._admin_cache.get(key)

        if cached and (now - cached[1]) < 30.0:
            return cached[0]

        is_adm = await self.moderation.is_user_admin_or_creator(
            chat_id,
            user_id,
        )

        self._admin_cache[key] = (
            bool(is_adm),
            now,
        )

        return bool(is_adm)
    async def _refresh_group_members_cached(
        self,
        chat_id: int,
        force: bool = False,
    ) -> Set[int]:

        now = time.monotonic()
        cached = self._group_members_cache.get(chat_id)
        seen = self._seen_group_users.get(chat_id, set())

        if cached and not force and (now - cached[1]) < MEMBER_CACHE_TTL_SEC:
            return cached[0] | seen

        if now < self._participants_backoff_until.get(chat_id, 0.0):
            return (cached[0] if cached else set()) | seen

        if not self.client or not self.client.is_connected():
            return (cached[0] if cached else set()) | seen

        try:
            entity = await self.client.get_entity(chat_id)

            members: Set[int] = set(seen)

            async for member in self.client.iter_participants(
                entity,
                limit=2000,
            ):
                if getattr(member, "id", None):
                    members.add(int(member.id))

            self._group_members_cache[chat_id] = (
                members,
                time.monotonic(),
            )

            return members

        except FloodWaitError as exc:
            wait_sec = float(
                getattr(exc, "seconds", 60) or 60
            ) + 10.0

            self._participants_backoff_until[chat_id] = (
                time.monotonic() + max(wait_sec, 60.0)
            )

            logger.debug(
                "Participant fetch FloodWait for %s; backing off %.0fs",
                chat_id,
                wait_sec,
            )

            return (cached[0] if cached else set()) | seen

        except Exception as exc:
            self._participants_backoff_until[chat_id] = (
                time.monotonic() + 120.0
            )

            logger.debug(
                "Participant list fetch for %s: %s",
                chat_id,
                exc,
            )

            return (cached[0] if cached else set()) | seen

    async def collect_group_participants(
        self,
        chat_id: int,
    ) -> List[int]:

        members = await self._refresh_group_members_cached(
            chat_id,
            force=False,
        )

        return list(members)

    async def _is_group_member(
        self,
        chat_id: int,
        user_id: int,
    ) -> bool:

        now = time.monotonic()

        cached = self._group_members_cache.get(chat_id)

        if cached and user_id in cached[0]:
            return True

        if user_id in self._seen_group_users.get(chat_id, set()):
            return True

        if cached and (now - cached[1]) < MEMBER_CACHE_TTL_SEC:
            return user_id in cached[0]

        if now < self._participants_backoff_until.get(chat_id, 0.0):
            return True

        members = await self._refresh_group_members_cached(
            chat_id,
            force=False,
        )

        if not members and now < self._participants_backoff_until.get(chat_id, 0.0):
            return True

        return user_id in members

    async def fast_remove_from_group(
        self,
        chat_id: int,
        chat_title: str,
        user_id: int,
        reason: str,
    ) -> None:

        # Kept for compatibility with other existing code.
        # Camera and screen-share moderation will NOT call this.
        if await self._is_admin_fast(chat_id, user_id):
            return

        logger.info(
            "VC_DEBUG: Legacy remove requested user=%s group=%s reason=%s",
            user_id,
            chat_id,
            reason,
        )

        await self.moderation.remove_user_from_group(
            chat_id=chat_id,
            chat_title=chat_title,
            user_id=user_id,
            reason=reason,
        )

    async def mute_user_in_vc(
        self,
        chat_id: int,
        chat_title: str,
        user_id: int,
        reason: str,
    ) -> None:

        if not self.client or not self.client.is_connected():
            logger.warning(
                "VC_DEBUG: Cannot mute user=%s; Telegram client unavailable",
                user_id,
            )
            return

        if await self._is_admin_fast(chat_id, user_id):
            return

        call_id = (
            self._known_calls.get(chat_id)
            or self._active_joins.get(chat_id)
        )

        if not call_id:
            logger.warning(
                "VC_DEBUG: Cannot mute user=%s; VC call not found in %s",
                user_id,
                chat_id,
            )
            return

        access_hash = self._call_access_hashes.get(
            call_id,
            0,
        )

        if not access_hash:
            logger.warning(
                "VC_DEBUG: Cannot mute user=%s; call access hash unavailable",
                user_id,
            )
            return

        key = (chat_id, user_id)

        lock = self._mute_locks.setdefault(
            key,
            asyncio.Lock(),
        )

        async with lock:

            now_ts = time.monotonic()

            if now_ts - self._action_cooldown.get(key, 0.0) < 2.0:
                return

            try:
                user_entity = await self.client.get_entity(user_id)

                user_access_hash = getattr(
                    user_entity,
                    "access_hash",
                    None,
                )

                if user_access_hash is None:
                    logger.warning(
                        "VC_DEBUG: Missing user access hash for user=%s",
                        user_id,
                    )
                    return

                input_user = InputPeerUser(
                    user_id=int(user_id),
                    access_hash=int(user_access_hash),
                )

                call_peer = InputGroupCall(
                    id=int(call_id),
                    access_hash=int(access_hash),
                )

                await self.client(
                    EditGroupCallParticipantRequest(
                        call=call_peer,
                        participant=input_user,
                        muted=True,
                    )
                )

                # Cooldown is applied only after a successful request.
                self._action_cooldown[key] = time.monotonic()

                logger.info(
                    "VC_DEBUG: Muted user=%s in VC '%s' (%s) | reason=%s",
                    user_id,
                    chat_title,
                    chat_id,
                    reason,
                )

                self._spawn_bg(
                    self.db.add_moderation_log(
                        chat_id,
                        chat_title,
                        user_id,
                        None,
                        "VC_MUTE",
                        reason,
                    )
                )

            except FloodWaitError as exc:
                logger.warning(
                    "VC_DEBUG: Mute FloodWait for user=%s: %s seconds",
                    user_id,
                    exc.seconds,
                )

            except RPCError as exc:
                logger.warning(
                    "VC_DEBUG: Telegram mute RPC failed for user=%s: %s",
                    user_id,
                    exc,
                )

            except Exception as exc:
                logger.warning(
                    "VC_DEBUG: VC mute failed for user=%s in '%s': %s",
                    user_id,
                    chat_title,
                    exc,
                )

    async def check_spoken_text_for_abuse(
        self,
        chat_id: int,
        chat_title: str,
        user_id: int,
        spoken_text: str,
    ) -> None:

        if not spoken_text:
            return

        if await self._is_admin_fast(chat_id, user_id):
            return

        settings = await self._get_cached_settings(chat_id)

        if not settings.get("mute_on_abuse", 1):
            return

        words = await self.db.get_bad_words(chat_id)

        if not words:
            return

        norm_text = " ".join(
            spoken_text.lower().split()
        )

        for word in words:
            if word and word.lower() in norm_text:

                await self.mute_user_in_vc(
                    chat_id=chat_id,
                    chat_title=chat_title,
                    user_id=user_id,
                    reason=f"Abusive word spoken in VC: '{word}'",
                )

                break

    async def handle_audio_chunk_for_user(
        self,
        chat_id: int,
        user_id: int,
        pcm_bytes: bytes,
        sample_rate: int = 16000,
    ) -> None:

        if not pcm_bytes:
            return

        if self.assistant_id and int(user_id) == self.assistant_id:
            return

        title = self._chat_titles.get(
            chat_id,
            str(chat_id),
        )

        if await self._is_admin_fast(chat_id, user_id):
            return

        settings = await self._get_cached_settings(chat_id)

        if not settings.get("mute_on_abuse", 1):
            return

        words = await self.db.get_bad_words(chat_id)

        if not words:
            return

        buf = self._audio_buffers.setdefault(
            (chat_id, user_id),
            bytearray(),
        )

        buf.extend(pcm_bytes)

        target_bytes = int(
            sample_rate * 2 * 2.5
        )

        if len(buf) < target_bytes:
            return

        chunk = bytes(buf[:target_bytes])
        del buf[:target_bytes]

        tmp_path = ""

        try:
            with tempfile.NamedTemporaryFile(
                suffix=".wav",
                delete=False,
            ) as tf:
                tmp_path = tf.name

            with wave.open(tmp_path, "wb") as wf:
                wf.setnchannels(1)
                wf.setsampwidth(2)
                wf.setframerate(sample_rate)
                wf.writeframes(chunk)

            loop = asyncio.get_running_loop()

            transcript = await loop.run_in_executor(
                None,
                _transcribe_wav_sync,
                tmp_path,
            )

            if transcript:
                await self.check_spoken_text_for_abuse(
                    chat_id,
                    title,
                    user_id,
                    transcript,
                )

        except Exception as exc:
            logger.debug(
                "VC_DEBUG: Audio abuse check error: %s",
                exc,
            )

        finally:
            if tmp_path and os.path.exists(tmp_path):
                try:
                    os.remove(tmp_path)
                except Exception:
                    pass

    async def _poll_recorded_file_loop(
        self,
        chat_id: int,
        rec_path: str,
    ) -> None:

        last_pos = 44
        sample_rate = 16000

        chunk_bytes = int(
            sample_rate * 2 * 2.5
        )

        try:
            while self._running and chat_id in self._active_joins:

                await asyncio.sleep(2.5)

                if not os.path.exists(rec_path):
                    continue

                size = os.path.getsize(rec_path)

                if size <= last_pos + chunk_bytes:
                    continue

                with open(rec_path, "rb") as f:
                    f.seek(last_pos)
                    raw = f.read(chunk_bytes)

                last_pos += len(raw)

                speaker_info = self._last_speaker.get(chat_id)

                if not speaker_info:
                    continue

                if (time.monotonic() - speaker_info[1]) > 5.0:
                    continue

                speaker_id = speaker_info[0]

                if await self._is_admin_fast(chat_id, speaker_id):
                    continue

                tmp_path = ""

                try:
                    with tempfile.NamedTemporaryFile(
                        suffix=".wav",
                        delete=False,
                    ) as tf:
                        tmp_path = tf.name

                    with wave.open(tmp_path, "wb") as wf:
                        wf.setnchannels(1)
                        wf.setsampwidth(2)
                        wf.setframerate(sample_rate)
                        wf.writeframes(raw)

                    loop = asyncio.get_running_loop()

                    transcript = await loop.run_in_executor(
                        None,
                        _transcribe_wav_sync,
                        tmp_path,
                    )

                    if transcript:
                        title = self._chat_titles.get(
                            chat_id,
                            str(chat_id),
                        )

                        await self.check_spoken_text_for_abuse(
                            chat_id,
                            title,
                            speaker_id,
                            transcript,
                        )

                except Exception:
                    pass

                finally:
                    if tmp_path and os.path.exists(tmp_path):
                        try:
                            os.remove(tmp_path)
                        except Exception:
                            pass

        except asyncio.CancelledError:
            pass

        finally:
            if os.path.exists(rec_path):
                try:
                    os.remove(rec_path)
                except Exception:
                    pass
    async def _try_start_vc_recording(self, chat_id: int) -> None:
        if not self.calls or not hasattr(self.calls, "record"):
            return

        if chat_id in self._record_tasks and not self._record_tasks[chat_id].done():
            return

        rec_path = os.path.join(
            tempfile.gettempdir(),
            f"modguard_vc_{abs(chat_id)}.wav",
        )

        try:
            sig = inspect.signature(self.calls.record)
            params = list(sig.parameters.values())

            if len(params) >= 2:
                res = self.calls.record(
                    chat_id,
                    MediaStream(rec_path),
                )
            else:
                res = self.calls.record(chat_id)

            if inspect.isawaitable(res):
                await res

            self._record_tasks[chat_id] = asyncio.create_task(
                self._poll_recorded_file_loop(chat_id, rec_path)
            )

        except Exception as exc:
            logger.debug(
                "VC_DEBUG: record() skipped for %s: %s",
                chat_id,
                exc,
            )

    async def start(self) -> None:
        cleaned = (self.session_string or "").strip()

        if not cleaned:
            logger.warning(
                "VC_DEBUG: SESSION_STRING empty; Assistant VC monitor disabled."
            )
            return

        try:
            _ensure_silent_wav(SILENT_WAV_PATH)

            self.client = TelegramClient(
                StringSession(cleaned),
                self.api_id,
                self.api_hash,
            )

            await self.client.connect()

            if not await self.client.is_user_authorized():
                logger.error(
                    "VC_DEBUG: SESSION_STRING unauthorized / invalid session."
                )
                await self.client.disconnect()
                self.client = None
                return

            me = await self.client.get_me()
            self.assistant_id = int(me.id)

            self.calls = PyTgCalls(self.client)

            self._register_call_handlers()

            await self.calls.start()

            self.client.add_event_handler(
                self._on_raw_update,
                events.Raw,
            )

            self._running = True

            logger.info(
                "VC_DEBUG: Assistant + PyTgCalls started as id=%s username=@%s",
                me.id,
                me.username or "",
            )

            await self._sync_dialogs_and_calls(auto_join=True)

            self._poll_task = asyncio.create_task(
                self._poll_active_calls_loop()
            )

        except Exception as exc:
            logger.error(
                "VC_DEBUG: Assistant/PyTgCalls start failed: %s",
                exc,
            )
            self.client = None
            self.calls = None

    def _register_call_handlers(self) -> None:
        assert self.calls is not None

        @self.calls.on_update()
        async def _on_call_update(
            _: PyTgCalls,
            update: Any,
        ) -> None:

            if isinstance(update, ChatUpdate):
                raw_cid = int(
                    getattr(update, "chat_id", 0) or 0
                )

                if raw_cid:
                    chat_id = (
                        normalize_channel_chat_id(raw_cid)
                        if raw_cid > 0
                        else raw_cid
                    )

                    title = self._chat_titles.get(
                        chat_id,
                        str(chat_id),
                    )

                    status_str = str(
                        getattr(update, "status", "")
                    ).upper()

                    if (
                        "CLOSED_VOICE_CHAT" in status_str
                        or "DISCARDED" in status_str
                        or "LEFT" in status_str
                    ):
                        self._spawn_bg(
                            self.leave_vc(
                                chat_id,
                                title,
                                reason=f"CHAT_UPDATE_{status_str}",
                                force=True,
                            )
                        )

                    elif (
                        "CREATED_VOICE_CHAT" in status_str
                        or "ACTIVE" in status_str
                    ):
                        self._spawn_bg(
                            self._sync_dialogs_and_calls(
                                auto_join=True
                            )
                        )

                return

            participants = getattr(
                update,
                "participants",
                None,
            )

            raw_cid = int(
                getattr(update, "chat_id", 0) or 0
            )

            if participants and raw_cid:
                chat_id = (
                    normalize_channel_chat_id(raw_cid)
                    if raw_cid > 0
                    else raw_cid
                )

                title = self._chat_titles.get(
                    chat_id,
                    str(chat_id),
                )

                for participant in participants:
                    self._spawn_bg(
                        self._evaluate_participant(
                            chat_id,
                            title,
                            participant,
                        )
                    )

    async def join_group_via_invite(
        self,
        invite_link: str,
        chat_id: int,
        chat_title: str,
    ) -> bool:

        if not self.client or not self.client.is_connected():
            return False

        invite_hash = extract_invite_hash(invite_link)

        if not invite_hash:
            logger.warning(
                "VC_DEBUG: Invalid invite link for group '%s' (%s)",
                chat_title,
                chat_id,
            )
            return False

        try:
            await self.client(
                ImportChatInviteRequest(invite_hash)
            )

            self._chat_titles[chat_id] = chat_title

            logger.info(
                "VC_DEBUG: Assistant JOINED group '%s' (%s) via invite link.",
                chat_title,
                chat_id,
            )

            await asyncio.sleep(1.0)

            await self._sync_dialogs_and_calls(
                auto_join=True
            )

            return True

        except UserAlreadyParticipantError:
            self._chat_titles[chat_id] = chat_title

            logger.info(
                "VC_DEBUG: Assistant already a member of group '%s' (%s).",
                chat_title,
                chat_id,
            )

            await self._sync_dialogs_and_calls(
                auto_join=True
            )

            return True

        except FloodWaitError as exc:
            logger.warning(
                "VC_DEBUG: FloodWait %ss during group join for '%s'",
                exc.seconds,
                chat_title,
            )
            return False

        except Exception as exc:
            logger.warning(
                "VC_DEBUG: Assistant could not auto-join group '%s' (%s): %s",
                chat_title,
                chat_id,
                exc,
            )
            return False

    async def _poll_active_calls_loop(self) -> None:
        while self._running:
            try:
                await asyncio.sleep(5)

                if (
                    not self.client
                    or not self.client.is_connected()
                    or not self.calls
                ):
                    continue

                active_items = list(
                    self._active_joins.items()
                )

                if not active_items:
                    await self._sync_dialogs_and_calls(
                        auto_join=True
                    )
                    continue

                async def _check_one(
                    cid_chat: int,
                    cid_call: int,
                ) -> None:

                    async with self._poll_sem:
                        ahash = self._call_access_hashes.get(
                            cid_call,
                            0,
                        )

                        title = self._chat_titles.get(
                            cid_chat,
                            str(cid_chat),
                        )

                        await self._inspect_call_participants(
                            cid_chat,
                            title,
                            cid_call,
                            ahash,
                        )

                await asyncio.gather(
                    *(
                        _check_one(chat_id, call_id)
                        for chat_id, call_id in active_items
                    )
                )

            except asyncio.CancelledError:
                break

            except FloodWaitError as exc:
                logger.warning(
                    "VC_DEBUG: Poll loop FloodWait %ss",
                    exc.seconds,
                )
                await asyncio.sleep(
                    min(int(exc.seconds) + 1, 30)
                )

            except Exception as exc:
                logger.debug(
                    "VC_DEBUG: Poll loop tick error: %s",
                    exc,
                )

    async def _sync_dialogs_and_calls(
        self,
        auto_join: bool = False,
    ) -> None:

        if not self.client or not self.client.is_connected():
            return

        try:
            async for dialog in self.client.iter_dialogs(limit=150):
                ent = dialog.entity

                title = (
                    getattr(ent, "title", None)
                    or str(dialog.id)
                )

                chat_id: Optional[int] = None
                call = None

                if isinstance(ent, Channel) and (
                    getattr(ent, "megagroup", False)
                    or getattr(ent, "gigagroup", False)
                ):
                    chat_id = normalize_channel_chat_id(
                        ent.id
                    )

                    try:
                        full = await self.client(
                            GetFullChannelRequest(ent)
                        )
                        call = getattr(
                            full.full_chat,
                            "call",
                            None,
                        )

                    except FloodWaitError:
                        await asyncio.sleep(2)

                    except Exception:
                        pass

                elif isinstance(ent, Chat):
                    chat_id = -abs(int(ent.id))

                    try:
                        full = await self.client(
                            GetFullChatRequest(ent.id)
                        )

                        call = getattr(
                            full.full_chat,
                            "call",
                            None,
                        )

                    except FloodWaitError:
                        await asyncio.sleep(2)

                    except Exception:
                        pass

                if chat_id is None:
                    continue

                self._chat_titles[chat_id] = title

                if call is not None and getattr(call, "id", None):
                    cid = int(call.id)

                    ahash = int(
                        getattr(call, "access_hash", 0) or 0
                    )

                    self._known_calls[cid] = chat_id
                    self._known_calls[chat_id] = cid

                    if ahash:
                        self._call_access_hashes[cid] = ahash

                    if auto_join and chat_id not in self._active_joins:
                        await self.join_vc(
                            chat_id,
                            title,
                            cid,
                            ahash,
                        )

                        await asyncio.sleep(0.3)

                elif chat_id in self._active_joins:
                    await self.leave_vc(
                        chat_id,
                        title,
                        reason="VC_ENDED_BY_ADMIN",
                        force=True,
                    )

        except Exception as exc:
            logger.warning(
                "VC_DEBUG: Dialog sync error: %s",
                exc,
            )

    async def _inspect_call_participants(
        self,
        chat_id: int,
        chat_title: str,
        call_id: int,
        access_hash: int,
    ) -> None:

        if not self.client or not self.client.is_connected():
            return

        try:
            call_resp = await self.client(
                GetGroupCallRequest(
                    call=InputGroupCall(
                        id=call_id,
                        access_hash=access_hash,
                    ),
                    limit=100,
                )
            )

            for participant in (
                getattr(call_resp, "participants", None) or []
            ):
                self._spawn_bg(
                    self._evaluate_participant(
                        chat_id,
                        chat_title,
                        participant,
                    )
                )

        except Exception as exc:
            logger.debug(
                "VC_DEBUG: GetGroupCallRequest check in '%s': %s",
                chat_title,
                exc,
            )

    async def _evaluate_participant(
        self,
        chat_id: int,
        chat_title: str,
        p: Any,
    ) -> None:

        peer = getattr(p, "peer", None)

        uid = (
            getattr(p, "user_id", None)
            or getattr(peer, "user_id", None)
            or getattr(peer, "chat_id", None)
            or getattr(peer, "channel_id", None)
        )

        if not uid:
            return

        if self.assistant_id and int(uid) == self.assistant_id:
            return

        user_id = int(uid)

        self._seen_group_users.setdefault(
            chat_id,
            set(),
        ).add(user_id)

        if not getattr(p, "muted", False) and not getattr(p, "left", False):
            self._last_speaker[chat_id] = (
                user_id,
                time.monotonic(),
            )

        if getattr(p, "left", False):
            return

        if await self._is_admin_fast(chat_id, user_id):
            return

        settings = await self._get_cached_settings(
            chat_id
        )

        # Non-member protection: mute, do not remove.
        if (
            settings.get("mute_non_members", 1)
            and not await self._is_group_member(chat_id, user_id)
        ):
            await self.mute_user_in_vc(
                chat_id,
                chat_title,
                user_id,
                "Non-group member joined VC",
            )
            return

        # Camera detection
        video_attr = getattr(p, "video", None)
        camera_attr = getattr(p, "camera", None)

        is_video_on_attr = getattr(
            p,
            "is_video_on",
            None,
        )

        video_paused = bool(
            getattr(p, "video_paused", False)
            or getattr(p, "is_video_paused", False)
        )

        video_stopped = bool(
            getattr(p, "video_stopped", False)
            or getattr(p, "is_video_stopped", False)
        )

        camera_active = _is_media_stream_active(
            video_attr,
            flag_attr=(
                is_video_on_attr
                if is_video_on_attr is not None
                else camera_attr
            ),
            paused_flag=video_paused,
            stopped_flag=video_stopped,
        )

        if settings.get("mute_on_camera", 1) and camera_active:
            await self.mute_user_in_vc(
                chat_id,
                chat_title,
                user_id,
                "Camera turned ON in VC",
            )
            return

        # Screen-sharing detection
        screen_attr = (
            getattr(p, "presentation", None)
            or getattr(p, "screen_sharing", None)
            or getattr(p, "is_screen_on", None)
        )

        screen_paused = bool(
            getattr(p, "presentation_paused", False)
            or getattr(p, "screen_paused", False)
        )

        screen_stopped = bool(
            getattr(p, "presentation_stopped", False)
            or getattr(p, "screen_stopped", False)
        )

        screen_active = _is_media_stream_active(
            screen_attr,
            flag_attr=screen_attr,
            paused_flag=screen_paused,
            stopped_flag=screen_stopped,
        )

        if settings.get("mute_on_screen_share", 1) and screen_active:
            await self.mute_user_in_vc(
                chat_id,
                chat_title,
                user_id,
                "Started screen sharing in VC",
            )
            return
    async def _resolve_chat_from_update(
        self,
        update: Any,
    ) -> Tuple[Optional[int], str]:

        raw_chat_id = getattr(update, "chat_id", None)
        call_obj = getattr(update, "call", None)
        call_id = getattr(call_obj, "id", None)

        if raw_chat_id:
            raw_int = int(raw_chat_id)

            chat_id = (
                normalize_channel_chat_id(raw_int)
                if raw_int > 0
                else raw_int
            )

            if call_id:
                self._known_calls[int(call_id)] = chat_id
                self._known_calls[chat_id] = int(call_id)

            title = self._chat_titles.get(chat_id)

            if not title:
                db_grp = await self.db.get_group(chat_id)
                title = db_grp["title"] if db_grp else str(chat_id)

            return chat_id, title

        if call_id is not None:
            cid_int = int(call_id)

            if cid_int in self._known_calls:
                chat_id = self._known_calls[cid_int]

                return (
                    chat_id,
                    self._chat_titles.get(chat_id, str(chat_id)),
                )

            await self._sync_dialogs_and_calls(auto_join=False)

            if cid_int in self._known_calls:
                chat_id = self._known_calls[cid_int]

                return (
                    chat_id,
                    self._chat_titles.get(chat_id, str(chat_id)),
                )

        return None, "Unknown Group"

    async def _on_raw_update(self, update: Any) -> None:

        if not isinstance(
            update,
            (UpdateGroupCall, UpdateGroupCallParticipants),
        ):
            return

        chat_id, chat_title = await self._resolve_chat_from_update(
            update
        )

        call_obj = getattr(update, "call", None)

        cid = int(
            getattr(call_obj, "id", 0) or 0
        )

        if chat_id is None:
            return

        if isinstance(update, UpdateGroupCall):

            if isinstance(call_obj, GroupCallDiscarded):
                self._spawn_bg(
                    self.leave_vc(
                        chat_id,
                        chat_title,
                        call_id=cid,
                        reason="VC_END_DISCARDED",
                        force=True,
                    )
                )

            elif isinstance(call_obj, GroupCall):

                ahash = int(
                    getattr(call_obj, "access_hash", 0) or 0
                )

                if ahash:
                    self._call_access_hashes[cid] = ahash

                if cid:
                    self._known_calls[chat_id] = cid

                if chat_id not in self._active_joins:
                    self._spawn_bg(
                        self.join_vc(
                            chat_id,
                            chat_title,
                            cid,
                            ahash,
                        )
                    )

        elif isinstance(update, UpdateGroupCallParticipants):

            for participant in getattr(
                update,
                "participants",
                [],
            ) or []:

                self._spawn_bg(
                    self._evaluate_participant(
                        chat_id,
                        chat_title,
                        participant,
                    )
                )

    async def join_vc(
        self,
        chat_id: int,
        chat_title: str,
        call_id: int,
        access_hash: int = 0,
    ) -> bool:

        if (
            not self.client
            or not self.client.is_connected()
            or not self.calls
        ):
            logger.warning(
                "VC_DEBUG: Assistant/PyTgCalls not ready; cannot join VC in %s",
                chat_id,
            )
            return False

        settings = await self._get_cached_settings(chat_id)

        if not settings.get("auto_vc_join", 1):
            return False

        lock = self._join_locks.setdefault(
            chat_id,
            asyncio.Lock(),
        )

        async with lock:

            if self._active_joins.get(chat_id) == call_id:
                return True

            self._known_calls[call_id] = chat_id
            self._known_calls[chat_id] = call_id
            self._chat_titles[chat_id] = chat_title

            if access_hash:
                self._call_access_hashes[call_id] = access_hash

            wav_file = _ensure_silent_wav(
                SILENT_WAV_PATH
            )

            last_err = ""

            for attempt in range(
                1,
                self.max_retries + 1,
            ):

                try:
                    await self.calls.play(
                        chat_id,
                        MediaStream(wav_file),
                    )

                    self._active_joins[chat_id] = call_id

                    logger.info(
                        "VC_DEBUG: Assistant JOINED VC '%s' "
                        "(chat_id=%s, call_id=%s) on attempt %d.",
                        chat_title,
                        chat_id,
                        call_id,
                        attempt,
                    )

                    self._spawn_bg(
                        self._try_start_vc_recording(chat_id)
                    )

                    return True

                except FloodWaitError as exc:

                    last_err = f"FloodWait {exc.seconds}s"

                    if attempt < self.max_retries:
                        await asyncio.sleep(
                            min(int(exc.seconds) + 1, 20)
                        )

                except (RPCError, Exception) as exc:

                    last_err = str(exc)

                    logger.warning(
                        "VC_DEBUG: VC join attempt %d/%d failed "
                        "in '%s' (chat_id=%s): %s",
                        attempt,
                        self.max_retries,
                        chat_title,
                        chat_id,
                        last_err,
                    )

                    if attempt < self.max_retries:
                        await asyncio.sleep(self.retry_delay)

            await self.db.add_moderation_log(
                chat_id,
                chat_title,
                None,
                None,
                "VC_JOIN_FAILED",
                f"Failed after {self.max_retries} retries: {last_err}",
            )

            if self.notify_owner_cb:
                await self.notify_owner_cb(
                    "vc_join_failure",
                    f"❌ <b>Assistant VC Join Failed</b>\n"
                    f"Group: <b>{chat_title}</b> "
                    f"(<code>{chat_id}</code>)\n"
                    f"Error: <code>{last_err}</code>",
                )

            return False

    async def leave_vc(
        self,
        chat_id: int,
        chat_title: str,
        call_id: Optional[int] = None,
        reason: str = "VC_ENDED",
        force: bool = False,
    ) -> None:

        rec_task = self._record_tasks.pop(
            chat_id,
            None,
        )

        if rec_task and not rec_task.done():
            rec_task.cancel()

        active_id = self._active_joins.get(chat_id)

        if not active_id and not force:
            return

        if (
            not force
            and call_id is not None
            and active_id
            and int(call_id) != int(active_id)
        ):
            return

        try:
            if self.calls and reason != "VC_ENDED_BY_ADMIN":

                try:
                    await self.calls.leave_call(chat_id)

                except Exception:
                    pass

            logger.info(
                "VC_DEBUG: Assistant LEFT VC in '%s' "
                "(chat_id=%s, call_id=%s) | reason=%s",
                chat_title,
                chat_id,
                active_id,
                reason,
            )

        finally:
            self._active_joins.pop(chat_id, None)
            self._known_calls.pop(chat_id, None)

            if active_id:
                self._known_calls.pop(active_id, None)
                self._call_access_hashes.pop(active_id, None)

    async def stop(self) -> None:

        self._running = False

        if self._poll_task:
            self._poll_task.cancel()

            try:
                await self._poll_task
            except asyncio.CancelledError:
                pass

        for task in list(self._bg_tasks):
            task.cancel()

        for task in list(self._record_tasks.values()):
            task.cancel()

        for chat_id in list(self._active_joins.keys()):

            title = self._chat_titles.get(
                chat_id,
                str(chat_id),
            )

            await self.leave_vc(
                chat_id,
                title,
                reason="BOT_SHUTDOWN",
                force=True,
            )

        if self.client and self.client.is_connected():
            await self.client.disconnect()

        self.client = None
        self.calls = None

        logger.info("VC_DEBUG: Assistant VC controller stopped.")
