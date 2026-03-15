"""Session state classification, status bar, and control actions.

Provides session state classification from terminal signals, the persistent
status bar message (state indicator + inline keyboard), and the stop button
handler with auto-retry.

Key components:
  - SessionState: Enum of 5 session states (IDLE, WORKING, WAITING, ENDED, STUCK)
  - classify_session_state: Pure function deriving state from terminal signals
  - build_status_bar_text: Format the status bar text line
  - build_status_bar_keyboard: Build the inline keyboard for the status bar
  - send_or_update_status_bar: Create or edit the persistent status bar message
  - handle_stop: Stop button callback handler
"""

import asyncio
import logging
import time
from enum import Enum

from telegram import Bot, InlineKeyboardButton, InlineKeyboardMarkup

from ..session import session_manager
from ..tmux_manager import tmux_manager
from .callback_data import (
    CB_APPROVE_TOGGLE,
    CB_STOP_CC,
    CB_WF_IMPL,
    CB_WF_PLAN,
    CB_WF_REV,
    CB_WF_SPEC,
)

logger = logging.getLogger(__name__)


class SessionState(Enum):
    """Observable session states derived from terminal signals."""

    IDLE = "idle"
    WORKING = "working"
    WAITING = "waiting"
    ENDED = "ended"
    STUCK = "stuck"


# Seconds of no JSONL activity while WORKING before declaring STUCK
STUCK_THRESHOLD_SECONDS = 60.0

# Per-topic status bar message tracking: (user_id, thread_id_or_0) -> message_id
_status_bar_msg: dict[tuple[int, int], int] = {}

# Last status bar content to avoid redundant edits: (user_id, thread_id_or_0) -> text
_status_bar_last: dict[tuple[int, int], str] = {}

# Per-window stop retry tasks
_stop_retry_tasks: dict[str, asyncio.Task[None]] = {}

# Per-window stop cooldown (monotonic timestamp)
_stop_cooldown: dict[str, float] = {}
STOP_COOLDOWN_SECONDS = 2.0


def classify_session_state(
    status_text: str | None,
    last_activity_ts: float | None,
    window_alive: bool,
    interactive_prompt: bool,
) -> SessionState:
    """Classify the current session state from terminal signals.

    This is a pure function — no side effects, no I/O, fully testable.

    Args:
        status_text: Output of parse_status_line() — non-None means spinner visible
        last_activity_ts: Monotonic timestamp of last JSONL write, or None if unknown
        window_alive: Whether the tmux window still exists
        interactive_prompt: Whether is_interactive_ui() returned True

    Returns:
        The derived SessionState
    """
    if not window_alive:
        return SessionState.ENDED

    if interactive_prompt:
        return SessionState.WAITING

    if status_text is not None:
        # Spinner visible — check for stuck
        if last_activity_ts is not None:
            elapsed = time.monotonic() - last_activity_ts
            if elapsed > STUCK_THRESHOLD_SECONDS:
                return SessionState.STUCK
        return SessionState.WORKING

    return SessionState.IDLE


# --- Status bar text formatting ---

_STATE_DISPLAY: dict[SessionState, str] = {
    SessionState.IDLE: "⏸ Idle",
    SessionState.WORKING: "⚡ Working",
    SessionState.WAITING: "⏳ Waiting — permission needed",
    SessionState.ENDED: "🔴 Ended",
    SessionState.STUCK: "⚠️ Stuck — no activity 60s",
}


def build_status_bar_text(
    state: SessionState,
    status_detail: str | None = None,
    approval_mode: bool = False,
) -> str:
    """Build the status bar text line.

    Args:
        state: Current session state
        status_detail: Optional detail from parse_status_line (e.g. "reading files...")
        approval_mode: Whether approval mode is enabled for this topic
    """
    text = _STATE_DISPLAY[state]
    if state == SessionState.WORKING and status_detail:
        text = f"⚡ Working — {status_detail}"
    if approval_mode:
        text = f"🔒 {text}"
    return text


def build_status_bar_keyboard(
    window_id: str,
    approval_mode: bool = False,
    has_session: bool = True,
) -> InlineKeyboardMarkup:
    """Build the inline keyboard for the status bar.

    Row 1: Stop + Approve toggle
    Row 2: Workflow phase buttons (only when session exists)
    """
    approve_label = "🔒 Approve ON" if approval_mode else "☐ Approve"

    row1 = [
        InlineKeyboardButton("🛑 Stop", callback_data=f"{CB_STOP_CC}{window_id}"),
        InlineKeyboardButton(
            approve_label, callback_data=f"{CB_APPROVE_TOGGLE}{window_id}"
        ),
    ]

    rows: list[list[InlineKeyboardButton]] = [row1]

    if has_session:
        row2 = [
            InlineKeyboardButton("📋 Spec", callback_data=f"{CB_WF_SPEC}{window_id}"),
            InlineKeyboardButton("📐 Plan", callback_data=f"{CB_WF_PLAN}{window_id}"),
            InlineKeyboardButton(
                "🔨 Build", callback_data=f"{CB_WF_IMPL}{window_id}"
            ),
            InlineKeyboardButton(
                "🔍 Review", callback_data=f"{CB_WF_REV}{window_id}"
            ),
        ]
        rows.append(row2)

    return InlineKeyboardMarkup(rows)


async def send_or_update_status_bar(
    bot: Bot,
    user_id: int,
    thread_id: int | None,
    window_id: str,
    state: SessionState,
    status_detail: str | None = None,
    approval_mode: bool = False,
) -> None:
    """Create or update the persistent status bar message for a topic.

    Uses edit_message_text for updates — never deletes and recreates.
    Deduplicates identical content to avoid redundant API calls.
    """
    tid = thread_id or 0
    skey = (user_id, tid)

    text = build_status_bar_text(state, status_detail, approval_mode)
    keyboard = build_status_bar_keyboard(
        window_id, approval_mode, has_session=(state != SessionState.ENDED)
    )

    # Dedup: skip if text hasn't changed
    if _status_bar_last.get(skey) == text and skey in _status_bar_msg:
        return

    chat_id = session_manager.resolve_chat_id(user_id, thread_id)
    msg_id = _status_bar_msg.get(skey)

    try:
        if msg_id:
            # Edit existing message (thread is implicit from original msg)
            await bot.edit_message_text(
                chat_id=chat_id,
                message_id=msg_id,
                text=text,
                reply_markup=keyboard,
            )
        else:
            # Send new message
            sent = await bot.send_message(
                chat_id=chat_id,
                text=text,
                reply_markup=keyboard,
                message_thread_id=thread_id,
            )
            _status_bar_msg[skey] = sent.message_id

        _status_bar_last[skey] = text
    except Exception as e:
        err_str = str(e).lower()
        if "message is not modified" in err_str:
            # Same content — dedup cache was stale, refresh it
            _status_bar_last[skey] = text
        elif "message to edit not found" in err_str:
            # Message was deleted externally — clear tracking, recreate next cycle
            _status_bar_msg.pop(skey, None)
            _status_bar_last.pop(skey, None)
        else:
            logger.debug("Status bar update error: %s", e)


def clear_status_bar(user_id: int, thread_id: int | None = None) -> None:
    """Clear status bar tracking for a topic (called on cleanup)."""
    tid = thread_id or 0
    skey = (user_id, tid)
    _status_bar_msg.pop(skey, None)
    _status_bar_last.pop(skey, None)


# --- Stop button handler ---


async def handle_stop(
    bot: Bot,
    user_id: int,
    thread_id: int | None,
    window_id: str,
) -> str:
    """Handle stop button press — send Ctrl+C to the tmux window.

    Returns a short feedback string for answer_callback_query.
    """
    # Cooldown check
    now = time.monotonic()
    last = _stop_cooldown.get(window_id, 0.0)
    if now - last < STOP_COOLDOWN_SECONDS:
        return "Stop already sent"

    _stop_cooldown[window_id] = now

    # Validate window exists
    w = await tmux_manager.find_window_by_id(window_id)
    if not w:
        return "No active session"

    # Send Ctrl+C (non-literal, no enter)
    await tmux_manager.send_keys(window_id, "C-c", enter=False, literal=False)

    # Clear interactive UI if showing
    from .interactive_ui import clear_interactive_msg

    await clear_interactive_msg(user_id, bot, thread_id)

    # Schedule auto-retry after 5s
    _cancel_stop_retry(window_id)
    task = asyncio.create_task(_stop_retry(bot, user_id, thread_id, window_id))
    _stop_retry_tasks[window_id] = task

    return "Interrupt sent"


async def _stop_retry(
    bot: Bot,
    user_id: int,
    thread_id: int | None,
    window_id: str,
) -> None:
    """After 5s, check if still working and send a second Ctrl+C if so."""
    try:
        await asyncio.sleep(5.0)

        w = await tmux_manager.find_window_by_id(window_id)
        if not w:
            return

        from ..terminal_parser import parse_status_line

        pane_text = await tmux_manager.capture_pane(window_id)
        if pane_text and parse_status_line(pane_text) is not None:
            # Still working — force interrupt
            await tmux_manager.send_keys(window_id, "C-c", enter=False, literal=False)

            chat_id = session_manager.resolve_chat_id(user_id, thread_id)
            try:
                await bot.send_message(
                    chat_id=chat_id,
                    text="⚠️ Force interrupt sent",
                    message_thread_id=thread_id,
                )
            except Exception:
                pass
    except asyncio.CancelledError:
        pass
    finally:
        _stop_retry_tasks.pop(window_id, None)


def _cancel_stop_retry(window_id: str) -> None:
    """Cancel a pending stop retry task for a window."""
    task = _stop_retry_tasks.pop(window_id, None)
    if task and not task.done():
        task.cancel()


def cleanup_stop_tasks(window_id: str) -> None:
    """Cancel stop retry task and clear cooldown for a window (called on cleanup)."""
    _cancel_stop_retry(window_id)
    _stop_cooldown.pop(window_id, None)
