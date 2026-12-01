"""Ответы из справочника конструкции (без вики)."""
from __future__ import annotations

from telegram import Message
from telegram.constants import ParseMode

from app.bot.reply_logging import log_bot_reply_for_message
from app.bot.review_mention import record_sent_bot_message
from app.bot.text_format import markdown_to_telegram_html
from app.bot.text_heuristics import _model_slug_hints
from app.printer_catalog import (
    explain_ace_filament_slot_reset,
    explain_door_vs_design,
    explain_filament_bed_removal,
    explain_resonance_pa_oscillations,
    explain_slicer_mouse_ear_removal,
    explain_slicer_vertical_holes,
    explain_third_party_filament_chat,
)

async def _maybe_reply_printer_design_vs_question(
    msg,
    *,
    question: str,
    chat_id: int,
    settings,
    user_id: int | None,
    chat_store=None,
) -> Message | None:
    """Справочник конструкции: слайсер, дверь камеры — без нерелевантной вики."""
    hints_d = _model_slug_hints(question)
    expl = explain_third_party_filament_chat(question)
    if not expl:
        expl = explain_ace_filament_slot_reset(question)
    if not expl:
        expl = explain_filament_bed_removal(question)
    if not expl:
        expl = explain_resonance_pa_oscillations(question)
    if not expl:
        expl = explain_slicer_mouse_ear_removal(question)
    if not expl:
        expl = explain_slicer_vertical_holes(question)
    if not expl:
        expl = explain_door_vs_design(question, hints_d)
    if not expl:
        return None
    body = markdown_to_telegram_html(expl)
    sent = await msg.reply_text(body, parse_mode=ParseMode.HTML, disable_web_page_preview=True)
    record_sent_bot_message(msg, sent, chat_store=chat_store, text=body, source="printer_design")
    log_bot_reply_for_message(
        "printer_design_fact",
        msg=msg,
        reply_text=body,
        sent=sent,
        user_id=user_id,
        hints=" ".join(sorted(hints_d)) if hints_d else "slicer_ui_help",
    )
    return sent
